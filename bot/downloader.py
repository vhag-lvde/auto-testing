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
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse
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

try:
    from bot.seedr_client import cleanup_seedr_cloud_sync, is_seedr_configured, seedr_fetch_direct_urls
except ImportError:
    def is_seedr_configured() -> bool:
        return False

    def cleanup_seedr_cloud_sync(*args, **kwargs):
        return None

    async def seedr_fetch_direct_urls(*args, **kwargs):
        return None, [], "bot.seedr_client not installed"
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


def _estimate_size_mb(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(gb|gib|mb|mib)\b", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("g"):
        return val * 1024.0
    return val


def pick_best_magnet(
    qualities: list[dict],
    preferred_qualities: list[str] | None = None,
    max_file_mb: int = 2000,
) -> dict | None:
    valid = [q for q in (qualities or []) if q.get("magnet")]
    if not valid:
        return None

    # Filter out magnets whose stated size exceeds Telegram upload limit
    within_limit = []
    for item in valid:
        est = _estimate_size_mb(item.get("quality"))
        if est is None or max_file_mb <= 0 or est <= max_file_mb:
            within_limit.append(item)

    pool = within_limit
    if not pool:
        return None
    prefs = preferred_qualities or ["1080p", "720p", "480p", "2160p", "4k"]
    for pref in prefs:
        for item in pool:
            label = (item.get("quality") or "").lower()
            if pref in label:
                return item
    return pool[0]


def pick_ordered_vegamovies_links(
    links: list[dict],
    preferred_qualities: list[str] | None = None,
    max_file_mb: int = 2000,
) -> list[dict]:
    """
    Return candidate links ordered by `preferred_qualities`, filtering out links
    whose stated size exceeds `max_file_mb` (when a limit is set).
    """
    if not links:
        return []

    prefs = preferred_qualities or ["1080p", "720p", "480p", "2160p", "4k"]
    non_batch = [item for item in links if item.get("type") != "batch_zip"]
    pool = non_batch or links

    if max_file_mb > 0:
        sized_pool = []
        for item in pool:
            est = _estimate_size_mb(f"{item.get('heading') or ''} {item.get('server') or ''}")
            if est is None or est <= max_file_mb:
                sized_pool.append(item)
        pool = sized_pool

    def _rank_server(item: dict) -> int:
        url = (item.get("url") or "").lower()
        srv = (item.get("server") or "").lower()
        if "nexdrive" in url or "mobilejsr" in url:
            return 0
        if "vcloud" in url or "mcloud" in url or "g-direct" in srv or "hubcdn" in url:
            return 1
        if "fastdl" in url or "hubcloud" in url or "hubdrive" in url:
            return 2
        return 3

    ordered: list[dict] = []
    for pref in prefs:
        matching = [item for item in pool if pref in (item.get("quality") or "").lower()]
        matching.sort(key=_rank_server)
        for item in matching:
            if item not in ordered:
                ordered.append(item)

    remaining = sorted([item for item in pool if item not in ordered], key=_rank_server)
    ordered.extend(remaining)
    return ordered


def pick_best_vegamovies_link(
    links: list[dict],
    preferred_qualities: list[str] | None = None,
    max_file_mb: int = 2000,
) -> dict | None:
    """
    Pick the best single-file or episode link matching `preferred_qualities` within `max_file_mb`.
    """
    ordered = pick_ordered_vegamovies_links(links, preferred_qualities=preferred_qualities, max_file_mb=max_file_mb)
    return ordered[0] if ordered else None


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
    if os.getenv("REAL_DEBRID_API"):
        backends.append("real_debrid")
    if is_seedr_configured():
        backends.append("seedr.cc")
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
        if "filebee" in url.lower() or "Key not found" in msg:
            logger.debug("Skipping dead share hoster %s: %s", url, msg)
            return None, None
        logger.warning("WZML direct_link_generator failed for %s: %s", url, msg)
        return None, None
    except Exception as exc:
        logger.warning("WZML direct_link_generator unexpected error for %s: %s", url, exc)
        return None, None


def _unwrap_dl_url(url: str) -> str:
    if not url:
        return url
    val = url.strip()
    if "dl.php" in val and "link=" in val:
        inner = parse_qs(urlparse(val).query).get("link", [None])[0]
        if inner and inner.startswith("http"):
            return inner
        cleaned = re.sub(r"^https?://[^/]+/dl\.php\?link=", "", val)
        if cleaned.startswith("http"):
            return cleaned
    return val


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
                return [(_unwrap_dl_url(resolved), hdr), (target, None)]
            if isinstance(resolved, dict) and resolved.get("contents"):
                items = sorted(
                    resolved["contents"],
                    key=lambda x: (
                        Path(str(x.get("filename") or "")).suffix.lower() in VIDEO_EXTENSIONS,
                        int(x.get("bytes") or 0),
                    ),
                    reverse=True,
                )
                rd_pairs = [(_unwrap_dl_url(it["url"]), hdr) for it in items if it.get("url")]
                if rd_pairs:
                    rd_pairs.append((target, None))
                    return rd_pairs
        return [(target, None)]

    candidates: list[tuple[str, str | None]] = []

    def _unwrap(u: str) -> str:
        if "dl.php" in u and "link=" in u:
            inner = parse_qs(urlparse(u).query).get("link", [None])[0]
            if inner and inner.startswith("http"):
                return inner
        return u

    def _push(item, hdr=None):
        if isinstance(item, str) and item.startswith("http"):
            clean_u = _unwrap(item)
            pair = (clean_u, hdr)
            if pair not in candidates:
                candidates.append(pair)
        elif isinstance(item, dict):
            # WZML-X GoFile/multi-file dict format: {"contents": [{"url": ...}], "header": ...}
            dict_hdr = item.get("header") or hdr
            for entry in item.get("contents") or []:
                u = entry.get("url")
                if u:
                    clean_u = _unwrap(u)
                    if (clean_u, dict_hdr) not in candidates:
                        candidates.append((clean_u, dict_hdr))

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
        return _expand_raw_urls_to_candidates(raw_urls)

    if any(dom in low for dom in _NEXDRIVE_DOMAINS):
        bypass_res = bypass_nexdrive_url(target)
        raw_urls = extract_candidate_download_urls(bypass_res)
        return _expand_raw_urls_to_candidates(raw_urls)

    resolved, hdr = _try_wzml_direct(target)
    if resolved:
        _push(resolved, hdr)
    else:
        _push(target, None)
    return candidates


def _parse_size_token_bytes(token: str) -> int:
    m = re.match(r"(\d+(?:\.\d+)?)\s*(GiB|GB|MiB|MB|KiB|KB|B)", (token or "").strip(), re.IGNORECASE)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("g"):
        return int(val * 1024 * 1024 * 1024)
    if unit.startswith("m"):
        return int(val * 1024 * 1024)
    if unit.startswith("k"):
        return int(val * 1024)
    return int(val)


async def _emit_progress_async(progress_cb: Callable[[dict], Any] | None, payload: dict) -> None:
    if not progress_cb:
        return
    try:
        res = progress_cb(payload)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        pass


def _emit_progress_threadsafe(
    progress_cb: Callable[[dict], Any] | None,
    loop: asyncio.AbstractEventLoop | None,
    payload: dict,
) -> None:
    if not progress_cb:
        return
    try:
        if loop and loop.is_running():
            if asyncio.iscoroutinefunction(progress_cb):
                asyncio.run_coroutine_threadsafe(progress_cb(payload), loop)
            else:
                def _call():
                    r = progress_cb(payload)
                    if asyncio.iscoroutine(r):
                        asyncio.create_task(r)
                loop.call_soon_threadsafe(_call)
        else:
            res = progress_cb(payload)
            if asyncio.iscoroutine(res):
                res.close()
    except Exception:
        pass


def _default_start_stall_timeout() -> int:
    try:
        return max(0, int(os.getenv("DOWNLOAD_START_TIMEOUT", "35") or "35"))
    except ValueError:
        return 35


def _has_active_media_bytes(output_dir: Path | None) -> bool:
    if not output_dir or not output_dir.exists():
        return False
    try:
        for p in output_dir.rglob("*"):
            if p.is_file() and p.suffix.lower() not in {".aria2", ".torrent"}:
                if p.stat().st_size > 4096:
                    return True
    except Exception:
        pass
    return False


async def _run_subprocess(
    cmd_args: list[str],
    timeout: int = 3600,
    progress_cb: Callable[[dict], Any] | None = None,
    output_dir: Path | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stall_lim = _default_start_stall_timeout() if start_stall_timeout is None else max(0, int(start_stall_timeout))
    out_lines: list[str] = []
    start_ts = time.monotonic()
    has_started = False
    abort_reason: list[str | None] = [None]
    abort_code: list[int] = [0]

    async def _read_stdout():
        nonlocal has_started
        if not proc.stdout:
            return
        while True:
            raw_line = await proc.stdout.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            out_lines.append(line)
            if len(out_lines) > 60:
                out_lines.pop(0)
            m_prog = re.search(
                r"(\d+(?:\.\d+)?(?:GiB|MiB|KiB|GB|MB|KB|B))/(\d+(?:\.\d+)?(?:GiB|MiB|KiB|GB|MB|KB|B))\((\d+)%\).*?DL:([^\s\]]+)(?:.*?ETA:([^\s\]]+))?",
                line,
                re.IGNORECASE,
            )
            if m_prog:
                cur_b = _parse_size_token_bytes(m_prog.group(1))
                tot_b = _parse_size_token_bytes(m_prog.group(2))
                pct = float(m_prog.group(3))
                speed_b = _parse_size_token_bytes(m_prog.group(4))
                eta = m_prog.group(5) or ""
                if cur_b > 0 or speed_b > 0:
                    has_started = True
                if progress_cb:
                    await _emit_progress_async(
                        progress_cb,
                        {
                            "stage": "downloading",
                            "backend": "aria2c",
                            "current": cur_b,
                            "total": tot_b,
                            "percent": pct,
                            "speed_bps": float(speed_b) if speed_b else None,
                            "eta": eta,
                        },
                    )

    async def _read_stderr():
        if not proc.stderr:
            return ""
        data = await proc.stderr.read()
        return data.decode("utf-8", errors="replace")

    async def _watchdog():
        nonlocal has_started
        while proc.returncode is None:
            if cancel_event is not None and cancel_event.is_set():
                abort_code[0] = -2
                abort_reason[0] = "Cancelled by user."
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                return
            if not has_started and stall_lim > 0:
                if _has_active_media_bytes(output_dir):
                    has_started = True
                elif (time.monotonic() - start_ts) >= stall_lim:
                    abort_code[0] = -3
                    abort_reason[0] = f"Download did not start within {stall_lim}s (0% stall)."
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    return
            await asyncio.sleep(1.0)

    watch_task = asyncio.create_task(_watchdog())
    try:
        _, stderr_text = await asyncio.wait_for(
            asyncio.gather(_read_stdout(), _read_stderr()),
            timeout=timeout,
        )
        await asyncio.wait_for(proc.wait(), timeout=max(5.0, timeout - (time.monotonic() - start_ts)))
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return -1, "\n".join(out_lines), "Download timed out."
    finally:
        if not watch_task.done():
            watch_task.cancel()
            try:
                await watch_task
            except asyncio.CancelledError:
                pass

    if abort_reason[0]:
        return abort_code[0], "\n".join(out_lines), abort_reason[0]

    return proc.returncode or 0, "\n".join(out_lines), stderr_text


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
    progress_cb: Callable[[dict], Any] | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DownloadResult:
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", resolved_url=uri, error="Cancelled by user.")

    aria2_bin = shutil.which("aria2c")
    if not aria2_bin:
        return DownloadResult(success=False, backend="aria2c_missing", error="aria2c binary not installed.")

    stall_lim = _default_start_stall_timeout() if start_stall_timeout is None else max(0, int(start_stall_timeout))
    is_bt = uri.startswith("magnet:") or uri.lower().endswith(".torrent")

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
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        f"--summary-interval={3 if (progress_cb or stall_lim > 0) else 0}",
        "--dir",
        str(output_dir),
    ]

    if is_bt:
        trackers = await asyncio.to_thread(_fetch_trackers)
        bt_stop = int(os.getenv("TORRENT_STOP_TIMEOUT", "45"))
        if start_stall_timeout is None and bt_stop > 0:
            stall_lim = max(stall_lim, bt_stop)
        cmd_args.extend([
            "--seed-ratio=0",
            "--seed-time=0",
            "--bt-enable-lpd=true",
            "--bt-detach-seed-only=true",
            f"--bt-stop-timeout={bt_stop}",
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
    code, stdout, stderr = await _run_subprocess(
        cmd_args,
        timeout=timeout,
        progress_cb=progress_cb,
        output_dir=output_dir,
        start_stall_timeout=stall_lim,
        cancel_event=cancel_event,
    )
    if code == -2:
        return DownloadResult(success=False, backend="cancelled", resolved_url=uri, error="Cancelled by user.")

    files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
    if code == 0 and files:
        return DownloadResult(success=True, files=files, backend="aria2c", resolved_url=uri)

    if code == -3:
        return DownloadResult(success=False, files=[], backend="stalled_0pct", resolved_url=uri, error=stderr or "Download stalled at 0%.")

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


def _http_stream_download_sync(
    url: str,
    output_dir: Path,
    header: str | None = None,
    max_file_mb: int = 2000,
    progress_cb: Callable[[dict], Any] | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DownloadResult:
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")

    output_dir.mkdir(parents=True, exist_ok=True)
    stall_lim = _default_start_stall_timeout() if start_stall_timeout is None else max(0, int(start_stall_timeout))
    req_timeout = min(30, stall_lim) if stall_lim > 0 else 60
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

    def _stream_with(sess):
        try:
            with sess.get(url, headers=req_headers, stream=True, timeout=req_timeout, allow_redirects=True) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    return DownloadResult(success=False, backend="http_stream", resolved_url=url, error="URL returned HTML instead of media file.")

                clen = resp.headers.get("Content-Length")
                total_bytes = int(clen) if (clen and str(clen).isdigit()) else 0
                if max_bytes and total_bytes > max_bytes:
                    return DownloadResult(
                        success=False,
                        backend="http_stream_size_limit",
                        resolved_url=url,
                        error=f"File size ({total_bytes / (1024 * 1024):.1f} MB) exceeds MAX_TELEGRAM_FILE_MB ({max_file_mb} MB)",
                    )

                filename = _infer_filename_from_response(str(resp.url), resp.headers)
                dest = output_dir / filename[:180]
                total = 0
                start_ts = time.monotonic()
                last_emit = 0.0
                with open(dest, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=256 * 1024):
                        if cancel_event is not None and cancel_event.is_set():
                            return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")
                        if not chunk:
                            if total == 0 and stall_lim > 0 and (time.monotonic() - start_ts) >= stall_lim:
                                return DownloadResult(
                                    success=False,
                                    backend="stalled_0pct",
                                    resolved_url=url,
                                    error=f"Download did not start within {stall_lim}s (0% stall).",
                                )
                            continue
                        total += len(chunk)
                        if max_bytes and total > max_bytes:
                            raise ValueError(f"File exceeds MAX_TELEGRAM_FILE_MB ({max_file_mb} MB)")
                        f.write(chunk)
                        now = time.monotonic()
                        if progress_cb and (now - last_emit >= 2.5 or (total_bytes and total >= total_bytes)):
                            last_emit = now
                            elapsed = max(0.01, now - start_ts)
                            speed = total / elapsed
                            pct = (total * 100.0 / total_bytes) if total_bytes else 0.0
                            _emit_progress_threadsafe(
                                progress_cb,
                                loop,
                                {
                                    "stage": "downloading",
                                    "backend": "http_stream",
                                    "current": total,
                                    "total": total_bytes,
                                    "percent": pct,
                                    "speed_bps": speed,
                                },
                            )
                if dest.exists() and dest.stat().st_size > 0:
                    return DownloadResult(success=True, files=[dest], backend="http_stream", resolved_url=url)
                return DownloadResult(success=False, backend="http_stream", resolved_url=url, error="Empty file downloaded.")
        finally:
            sess.close()

    try:
        res = _stream_with(_stdlib_requests.Session())
        if res.backend == "cancelled" or (cancel_event is not None and cancel_event.is_set()):
            return res
        if res.success or res.backend == "http_stream_size_limit":
            return res
        last_err = res.error or "http_stream failed"
    except Exception as exc:
        last_err = str(exc)

    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")

    if _cffi_requests is not None:
        try:
            res = _stream_with(_cffi_requests.Session(impersonate="chrome"))
            if res.backend == "cancelled" or res.success or res.backend == "http_stream_size_limit":
                return res
            last_err = res.error or last_err
        except Exception as exc:
            last_err = str(exc)

        if cancel_event is not None and cancel_event.is_set():
            return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")

        proxy_url = (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip()
        if proxy_url and ("403" in last_err or "timeout" in last_err.lower() or "connection" in last_err.lower()):
            try:
                p_sess = _cffi_requests.Session(impersonate="chrome")
                p_sess.proxies = {"http": proxy_url, "https": proxy_url}
                return _stream_with(p_sess)
            except Exception as exc:
                last_err = str(exc)

    return DownloadResult(success=False, backend="http_stream", resolved_url=url, error=last_err)


def _ytdlp_download_sync(
    url: str,
    output_dir: Path,
    max_file_mb: int = 2000,
    progress_cb: Callable[[dict], Any] | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DownloadResult:
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")

    if YoutubeDL is None:
        return DownloadResult(success=False, backend="yt-dlp", error="yt-dlp not installed.")

    clean_url = _unwrap_dl_url(url)
    if "dl.php" in clean_url.lower() and "link=" in clean_url.lower():
        return DownloadResult(success=False, backend="yt-dlp", resolved_url=clean_url, error="Skipped unresolved dl.php redirect wrapper.")

    output_dir.mkdir(parents=True, exist_ok=True)
    stall_lim = _default_start_stall_timeout() if start_stall_timeout is None else max(0, int(start_stall_timeout))
    last_emit = [0.0]
    has_started = [False]
    start_ts = time.monotonic()

    def _hook(d: dict):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Cancelled by user.")

        cur = int(d.get("downloaded_bytes") or 0)
        if cur > 0:
            has_started[0] = True
        elif not has_started[0] and stall_lim > 0 and (time.monotonic() - start_ts) >= stall_lim:
            raise RuntimeError(f"Download did not start within {stall_lim}s (0% stall).")

        if not progress_cb or d.get("status") != "downloading":
            return
        now = time.monotonic()
        if now - last_emit[0] < 2.5:
            return
        last_emit[0] = now
        tot = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
        pct = (cur * 100.0 / tot) if tot else 0.0
        _emit_progress_threadsafe(
            progress_cb,
            loop,
            {
                "stage": "downloading",
                "backend": "yt-dlp",
                "current": cur,
                "total": tot,
                "percent": pct,
                "speed_bps": d.get("speed"),
                "eta": d.get("eta"),
            },
        )

    opts = {
        "outtmpl": str(output_dir / "%(title).60B [%(id).24B].%(ext)s"),
        "trim_file_name": 150,
        "format": "bestvideo+bestaudio/best",
        "merge_output_format": "mp4",
        "socket_timeout": min(30, stall_lim) if stall_lim > 0 else 30,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [_hook],
    }
    if max_file_mb > 0:
        opts["max_filesize"] = max_file_mb * 1024 * 1024
    try:
        with YoutubeDL(opts) as ydl:
            ydl.download([clean_url])
        if cancel_event is not None and cancel_event.is_set():
            return DownloadResult(success=False, backend="cancelled", resolved_url=clean_url, error="Cancelled by user.")
        files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
        if files:
            return DownloadResult(success=True, files=files, backend="yt-dlp", resolved_url=clean_url)
        return DownloadResult(success=False, backend="yt-dlp", resolved_url=clean_url, error="yt-dlp produced no media file.")
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            return DownloadResult(success=False, backend="cancelled", resolved_url=clean_url, error="Cancelled by user.")
        return DownloadResult(success=False, backend="yt-dlp", resolved_url=clean_url, error=str(exc))


async def download_from_magnet(
    magnet_uri: str,
    output_dir: Path,
    downloader_cmd: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
    progress_cb: Callable[[dict], Any] | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DownloadResult:
    """Download a magnet/.torrent URI using custom cmd, Seedr, qBittorrent, aria2p RPC, or aria2c CLI."""
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", resolved_url=magnet_uri, error="Cancelled by user.")

    output_dir.mkdir(parents=True, exist_ok=True)

    if downloader_cmd:
        formatted = downloader_cmd.replace("{magnet}", magnet_uri).replace("{output_dir}", str(output_dir))
        cmd_args = shlex.split(formatted)
        code, stdout, stderr = await _run_subprocess(
            cmd_args,
            timeout=timeout,
            output_dir=output_dir,
            start_stall_timeout=start_stall_timeout,
            cancel_event=cancel_event,
        )
        if code == -2:
            return DownloadResult(success=False, backend="cancelled", resolved_url=magnet_uri, error="Cancelled by user.")
        files = collect_downloaded_files(output_dir, max_file_mb=max_file_mb)
        if code == 0 and files:
            return DownloadResult(success=True, files=files, backend="custom_cmd", resolved_url=magnet_uri)
        err_msg = (stderr or stdout or f"Exited with code {code}").strip()[-400:]
        return DownloadResult(success=False, files=files, backend="custom_cmd", error=err_msg)

    # Try Real-Debrid instant magnet unrestrict first if configured
    candidates = await asyncio.to_thread(resolve_download_candidates, magnet_uri)
    for cand_url, hdr in candidates:
        if cancel_event is not None and cancel_event.is_set():
            return DownloadResult(success=False, backend="cancelled", resolved_url=magnet_uri, error="Cancelled by user.")
        if cand_url.startswith("http"):
            res = await download_direct_url(
                cand_url,
                output_dir,
                header=hdr,
                max_file_mb=max_file_mb,
                timeout=timeout,
                progress_cb=progress_cb,
                start_stall_timeout=start_stall_timeout,
                cancel_event=cancel_event,
            )
            if res.backend == "cancelled" or (cancel_event is not None and cancel_event.is_set()):
                return res
            if res.success:
                return res

    # Try Seedr.cc cloud torrent leecher (free 2GB) if configured
    if magnet_uri.startswith("magnet:") and is_seedr_configured():
        seedr_lock, seedr_items, seedr_err = await seedr_fetch_direct_urls(
            magnet_uri,
            max_file_mb=max_file_mb,
            cancel_event=cancel_event,
        )
        if seedr_lock is not None:
            try:
                for direct_url, _, _ in seedr_items:
                    if cancel_event is not None and cancel_event.is_set():
                        return DownloadResult(success=False, backend="cancelled", resolved_url=magnet_uri, error="Cancelled by user.")
                    res = await download_direct_url(
                        direct_url,
                        output_dir,
                        max_file_mb=max_file_mb,
                        timeout=timeout,
                        progress_cb=progress_cb,
                        start_stall_timeout=start_stall_timeout,
                        cancel_event=cancel_event,
                    )
                    if res.backend == "cancelled":
                        return res
                    if res.success:
                        res.backend = f"seedr+{res.backend}"
                        return res
            finally:
                await asyncio.to_thread(cleanup_seedr_cloud_sync)
                seedr_lock.release()
        elif seedr_err:
            if cancel_event is not None and cancel_event.is_set():
                return DownloadResult(success=False, backend="cancelled", resolved_url=magnet_uri, error="Cancelled by user.")
            logger.warning("Seedr.cc fallback skipped for magnet: %s", seedr_err)

    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", resolved_url=magnet_uri, error="Cancelled by user.")

    # Try qBittorrent if configured
    qbit_res = await _download_with_qbittorrent(magnet_uri, output_dir, max_file_mb=max_file_mb, timeout=timeout)
    if qbit_res is not None and qbit_res.success:
        return qbit_res

    # Try aria2p RPC if configured
    rpc_files = await _download_with_aria2_rpc(magnet_uri, output_dir, timeout=timeout)
    if rpc_files:
        return DownloadResult(success=True, files=rpc_files, backend="aria2p_rpc", resolved_url=magnet_uri)

    # Try aria2c CLI (with WZML-X tracker list & flags)
    aria_res = await _download_with_aria2_cli(
        magnet_uri,
        output_dir,
        max_file_mb=max_file_mb,
        timeout=timeout,
        progress_cb=progress_cb,
        start_stall_timeout=start_stall_timeout,
        cancel_event=cancel_event,
    )
    if aria_res.success:
        return aria_res

    return aria_res


def _inspect_remote_url(url: str, header: str | None = None) -> tuple[str, float | None]:
    """Resolve HTTP redirects (unwrapping dl.php?link=...) and return `(final_url, content_length_mb)`."""
    import requests as _requests

    clean_url = _unwrap_dl_url(url)
    req_headers: dict[str, str] = {"User-Agent": "Mozilla/5.0"}
    if header:
        for line in header.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip():
                    req_headers[k.strip()] = v.strip()
    try:
        resp = _requests.head(clean_url, headers=req_headers, allow_redirects=True, timeout=10)
        final_u = _unwrap_dl_url(str(resp.url or clean_url))
        if final_u != clean_url and "dl.php" in str(resp.url or ""):
            try:
                resp2 = _requests.head(final_u, headers=req_headers, allow_redirects=True, timeout=10)
                cl2 = resp2.headers.get("Content-Length") or resp2.headers.get("content-length")
                if cl2 and str(cl2).isdigit():
                    return _unwrap_dl_url(str(resp2.url or final_u)), int(cl2) / (1024 * 1024)
            except Exception:
                pass
            return final_u, None
        cl = resp.headers.get("Content-Length") or resp.headers.get("content-length")
        if cl and str(cl).isdigit():
            return final_u, int(cl) / (1024 * 1024)
        return final_u, None
    except Exception:
        return clean_url, None


def _check_remote_size_mb(url: str, header: str | None = None) -> float | None:
    """Return remote Content-Length in MiB via a fast HEAD request, or None if unknown."""
    _, size_mb = _inspect_remote_url(url, header)
    return size_mb


async def download_direct_url(
    url: str,
    output_dir: Path,
    header: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
    progress_cb: Callable[[dict], Any] | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DownloadResult:
    """
    Download a direct HTTP/HTTPS URL using aria2p RPC, aria2c CLI, pure Python streaming, or yt-dlp.
    """
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")

    output_dir.mkdir(parents=True, exist_ok=True)
    loop = asyncio.get_running_loop()

    resolved_url, remote_mb = await asyncio.to_thread(_inspect_remote_url, url, header)
    url = _unwrap_dl_url(resolved_url or url)

    if remote_mb is not None and remote_mb > max_file_mb:
        logger.info("Skipping oversized remote URL (%.1f MiB > %d MiB): %s", remote_mb, max_file_mb, url)
        return DownloadResult(
            success=False,
            error=f"Remote file too large ({remote_mb:.1f} MiB > {max_file_mb} MiB limit)",
            backend="size_limit",
            resolved_url=url,
        )

    rpc_files = await _download_with_aria2_rpc(url, output_dir, header=header, timeout=timeout)
    if rpc_files:
        return DownloadResult(success=True, files=rpc_files, backend="aria2p_rpc", resolved_url=url)

    if shutil.which("aria2c"):
        aria_res = await _download_with_aria2_cli(
            url,
            output_dir,
            header=header,
            max_file_mb=max_file_mb,
            timeout=timeout,
            progress_cb=progress_cb,
            start_stall_timeout=start_stall_timeout,
            cancel_event=cancel_event,
        )
        if aria_res.backend == "cancelled" or (cancel_event is not None and cancel_event.is_set()):
            return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")
        if aria_res.success:
            return aria_res
        if "size_limit" in (aria_res.backend or "") or (
            aria_res.error and ("too large" in aria_res.error.lower() or "exceed" in aria_res.error.lower())
        ):
            return aria_res
        # Clean up any partial oversized files left by aria2c if bigger than limit
        max_bytes = max_file_mb * 1024 * 1024
        for p in list(output_dir.rglob("*")):
            if p.is_file() and p.stat().st_size > max_bytes:
                size_mb = p.stat().st_size / (1024 * 1024)
                p.unlink(missing_ok=True)
                return DownloadResult(
                    success=False,
                    error=f"Downloaded file too large ({size_mb:.1f} MiB > {max_file_mb} MiB limit)",
                    backend="size_limit",
                    resolved_url=url,
                )

    stream_res = await asyncio.to_thread(
        _http_stream_download_sync,
        url,
        output_dir,
        header,
        max_file_mb,
        progress_cb,
        loop,
        start_stall_timeout,
        cancel_event,
    )
    if stream_res.backend == "cancelled" or (cancel_event is not None and cancel_event.is_set()):
        return DownloadResult(success=False, backend="cancelled", resolved_url=url, error="Cancelled by user.")
    if stream_res.success:
        return stream_res
    if stream_res.backend == "http_stream_size_limit" or (
        stream_res.error
        and (
            "too large" in stream_res.error.lower()
            or "http 4" in stream_res.error.lower()
            or "status 4" in stream_res.error.lower()
            or "403 client error" in stream_res.error.lower()
            or "404 client error" in stream_res.error.lower()
            or "403 forbidden" in stream_res.error.lower()
        )
    ):
        return stream_res

    if YoutubeDL is not None:
        yt_res = await asyncio.to_thread(
            _ytdlp_download_sync,
            url,
            output_dir,
            max_file_mb,
            progress_cb,
            loop,
            start_stall_timeout,
            cancel_event,
        )
        if yt_res.success:
            return yt_res
        return yt_res

    return stream_res


def check_free_disk_mb(path: Path) -> float:
    """Return available disk space in MiB for `path` (or its existing parent)."""
    target = path if path.exists() else path.parent
    while target and not target.exists() and target.parent != target:
        target = target.parent
    usage = shutil.disk_usage(str(target or "."))
    return usage.free / (1024 * 1024)


def _pixeldrain_direct_fallback(url: str) -> str | None:
    m = re.match(r"https?://pixeldrain\.(?:dev|com|net)/u/([A-Za-z0-9_-]+)", (url or "").strip(), re.IGNORECASE)
    if m:
        return f"https://pixeldrain.com/api/file/{m.group(1)}?download"
    return None


def _expand_raw_urls_to_candidates(raw_urls: list[str]) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []

    def _unwrap(u: str) -> str:
        if "dl.php" in u and "link=" in u:
            inner = parse_qs(urlparse(u).query).get("link", [None])[0]
            if inner and inner.startswith("http"):
                return inner
        return u

    for raw_u in raw_urls:
        clean_raw = _unwrap_dl_url(_unwrap(raw_u))
        if not clean_raw or "filebee" in clean_raw.lower():
            continue
        resolved, hdr = _try_wzml_direct(clean_raw)
        if isinstance(resolved, str) and resolved.startswith("http"):
            pair = (_unwrap_dl_url(resolved), hdr)
            if pair not in out:
                out.append(pair)
        elif isinstance(resolved, dict) and resolved.get("contents"):
            dict_hdr = resolved.get("header") or hdr
            for entry in resolved["contents"]:
                u = entry.get("url")
                if u and u.startswith("http"):
                    pair = (_unwrap_dl_url(u), dict_hdr)
                    if pair not in out:
                        out.append(pair)
        else:
            px_api = _pixeldrain_direct_fallback(clean_raw)
            if px_api:
                pair = (px_api, None)
                if pair not in out:
                    out.append(pair)
            elif clean_raw.startswith("http"):
                pair = (clean_raw, None)
                if pair not in out:
                    out.append(pair)
    return out


def resolve_episode_groups(url: str, _depth: int = 0) -> list[dict]:
    """
    Resolve `url` into episode groups:
    - Single movies return `[ {"label": "Full", "urls": [...], "is_resolved": False} ]`.
    - Multi-episode series (NexDrive/MobileJSR `episodes`) return ONE group per episode
      so ALL episodes in the season are downloaded cleanly instead of stopping at Episode 1.
    """
    target = (url or "").strip()
    if not target or _depth > 2:
        return []
    low = target.lower()

    if any(dom in low for dom in _NEXDRIVE_DOMAINS):
        bypass_res = bypass_nexdrive_url(target)
        episodes = bypass_res.get("episodes") or []
        if len(episodes) >= 2:
            groups: list[dict] = []
            for idx, ep in enumerate(episodes, start=1):
                ep_urls: list[str] = []
                for cand in (
                    ep.get("direct_download_url"),
                    *((ep.get("mirrors") or {}).get(k) for k in ("fsl_r2", "workers", "pixeldrain", "hubcloud", "gofile", "buzz", "filepress", "gdtot", "sharer")),
                ):
                    if isinstance(cand, str) and cand.startswith("http") and cand not in ep_urls:
                        ep_urls.append(cand)
                if ep_urls:
                    ep_label = ep.get("file_title") or ep.get("heading") or f"Episode {idx}"
                    groups.append({"label": ep_label, "raw_urls": ep_urls, "episode_index": idx})
            if groups:
                return groups

    # Single file or non-NexDrive link -> check if WZML resolves a folder of multiple files
    flat = resolve_download_candidates(target, _depth=_depth)
    if not flat:
        return []
    return [{"label": "File", "candidates": flat, "episode_index": 1}]


async def download_candidate_pairs(
    candidates: list[tuple[str, str | None]],
    output_dir: Path,
    downloader_cmd: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
    extract_zips: bool = True,
    progress_cb: Callable[[dict], Any] | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DownloadResult:
    """Download the first succeeding mirror from a single-file/episode candidate list."""
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", error="Cancelled by user.")

    if not candidates:
        return DownloadResult(success=False, backend="resolver", error="No downloadable candidates.")

    free_mb = check_free_disk_mb(output_dir)
    if free_mb < 300:
        logger.warning("Low disk space (%.1f MiB free) before download into %s", free_mb, output_dir)

    last_res = DownloadResult(success=False, error="All candidate mirrors failed.")
    res = last_res
    for cand_url, hdr in candidates:
        if cancel_event is not None and cancel_event.is_set():
            return DownloadResult(success=False, backend="cancelled", error="Cancelled by user.")
        if cand_url.startswith("magnet:"):
            res = await download_from_magnet(
                cand_url,
                output_dir=output_dir,
                downloader_cmd=downloader_cmd,
                max_file_mb=max_file_mb,
                timeout=timeout,
                progress_cb=progress_cb,
                start_stall_timeout=start_stall_timeout,
                cancel_event=cancel_event,
            )
        else:
            res = await download_direct_url(
                cand_url,
                output_dir=output_dir,
                header=hdr,
                max_file_mb=max_file_mb,
                timeout=timeout,
                progress_cb=progress_cb,
                start_stall_timeout=start_stall_timeout,
                cancel_event=cancel_event,
            )
        if res.backend == "cancelled" or (cancel_event is not None and cancel_event.is_set()):
            return res
        if res.success and res.files:
            break
        last_res = res

    if res.success and res.files and extract_zips:
        res.files = await asyncio.to_thread(extract_zip_videos, res.files, output_dir, max_file_mb)
    return res


async def download_any(
    source_url: str,
    output_dir: Path,
    downloader_cmd: str | None = None,
    max_file_mb: int = 2000,
    timeout: int = 3600,
    extract_zips: bool = True,
    progress_cb: Callable[[dict], Any] | None = None,
    start_stall_timeout: int | None = None,
    cancel_event: asyncio.Event | None = None,
) -> DownloadResult:
    """
    Universal WZML-X + NexDrive entrypoint:
    Accepts magnet, .torrent, NexDrive/VCloud/HubCloud/FastDL (single movie OR multi-episode series!),
    WZML-X hosters, direct HTTP/HTTPS, or yt-dlp links.
    """
    if cancel_event is not None and cancel_event.is_set():
        return DownloadResult(success=False, backend="cancelled", error="Cancelled by user.")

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
            progress_cb=progress_cb,
            start_stall_timeout=start_stall_timeout,
            cancel_event=cancel_event,
        )
        if res.success and res.files and extract_zips:
            res.files = await asyncio.to_thread(extract_zip_videos, res.files, output_dir, max_file_mb)
        return res

    groups = await asyncio.to_thread(resolve_episode_groups, target)
    if not groups:
        return DownloadResult(success=False, backend="resolver", error=f"No downloadable links resolved from {target}")

    all_files: list[Path] = []
    last_res = DownloadResult(success=False, error="All candidate mirrors failed.")
    multi_ep = len(groups) > 1

    for idx, grp in enumerate(groups, start=1):
        if cancel_event is not None and cancel_event.is_set():
            last_res = DownloadResult(success=False, backend="cancelled", error="Cancelled by user.")
            break
        ep_dir = (output_dir / f"ep_{idx:02d}") if multi_ep else output_dir
        cands = grp.get("candidates")
        if cands is None:
            cands = await asyncio.to_thread(_expand_raw_urls_to_candidates, grp.get("raw_urls") or [])
        ep_res = await download_candidate_pairs(
            cands,
            output_dir=ep_dir,
            downloader_cmd=downloader_cmd,
            max_file_mb=max_file_mb,
            timeout=timeout,
            extract_zips=extract_zips,
            progress_cb=progress_cb,
            start_stall_timeout=start_stall_timeout,
            cancel_event=cancel_event,
        )
        last_res = ep_res
        if ep_res.backend == "cancelled":
            break
        if ep_res.success and ep_res.files:
            all_files.extend(ep_res.files)
        elif multi_ep:
            logger.warning("Episode %d (%s) failed: %s", idx, grp.get("label"), ep_res.error)

    if all_files:
        return DownloadResult(
            success=True,
            files=all_files,
            backend=last_res.backend,
            resolved_url=last_res.resolved_url,
        )
    return last_res
