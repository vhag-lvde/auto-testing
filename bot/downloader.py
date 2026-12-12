"""
WZML-X Style Universal Multi-Protocol Downloader
================================================
Supports:
1. Magnet / .torrent -> qBittorrent (qbittorrent-api), aria2p RPC, aria2c CLI (with live trackers), or custom cmd
2. NexDrive / V-Cloud / FastDL / HubCloud -> bypassed via `nexdrive_bypasser`
3. 50+ File Hosters (Pixeldrain, Mediafire, GoFile, GDToT, Filepress, GDFlix, Hubdrive, Terabox,
   OneDrive, 1Fichier, Krakenfiles, Streamtape, Doodstream, GitHub, Real-Debrid, Debrid-Link, etc.)
   -> resolved via `bot/wzml_direct.py` (adapted from SilentDemonSD/WZML-X)
4. Direct HTTP/HTTPS -> aria2c (10-connection split) with pure-Python curl_cffi/requests streaming fallback
5. Streaming / YouTube / HLS / m3u8 -> yt-dlp
"""

import asyncio
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
from urllib.parse import unquote, urlparse
import zipfile

import requests as _stdlib_requests

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as _cffi_requests
except ImportError:
    CurlOpt = None
    _cffi_requests = None

try:
    import aria2p
except ImportError:
    aria2p = None

try:
    import qbittorrentapi
except ImportError:
    qbittorrentapi = None

try:
    from yt_dlp import YoutubeDL
except ImportError:
    YoutubeDL = None

from bot.wzml_direct import DirectDownloadLinkException, direct_link_generator
from cinevood_extractor import extract_cinevood_links
from hdhub4u_extractor import bypass_hdhub4u_url, extract_hdhub4u_candidate_urls, extract_hdhub4u_links
from nexdrive_bypasser import bypass_nexdrive_url, extract_candidate_download_urls
from vegamovie import extract_download_links

logger = logging.getLogger("vegamovies.downloader")

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts"}
ARCHIVE_EXTENSIONS = {".zip", ".rar", ".7z"}
ALLOWED_MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | ARCHIVE_EXTENSIONS

_TRACKERS_CACHE: str | None = None
_NEXDRIVE_DOMAINS = ("nexdrive.", "mobilejsr.", "vcloud.", "mcloud.", "hubcloud.", "fastdl.")


@dataclass
class DownloadResult:
    success: bool
    files: list[Path] = field(default_factory=list)
    backend: str = "none"
    resolved_url: str | None = None
    error: str | None = None


def pick_best_magnet(
    qualities: list[dict],
    preferred_qualities: list[str] | None = None,
) -> dict | None:
    valid = [q for q in (qualities or []) if q.get("magnet")]
    if not valid:
        return None

    prefs = preferred_qualities or ["1080p", "720p", "480p", "2160p", "4k"]
    for pref in prefs:
        for item in valid:
            label = (item.get("quality") or "").lower()
            if pref in label:
                return item
    return valid[0]


def pick_best_vegamovies_link(
    links: list[dict],
    preferred_qualities: list[str] | None = None,
) -> dict | None:
    """
    Pick the best single-file or episode link from VegaMovies `extract_download_links()` output.
    Prefers non-batch links (NexDrive/VCloud/FastDL) matching `preferred_qualities`.
    """
    if not links:
        return None

    prefs = preferred_qualities or ["1080p", "720p", "480p", "2160p", "4k"]
    non_batch = [item for item in links if item.get("type") != "batch_zip"]
    pool = non_batch or links

    # Prefer NexDrive / VCloud / G-Direct first within each quality tier
    def _rank_server(item: dict) -> int:
        url = (item.get("url") or "").lower()
        srv = (item.get("server") or "").lower()
        if "nexdrive" in url:
            return 0
        if "vcloud" in url or "g-direct" in srv:
            return 1
        if "fastdl" in url or "hubcloud" in url:
            return 2
        return 3

    for pref in prefs:
        matching = [item for item in pool if pref in (item.get("quality") or "").lower()]
        if matching:
            matching.sort(key=_rank_server)
            return matching[0]

    pool_sorted = sorted(pool, key=_rank_server)
    return pool_sorted[0]


def collect_downloaded_files(output_dir: Path, max_file_mb: int = 2000) -> list[Path]:
    if not output_dir.exists():
        return []

    max_bytes = max_file_mb * 1024 * 1024 if max_file_mb > 0 else None
    found: list[Path] = []
    for path in output_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS:
            continue
        size = path.stat().st_size
        if size <= 0:
            continue
        if max_bytes and size > max_bytes:
            continue
        found.append(path)

    found.sort(key=lambda p: p.stat().st_size, reverse=True)
    return found


def extract_zip_videos(files: list[Path], output_dir: Path, max_file_mb: int = 2000) -> list[Path]:
    """If downloaded file is a .zip archive containing video files, extract them."""
    extracted_videos: list[Path] = []
    for fpath in files:
        if fpath.suffix.lower() != ".zip":
            extracted_videos.append(fpath)
            continue
        try:
            with zipfile.ZipFile(fpath, "r") as zf:
                zf.extractall(output_dir)
            videos = [p for p in collect_downloaded_files(output_dir, max_file_mb=max_file_mb) if p.suffix.lower() in VIDEO_EXTENSIONS]
            if videos:
                extracted_videos.extend(videos)
            else:
                extracted_videos.append(fpath)
        except Exception:
            extracted_videos.append(fpath)
    # Deduplicate preserving order
    seen = set()
    unique = []
    for p in extracted_videos:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def get_active_downloader_backend(custom_cmd: str | None = None) -> str:
    backends = []
    if custom_cmd:
        backends.append("custom_cmd")
    if os.getenv("QBIT_HOST") and qbittorrentapi is not None:
        backends.append("qbittorrent")
    if shutil.which("aria2c"):
        backends.append("aria2c")
    if YoutubeDL is not None:
        backends.append("yt-dlp")
    backends.append("http_stream+wzml_direct")
    return ", ".join(backends)


def _fetch_trackers() -> str:
    global _TRACKERS_CACHE
    if _TRACKERS_CACHE is not None:
        return _TRACKERS_CACHE
    try:
        resp = _stdlib_requests.get(
            "https://ngosang.github.io/trackerslist/trackers_all_http.txt",
            timeout=6,
        )
        if resp.status_code == 200:
            trackers = ",".join(line.strip() for line in resp.text.splitlines() if line.strip())
            if trackers:
                _TRACKERS_CACHE = trackers
                return trackers
    except Exception:
        pass
    _TRACKERS_CACHE = ""
    return ""


def _try_wzml_direct(url: str) -> tuple[str | dict | list | None, str | None]:
    """
    Try WZML-X `direct_link_generator(url)`.
    Returns (resolved_payload, header_or_none).
    """
    try:
        res = direct_link_generator(url)
        if isinstance(res, tuple):
            return res[0], res[1]
        return res, None
    except DirectDownloadLinkException as exc:
        msg = str(exc)
        if "No Direct link function found" in msg or "Use ytdl" in msg:
            return url, None
        logger.warning("WZML direct_link_generator failed for %s: %s", url, msg)
        return None, None
    except Exception as exc:
        logger.warning("WZML direct_link_generator unexpected error for %s: %s", url, exc)
        return None, None


def resolve_download_candidates(url: str, _depth: int = 0) -> list[tuple[str, str | None]]:
    """
    Given any URL (NexDrive, HDHub4u post/hoster, VegaMovies post/link, Pixeldrain,
    GDFlix, Hubdrive, Mediafire, Direct HTTP, Magnet):
    Returns ordered list of `(direct_url, optional_header)` candidates ready to download.
    """
    target = (url or "").strip()
    if not target or _depth > 2:
        return []

    if target.startswith("magnet:"):
        # Optional Real-Debrid instant magnet unrestrict if configured
        if os.getenv("REAL_DEBRID_API"):
            resolved, hdr = _try_wzml_direct(target)
            if isinstance(resolved, str) and resolved.startswith("http"):
                return [(resolved, hdr), (target, None)]
        return [(target, None)]

    candidates: list[tuple[str, str | None]] = []

    def _push(item, hdr=None):
        if isinstance(item, str) and item.startswith("http"):
            pair = (item, hdr)
            if pair not in candidates:
                candidates.append(pair)
        elif isinstance(item, dict):
            # WZML-X GoFile/multi-file dict format: {"contents": [{"url": ...}], "header": ...}
            dict_hdr = item.get("header") or hdr
            for entry in item.get("contents") or []:
                u = entry.get("url")
                if u and (u, dict_hdr) not in candidates:
                    candidates.append((u, dict_hdr))

    low = target.lower()

    # Handle VegaMovies or HDHub4u movie post page URLs directly
    if "vegamovi" in low:
        try:
            _, links = extract_download_links(target)
            picked = pick_best_vegamovies_link(links)
            if picked and picked.get("url"):
                return resolve_download_candidates(picked["url"], _depth=_depth + 1)
        except Exception as exc:
            logger.warning("Failed extracting VegaMovies post %s: %s", target, exc)

    if "hdhub4u" in low:
        try:
            _, links = extract_hdhub4u_links(target)
            picked = pick_best_vegamovies_link(links)
            if picked and picked.get("url"):
                return resolve_download_candidates(picked["url"], _depth=_depth + 1)
        except Exception as exc:
            logger.warning("Failed extracting HDHub4u post %s: %s", target, exc)

    if "cinevood" in low:
        try:
            _, links = extract_cinevood_links(target)
            picked = pick_best_vegamovies_link(links)
            if picked and picked.get("url"):
                return resolve_download_candidates(picked["url"], _depth=_depth + 1)
        except Exception as exc:
            logger.warning("Failed extracting CineVood post %s: %s", target, exc)

    # Handle HDHub4u intermediate/hoster links (HubCDN, HubDrive, GreenMotors, HBLinks, HubCloud /drive/ or hubcloud.php)
    if any(dom in low for dom in ("hubcdn.", "hubdrive.", "greenmotors.", "gadgetsweb.", "hblinks.", "cryptoinsights.", "gamerxyt.")) or (
        "hubcloud." in low and ("/drive/" in low or "hubcloud.php" in low)
    ):
        bypass_res = bypass_hdhub4u_url(target)
        raw_urls = extract_hdhub4u_candidate_urls(bypass_res)
        for raw_u in raw_urls:
            resolved, hdr = _try_wzml_direct(raw_u)
            if resolved:
                _push(resolved, hdr)
            else:
                _push(raw_u, None)
        return candidates

    if any(dom in low for dom in _NEXDRIVE_DOMAINS):
        bypass_res = bypass_nexdrive_url(target)
        raw_urls = extract_candidate_download_urls(bypass_res)
        for raw_u in raw_urls:
            resolved, hdr = _try_wzml_direct(raw_u)
            if resolved:
                _push(resolved, hdr)
            else:
                _push(raw_u, None)
        return candidates

    resolved, hdr = _try_wzml_direct(target)
    if resolved:
        _push(resolved, hdr)
    else:
        _push(target, None)
    return candidates


async def _run_subprocess(cmd_args: list[str], timeout: int = 3600) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", "Download timed out."

    return (
        proc.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


async def _download_with_aria2_rpc(uri: str, output_dir: Path, header: str | None = None, timeout: int = 3600) -> list[Path] | None:
    aria2_host = os.getenv("ARIA2_HOST")
    if not aria2_host or aria2p is None:
        return None
    aria2_port = int(os.getenv("ARIA2_PORT", "6800"))
    aria2_secret = os.getenv("ARIA2_SECRET", "")

    def _start():
        api = aria2p.API(aria2p.Client(host=aria2_host, port=aria2_port, secret=aria2_secret))
        opts = {"dir": str(output_dir), "seed-ratio": "0", "seed-time": "0"}
        if header:
            opts["header"] = header
        dl = api.add_uris([uri], options=opts)
        return api, dl.gid

    try:
        api, gid = await asyncio.to_thread(_start)
        elapsed = 0
        while elapsed < timeout:
            dl = await asyncio.to_thread(api.get_download, gid)
            if dl.is_complete:
                return [Path(f.path) for f in dl.files if Path(f.path).exists()]
            if dl.has_failed:
                return None
            await asyncio.sleep(3)
            elapsed += 3
    except Exception as exc:
        logger.warning("aria2p RPC error: %s", exc)
    return None


async def _download_with_qbittorrent(magnet_or_torrent: str, output_dir: Path, max_file_mb: int = 2000, timeout: int = 3600) -> DownloadResult | None:
    qbit_host = os.getenv("QBIT_HOST")
    if not qbit_host or qbittorrentapi is None:
        return None
    qbit_port = int(os.getenv("QBIT_PORT", "8080"))
    qbit_user = os.getenv("QBIT_USER", "admin")
    qbit_pass = os.getenv("QBIT_PASS", "adminadmin")
    tag = f"vg_{output_dir.name}"

    def _add():
        client = qbittorrentapi.Client(host=qbit_host, port=qbit_port, username=qbit_user, password=qbit_pass)
        client.auth_log_in()
        client.torrents_add(
            urls=magnet_or_torrent,
            save_path=str(output_dir),
            tags=tag,
            ratio_limit=0,
            seeding_time_limit=0,
        )
        return client

    try:
        client = await asyncio.to_thread(_add)
        elapsed = 0
        while elapsed < timeout:
            infos = await asyncio.to_thread(client.torrents_info, tag=tag)
            if infos:
                t = infos[0]
                if t.progress >= 1.0 or t.state in {"uploading", "stalledUP", "pausedUP", "stoppedUP"}:
                    files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
                    await asyncio.to_thread(client.torrents_delete, delete_files=False, torrent_hashes=t.hash)
                    return DownloadResult(success=bool(files), files=files, backend="qbittorrent", resolved_url=magnet_or_torrent)
            await asyncio.sleep(4)
            elapsed += 4
        return DownloadResult(success=False, backend="qbittorrent", error="qBittorrent download timed out.")
    except Exception as exc:
        logger.warning("qBittorrent error: %s", exc)
        return None


async def _download_with_aria2_cli(
    uri: str,
    output_dir: Path,
    header: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
) -> DownloadResult:
    aria2_bin = shutil.which("aria2c")
    if not aria2_bin:
        return DownloadResult(success=False, backend="aria2c_missing", error="aria2c binary not installed.")

    cmd_args = [
        aria2_bin,
        "--allow-overwrite=true",
        "--auto-file-renaming=true",
        "--continue=true",
        "--max-connection-per-server=10",
        "--split=10",
        "--min-split-size=10M",
        "--check-certificate=false",
        "--content-disposition-default-utf8=true",
        "--summary-interval=0",
        "--dir",
        str(output_dir),
    ]

    if uri.startswith("magnet:") or uri.lower().endswith(".torrent"):
        trackers = await asyncio.to_thread(_fetch_trackers)
        cmd_args.extend([
            "--seed-ratio=0",
            "--seed-time=0",
            "--bt-enable-lpd=true",
            "--bt-detach-seed-only=true",
            "--bt-stop-timeout=180",
            "--peer-id-prefix=-qB4520-",
            "--peer-agent=qBittorrent/4.5.2",
        ])
        if trackers:
            cmd_args.append(f"--bt-tracker={trackers}")

    if header:
        for h_line in str(header).splitlines():
            if h_line.strip():
                cmd_args.extend(["--header", h_line.strip()])

    cmd_args.append(uri)
    code, stdout, stderr = await _run_subprocess(cmd_args, timeout=timeout)
    files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
    if code == 0 and files:
        return DownloadResult(success=True, files=files, backend="aria2c", resolved_url=uri)

    err_msg = (stderr or stdout or f"aria2c exited with code {code}").strip()[-400:]
    return DownloadResult(success=False, files=files, backend="aria2c", resolved_url=uri, error=err_msg)


def _infer_filename_from_response(url: str, headers) -> str:
    cd = headers.get("Content-Disposition") or headers.get("content-disposition") or ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';\r\n]+)', cd, re.IGNORECASE)
    if m:
        name = unquote(m.group(1).strip())
        if name:
            return Path(name).name

    parsed = urlparse(url)
    candidate = unquote(Path(parsed.path).name)
    if candidate and "." in candidate:
        return candidate
    return "downloaded_movie.mp4"


def _http_stream_download_sync(url: str, output_dir: Path, header: str | None = None, max_file_mb: int = 2000) -> DownloadResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }
    if header:
        for line in str(header).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                req_headers[k.strip()] = v.strip()

    max_bytes = max_file_mb * 1024 * 1024 if max_file_mb > 0 else None

    def _stream_with(sess, is_cffi=False):
        with sess.get(url, headers=req_headers, stream=True, timeout=60, allow_redirects=True) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                return DownloadResult(success=False, backend="http_stream", resolved_url=url, error="URL returned HTML instead of media file.")

            filename = _infer_filename_from_response(str(resp.url), resp.headers)
            dest = output_dir / filename
            total = 0
            with open(dest, "wb") as f:
                iterator = resp.iter_content(chunk_size=1024 * 1024) if not is_cffi else resp.iter_content(chunk_size=1024 * 1024)
                for chunk in iterator:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if max_bytes and total > max_bytes:
                        raise ValueError(f"File exceeds MAX_TELEGRAM_FILE_MB ({max_file_mb} MB)")
                    f.write(chunk)
            if dest.exists() and dest.stat().st_size > 0:
                return DownloadResult(success=True, files=[dest], backend="http_stream", resolved_url=url)
            return DownloadResult(success=False, backend="http_stream", resolved_url=url, error="Empty file downloaded.")

    if _cffi_requests is not None:
        try:
            sess = _cffi_requests.Session(impersonate="chrome")
            if CurlOpt is not None:
                try:
                    sess.curl.setopt(CurlOpt.IPRESOLVE, 1)
                    sess.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
                except Exception:
                    pass
            return _stream_with(sess, is_cffi=True)
        except Exception as exc:
            logger.debug("curl_cffi stream failed (%s), trying requests", exc)

    try:
        sess = _stdlib_requests.Session()
        return _stream_with(sess, is_cffi=False)
    except Exception as exc:
        return DownloadResult(success=False, backend="http_stream", resolved_url=url, error=str(exc))


def _ytdlp_download_sync(url: str, output_dir: Path, max_file_mb: int = 2000) -> DownloadResult:
    if YoutubeDL is None:
        return DownloadResult(success=False, backend="yt-dlp", error="yt-dlp not installed.")

    output_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "outtmpl": str(output_dir / "%(title).120s [%(id)s].%(ext)s"),
        "format": "bestvideo+bestaudio/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }
    try:
        with YoutubeDL(opts) as ydl:
            ydl.download([url])
        files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
        if files:
            return DownloadResult(success=True, files=files, backend="yt-dlp", resolved_url=url)
        return DownloadResult(success=False, backend="yt-dlp", resolved_url=url, error="yt-dlp produced no media file.")
    except Exception as exc:
        return DownloadResult(success=False, backend="yt-dlp", resolved_url=url, error=str(exc))


async def download_from_magnet(
    magnet_uri: str,
    output_dir: Path,
    downloader_cmd: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
) -> DownloadResult:
    """Download a magnet/.torrent URI using custom cmd, qBittorrent, aria2p RPC, or aria2c CLI."""
    output_dir.mkdir(parents=True, exist_ok=True)

    if downloader_cmd:
        formatted = downloader_cmd.replace("{magnet}", magnet_uri).replace("{output_dir}", str(output_dir))
        cmd_args = shlex.split(formatted)
        code, stdout, stderr = await _run_subprocess(cmd_args, timeout=timeout)
        files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
        if code == 0 and files:
            return DownloadResult(success=True, files=files, backend="custom_cmd", resolved_url=magnet_uri)
        err_msg = (stderr or stdout or f"Exited with code {code}").strip()[-400:]
        return DownloadResult(success=False, files=files, backend="custom_cmd", error=err_msg)

    # Try Real-Debrid instant magnet unrestrict first if configured
    candidates = await asyncio.to_thread(resolve_download_candidates, magnet_uri)
    for cand_url, hdr in candidates:
        if cand_url.startswith("http"):
            res = await download_direct_url(cand_url, output_dir, header=hdr, max_file_mb=max_file_mb, timeout=timeout)
            if res.success:
                return res

    # Try qBittorrent if configured
    qbit_res = await _download_with_qbittorrent(magnet_uri, output_dir, max_file_mb=max_file_mb, timeout=timeout)
    if qbit_res is not None and qbit_res.success:
        return qbit_res

    # Try aria2p RPC if configured
    rpc_files = await _download_with_aria2_rpc(magnet_uri, output_dir, timeout=timeout)
    if rpc_files:
        return DownloadResult(success=True, files=rpc_files, backend="aria2p_rpc", resolved_url=magnet_uri)

    # Try aria2c CLI (with WZML-X tracker list & flags)
    aria_res = await _download_with_aria2_cli(magnet_uri, output_dir, max_file_mb=max_file_mb, timeout=timeout)
    if aria_res.success:
        return aria_res

    return aria_res


async def download_direct_url(
    url: str,
    output_dir: Path,
    header: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
) -> DownloadResult:
    """
    Download a direct HTTP/HTTPS URL using aria2p RPC, aria2c CLI, pure Python streaming, or yt-dlp.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    rpc_files = await _download_with_aria2_rpc(url, output_dir, header=header, timeout=timeout)
    if rpc_files:
        return DownloadResult(success=True, files=rpc_files, backend="aria2p_rpc", resolved_url=url)

    if shutil.which("aria2c"):
        aria_res = await _download_with_aria2_cli(url, output_dir, header=header, max_file_mb=max_file_mb, timeout=timeout)
        if aria_res.success:
            return aria_res

    stream_res = await asyncio.to_thread(_http_stream_download_sync, url, output_dir, header, max_file_mb)
    if stream_res.success:
        return stream_res

    if YoutubeDL is not None:
        yt_res = await asyncio.to_thread(_ytdlp_download_sync, url, output_dir, max_file_mb)
        if yt_res.success:
            return yt_res

    return stream_res


async def download_any(
    source_url: str,
    output_dir: Path,
    downloader_cmd: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
    extract_zips: bool = True,
) -> DownloadResult:
    """
    Universal WZML-X + NexDrive entrypoint:
    Accepts magnet, .torrent, NexDrive/VCloud/HubCloud/FastDL, WZML-X supported hosters,
    direct HTTP/HTTPS links, or yt-dlp links; resolves and downloads files into `output_dir`.
    """
    target = (source_url or "").strip()
    if not target:
        return DownloadResult(success=False, error="Empty source URL.")

    if target.startswith("magnet:") or target.lower().endswith(".torrent"):
        res = await download_from_magnet(
            target,
            output_dir=output_dir,
            downloader_cmd=downloader_cmd,
            max_file_mb=max_file_mb,
            timeout=timeout,
        )
    else:
        candidates = await asyncio.to_thread(resolve_download_candidates, target)
        if not candidates:
            return DownloadResult(success=False, backend="resolver", error=f"No downloadable links resolved from {target}")

        last_res = DownloadResult(success=False, error="All candidate mirrors failed.")
        res = last_res
        for cand_url, hdr in candidates:
            if cand_url.startswith("magnet:"):
                res = await download_from_magnet(
                    cand_url,
                    output_dir=output_dir,
                    downloader_cmd=downloader_cmd,
                    max_file_mb=max_file_mb,
                    timeout=timeout,
                )
            else:
                res = await download_direct_url(
                    cand_url,
                    output_dir=output_dir,
                    header=hdr,
                    max_file_mb=max_file_mb,
                    timeout=timeout,
                )
            if res.success and res.files:
                break
            last_res = res

    if res.success and res.files and extract_zips:
        res.files = await asyncio.to_thread(extract_zip_videos, res.files, output_dir, max_file_mb)

    return res
