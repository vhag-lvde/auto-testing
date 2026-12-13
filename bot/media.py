"""
Media & Thumbnail helper:
Searches BookMyShow, downloads the `xxlarge` poster image (with xlarge fallback),
stores the full image locally, and prepares a Telegram-compliant thumbnail JPEG.
"""

import os
import re
from pathlib import Path

import requests as _stdlib_requests
from PIL import Image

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
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": "https://in.bookmyshow.com/",
    }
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
        "found": bms.get("status") == "success",
        "bms": bms,
        "title": None,
        "image_url": None,
        "image_type": None,
        "saved_image_path": None,
        "telegram_thumb_path": None,
    }

    if not result["found"]:
        return result

    data = bms.get("data") or {}
    result["title"] = data.get("title") or query

    candidates = [
        ("banner_xxlarge", data.get("banner_xxlarge")),
        ("poster_xlarge", data.get("poster_xlarge")),
        ("poster_fallback", data.get("poster_fallback")),
    ]
    chosen_type, chosen_url = next(((k, v) for k, v in candidates if v), (None, None))
    if not chosen_url:
        return result

    result["image_url"] = chosen_url
    result["image_type"] = chosen_type

    slug = _safe_slug(result["title"] or query)
    raw_path = thumb_dir / f"{slug}_{chosen_type}.jpg"
    tg_thumb_path = thumb_dir / f"{slug}_tg_thumb.jpg"

    raw_bytes = _download_bytes(chosen_url)
    raw_path.write_bytes(raw_bytes)
    result["saved_image_path"] = raw_path

    try:
        _prepare_telegram_thumb(raw_path, tg_thumb_path)
        result["telegram_thumb_path"] = tg_thumb_path
    except Exception:
        # If Pillow cannot convert (e.g., corrupted image), still keep raw path
        result["telegram_thumb_path"] = raw_path

    return result
