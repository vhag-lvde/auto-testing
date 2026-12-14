"""
Media & Thumbnail helper:
Searches BookMyShow, downloads the `xxlarge` poster image (with xlarge fallback),
stores the full image locally, and prepares a Telegram-compliant thumbnail JPEG.
"""

from io import BytesIO
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

import requests as _stdlib_requests
from PIL import Image

logger = logging.getLogger("vegamovies.media")

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as _cffi_requests
except ImportError:
    CurlOpt = None
    _cffi_requests = None

from bms_extractor import DEFAULT_CITY, fetch_bookmyshow


def _safe_slug(text: str, max_len: int = 60) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", (text or "").strip()).strip("_")
    return (slug[:max_len] or "movie").lower()


def _download_bytes(url: str, timeout: int = 20) -> bytes:
    proxy_url = (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None
    proxy_dict = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    # Image CDNs (bmscdn, justwatch, ytimg) usually succeed directly without burning proxy quota.
    proxy_attempts = [None, proxy_dict] if proxy_dict else [None]
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://in.bookmyshow.com/",
    }
    last_exc = None
    for proxies in proxy_attempts:
        try:
            if _cffi_requests is not None:
                session = _cffi_requests.Session(impersonate="chrome")
                try:
                    if CurlOpt is not None:
                        try:
                            session.curl.setopt(CurlOpt.IPRESOLVE, 1)
                            session.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
                        except Exception:
                            pass
                    if proxies:
                        session.proxies = proxies
                    resp = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
                    resp.raise_for_status()
                    return resp.content
                finally:
                    session.close()

            resp = _stdlib_requests.get(url, headers=headers, proxies=proxies, timeout=timeout)
            resp.raise_for_status()
            return resp.content
        except Exception as exc:
            last_exc = exc
            continue

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Failed to download image: {url}")


def _prepare_telegram_thumb(source_path: Path, thumb_path: Path) -> Path:
    """
    Telegram thumbnails must be JPEG <= 320px width/height and < 200 KB.
    Creates a Telegram-safe JPEG alongside the saved full-res xxlarge image.
    """
    with Image.open(source_path) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((320, 320), Image.Resampling.LANCZOS)
        quality = 90
        while quality >= 40:
            rgb.save(thumb_path, format="JPEG", quality=quality, optimize=True)
            if thumb_path.stat().st_size <= 195 * 1024:
                break
            quality -= 10
    return thumb_path


def fetch_bms_and_save_thumbnail(
    query: str,
    thumb_dir: Path,
    city: str = DEFAULT_CITY,
) -> dict:
    """
    Search BookMyShow for `query`, pick `banner_xxlarge` (or fallback poster),
    save full image and Telegram thumbnail to `thumb_dir`.
    """
    thumb_dir.mkdir(parents=True, exist_ok=True)
    bms = fetch_bookmyshow(query=query, city=city, only_movies=True)

    result = {
        "found": False,
        "source": None,
        "platforms": [],
        "bms": bms,
        "ott": None,
        "title": None,
        "image_url": None,
        "image_type": None,
        "is_landscape": False,
        "saved_image_path": None,
        "telegram_thumb_path": None,
    }

    data = bms.get("data") or {} if bms.get("status") == "success" else {}
    bms_title = data.get("title") or query
    bms_candidates = []
    for label, candidate_url in (
        ("banner_xxlarge", data.get("banner_xxlarge")),
        ("poster_xlarge", data.get("poster_xlarge")),
        ("poster_fallback", data.get("poster_fallback")),
    ):
        if candidate_url:
            bms_candidates.append((label, candidate_url))

    from io import BytesIO
    from ott_poster_extractor import fetch_ott_landscape_poster

    def _inspect_image(data_bytes: bytes) -> tuple[bool, int, int]:
        try:
            with Image.open(BytesIO(data_bytes)) as img:
                w, h = img.size
                return (w > h and w >= 320 and (w / float(h)) >= 1.15), w, h
        except Exception:
            return False, 0, 0

    def _save_result(
        raw_bytes: bytes,
        source_label: str,
        chosen_url: str,
        chosen_type: str,
        title: str,
        platforms: list[str],
        is_landscape: bool,
    ) -> dict:
        slug = _safe_slug(title or query)
        raw_path = thumb_dir / f"{slug}_{chosen_type}.jpg"
        tg_thumb_path = thumb_dir / f"{slug}_tg_thumb.jpg"

        # Always normalize to genuine Telegram-safe RGB JPEG <= 1920px so WebP/AVIF/oversized
        # images never raise Telegram [400 IMAGE_PROCESS_FAILED].
        try:
            with Image.open(BytesIO(raw_bytes)) as im:
                rgb = im.convert("RGB")
                rgb.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
                rgb.save(raw_path, format="JPEG", quality=90, optimize=True)
        except Exception:
            raw_path.write_bytes(raw_bytes)

        result["found"] = True
        result["source"] = source_label
        result["platforms"] = platforms
        result["title"] = title
        result["image_url"] = chosen_url
        result["image_type"] = chosen_type
        result["is_landscape"] = is_landscape
        result["saved_image_path"] = raw_path

        try:
            _prepare_telegram_thumb(raw_path, tg_thumb_path)
            result["telegram_thumb_path"] = tg_thumb_path
        except Exception:
            result["telegram_thumb_path"] = raw_path
        return result

    portrait_backup = None

    # Priority #1: BookMyShow landscape image first
    for label, candidate_url in bms_candidates:
        try:
            raw_bytes = _download_bytes(candidate_url)
            if not raw_bytes or len(raw_bytes) < 2048:
                continue
            is_land, _, _ = _inspect_image(raw_bytes)
            if is_land:
                return _save_result(
                    raw_bytes=raw_bytes,
                    source_label="bookmyshow",
                    chosen_url=candidate_url,
                    chosen_type=label,
                    title=bms_title,
                    platforms=["BookMyShow"],
                    is_landscape=True,
                )
            if portrait_backup is None:
                portrait_backup = (raw_bytes, label, candidate_url)
        except Exception:
            continue

    # Priority #2: Multi-platform OTT landscape fallback (Direct OTT pages, JustWatch, Plex; NO trailers)
    ott_res = fetch_ott_landscape_poster(query)
    result["ott"] = ott_res
    ott_candidates = ott_res.get("available_posters") or (
        [ott_res] if ott_res.get("status") == "success" and ott_res.get("image_url") else []
    )
    for cand in ott_candidates:
        cand_url = cand.get("image_url")
        if not cand_url:
            continue
        try:
            raw_bytes = _download_bytes(cand_url)
            is_land, _, _ = _inspect_image(raw_bytes)
            if is_land:
                return _save_result(
                    raw_bytes=raw_bytes,
                    source_label=cand.get("source") or ott_res.get("source") or "ott",
                    chosen_url=cand_url,
                    chosen_type="ott_landscape",
                    title=cand.get("title") or ott_res.get("title") or query,
                    platforms=ott_res.get("platforms") or cand.get("platforms") or [],
                    is_landscape=True,
                )
        except Exception:
            continue

    # Final fallback: BMS portrait poster if no landscape image exists anywhere
    if portrait_backup is not None:
        raw_bytes, label, candidate_url = portrait_backup
        return _save_result(
            raw_bytes=raw_bytes,
            source_label="bookmyshow",
            chosen_url=candidate_url,
            chosen_type=label,
            title=bms_title,
            platforms=["BookMyShow"],
            is_landscape=False,
        )

    return result


def _parse_hhmmss_seconds(raw: str | None) -> int:
    if not raw:
        return 0
    txt = str(raw).strip()
    try:
        val = float(txt)
        return int(round(val)) if val > 0 else 0
    except ValueError:
        pass
    m = re.match(r"^(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)$", txt)
    if m:
        return int(round(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))))
    return 0


def probe_video_metadata(video_path: Path) -> tuple[int, int, int]:
    """
    Return `(duration_seconds, width, height)` for a video file using `ffprobe`
    with `ffmpeg -i` fallback. Ensures Telegram displays real video runtime instead of `00:00`.
    """
    if not video_path.exists():
        return 0, 0, 0

    duration_sec = 0
    width = 0
    height = 0

    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            import json as _json

            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_streams",
                    str(video_path),
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            payload = _json.loads(proc.stdout or "{}") if proc.stdout else {}
            fmt = payload.get("format") or {}
            duration_sec = _parse_hhmmss_seconds(fmt.get("duration"))
            for st in (payload.get("streams") or []):
                if st.get("codec_type") == "video":
                    width = int(st.get("width") or 0)
                    height = int(st.get("height") or 0)
                    if duration_sec <= 0:
                        duration_sec = _parse_hhmmss_seconds(st.get("duration"))
                    if duration_sec <= 0:
                        tags = st.get("tags") or {}
                        duration_sec = _parse_hhmmss_seconds(
                            tags.get("DURATION") or tags.get("DURATION-eng") or tags.get("duration")
                        )
                    break
        except Exception as exc:
            logger.debug("ffprobe json failed for %s: %s", video_path.name, exc)

    if duration_sec <= 0:
        ffmpeg_bin = shutil.which("ffmpeg")
        if ffmpeg_bin:
            try:
                proc2 = subprocess.run(
                    [ffmpeg_bin, "-i", str(video_path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                m = re.search(r"Duration:\s*(\d+:\d{2}:\d{2}(?:\.\d+)?)", proc2.stderr or "")
                if m:
                    duration_sec = _parse_hhmmss_seconds(m.group(1))
            except Exception:
                pass

    return max(0, duration_sec), max(0, width), max(0, height)


def probe_video_duration_seconds(video_path: Path) -> int:
    """Return total duration of a video file in integer seconds (0 if unknown)."""
    dur, _, _ = probe_video_metadata(video_path)
    return dur


def format_duration_hhmmss(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "N/A"
    hrs, rem = divmod(sec, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def extract_video_frame_thumbnail(
    video_path: Path,
    output_thumb_path: Path,
    preferred_seconds: int = 2400,
) -> Path | None:
    """
    Extract a real video frame as a Telegram-compliant JPEG thumbnail using `ffmpeg`.
    - `preferred_seconds=2400` (40 min) for #NoResults / Review fallback when no poster found
    - `preferred_seconds=90` (1m 30s) for `/dl` fallback when no custom thumbnail provided
    Automatically clamps inside shorter videos/episodes so frames are never blank.
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not video_path.exists():
        return None

    dur = probe_video_duration_seconds(video_path)
    seek_sec = max(1, int(preferred_seconds))
    if dur > 0 and seek_sec >= max(5, dur - 5):
        if dur >= 180:
            seek_sec = min(90, max(10, int(dur * 0.25)))
        else:
            seek_sec = max(1, int(dur * 0.25))

    output_thumb_path.parent.mkdir(parents=True, exist_ok=True)
    raw_frame = output_thumb_path.with_name(f"{output_thumb_path.stem}_raw_frame.jpg")
    try:
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-ss",
                str(seek_sec),
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(raw_frame),
            ],
            capture_output=True,
            text=True,
            timeout=45,
        )
        if not raw_frame.exists() or raw_frame.stat().st_size < 1024:
            # Retry at 5s in case exact keyframe seek missed
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-ss",
                    "5",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "2",
                    str(raw_frame),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
        if raw_frame.exists() and raw_frame.stat().st_size >= 1024:
            _prepare_telegram_thumb(raw_frame, output_thumb_path)
            raw_frame.unlink(missing_ok=True)
            return output_thumb_path
    except Exception as exc:
        logger.debug("ffmpeg frame extraction failed for %s: %s", video_path.name, exc)
    finally:
        raw_frame.unlink(missing_ok=True)
    return None
