"""
Seedr.cc Cloud Torrent Leecher (`seedrcc`)
==========================================
Designed for free 2GB–4.5GB Seedr.cc accounts:
- Serializes access via an asyncio lock so 2GB cloud space isn't exceeded by parallel jobs
- Clears stale leftovers if space is tight, adds magnet, polls until complete
- Fetches direct HTTP download URL(s), downloads via fast HTTP/aria2c callback
- Automatically deletes the Seedr folder/files afterwards to free up space for the next movie
"""

import asyncio
import logging
import os
from pathlib import Path
import time

try:
    from seedrcc import Seedr
except ImportError:
    Seedr = None  # type: ignore[assignment]

logger = logging.getLogger("vegamovies.seedr")

_SEEDR_LOCK = asyncio.Lock()
_VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts"}
_ALLOWED_EXTS = _VIDEO_EXTS | {".zip", ".rar", ".7z"}


def is_seedr_configured() -> bool:
    if Seedr is None:
        return False
    has_creds = bool((os.getenv("SEEDR_USER") or "").strip() and (os.getenv("SEEDR_PASS") or "").strip())
    has_tok = bool((os.getenv("SEEDR_REFRESH_TOKEN") or "").strip())
    return has_creds or has_tok


def _open_seedr_client():
    if Seedr is None:
        raise RuntimeError("seedrcc package is not installed.")
    refresh_tok = (os.getenv("SEEDR_REFRESH_TOKEN") or "").strip()
    user = (os.getenv("SEEDR_USER") or "").strip()
    password = (os.getenv("SEEDR_PASS") or "").strip()
    proxy_url = (os.getenv("PROXY_URL") or "").strip() or None

    def _connect(px: str | None):
        if user and password:
            return Seedr.from_password(user, password, timeout=30.0, proxy=px)
        if refresh_tok:
            return Seedr.from_refresh_token(refresh_tok, timeout=30.0, proxy=px)
        raise RuntimeError("SEEDR_USER/SEEDR_PASS or SEEDR_REFRESH_TOKEN not configured.")

    if proxy_url:
        try:
            return _connect(proxy_url)
        except Exception as exc:
            logger.debug("Seedr proxy connect failed (%s); falling back to direct connection.", exc)
    return _connect(None)


def _cleanup_all_cloud_items(client) -> None:
    """Clear existing Seedr torrents, folders, and root files to reclaim full 2GB free quota."""
    try:
        root = client.list_contents("0")
        for tor in getattr(root, "torrents", None) or []:
            try:
                client.delete_torrent(str(tor.id))
            except Exception:
                pass
        for fld in getattr(root, "folders", None) or []:
            try:
                client.delete_folder(str(fld.id))
            except Exception:
                pass
        for f in getattr(root, "files", None) or []:
            try:
                client.delete_file(str(f.folder_file_id))
            except Exception:
                pass
    except Exception as exc:
        logger.debug("Seedr pre-cleanup skipped: %s", exc)


def _collect_seedr_files_recursive(client, folder_id: str = "0", _depth: int = 0) -> list[dict]:
    if _depth > 3:
        return []
    out: list[dict] = []
    contents = client.list_contents(str(folder_id))
    for f in getattr(contents, "files", None) or []:
        ext = Path(str(getattr(f, "name", "") or "")).suffix.lower()
        if ext in _ALLOWED_EXTS:
            out.append(
                {
                    "folder_file_id": str(f.folder_file_id),
                    "name": str(f.name),
                    "size": int(getattr(f, "size", 0) or 0),
                    "is_video": ext in _VIDEO_EXTS,
                }
            )
    for sub in getattr(contents, "folders", None) or []:
        out.extend(_collect_seedr_files_recursive(client, str(sub.id), _depth + 1))
    out.sort(key=lambda x: (x["is_video"], x["size"]), reverse=True)
    return out


def _seedr_stage_magnet_sync(
    magnet_uri: str,
    max_file_mb: int = 2000,
    cancel_event=None,
) -> tuple[list[tuple[str, str, int]], str | None]:
    """
    Add `magnet_uri` to Seedr.cc, wait up to `SEEDR_WAIT_SECONDS` for cloud download completion,
    and return `(download_items, error_msg)` where `download_items` is `[(direct_url, filename, size_bytes)]`.
    Call `cleanup_seedr_cloud()` after HTTP downloading finishes!
    """
    wait_limit = int(os.getenv("SEEDR_WAIT_SECONDS", "90") or "90")
    client = _open_seedr_client()
    try:
        _cleanup_all_cloud_items(client)

        root_before = client.list_contents("0")
        space_max = int(getattr(root_before, "space_max", 0) or 0)
        existing_fids = {str(fld.id) for fld in (getattr(root_before, "folders", None) or [])}
        existing_file_ids = {str(f.folder_file_id) for f in (getattr(root_before, "files", None) or [])}

        res = client.add_torrent(magnet_link=magnet_uri)
        if not getattr(res, "result", False):
            code = getattr(res, "code", None)
            _cleanup_all_cloud_items(client)
            return [], f"Seedr rejected torrent (code={code}; likely > {max_file_mb} MB or > Seedr free space)."

        tor_id = getattr(res, "user_torrent_id", None)
        elapsed = 0.0
        ready_files: list[dict] = []

        while elapsed <= wait_limit:
            if cancel_event is not None and cancel_event.is_set():
                _cleanup_all_cloud_items(client)
                return [], "Cancelled by user."
            root = client.list_contents("0")
            torrents = getattr(root, "torrents", None) or []
            active_match = None
            for tor in torrents:
                if tor_id and str(tor.id) == str(tor_id):
                    active_match = tor
                    break
            if active_match is not None:
                tor_size = int(getattr(active_match, "size", 0) or 0)
                if space_max > 0 and tor_size > space_max:
                    _cleanup_all_cloud_items(client)
                    return [], f"Torrent ({tor_size / (1024 * 1024):.0f} MB) exceeds Seedr space ({space_max / (1024 * 1024):.0f} MB)."
                if max_file_mb > 0 and tor_size > max_file_mb * 1024 * 1024:
                    _cleanup_all_cloud_items(client)
                    return [], f"Torrent ({tor_size / (1024 * 1024):.0f} MB) exceeds limit ({max_file_mb} MB)."

            # Check if new folder/files appeared (Seedr moves finished torrent into a folder)
            new_folders = [fld for fld in (getattr(root, "folders", None) or []) if str(fld.id) not in existing_fids]
            new_root_files = [f for f in (getattr(root, "files", None) or []) if str(f.folder_file_id) not in existing_file_ids]

            if new_folders or new_root_files:
                cand_files: list[dict] = []
                for fld in new_folders:
                    cand_files.extend(_collect_seedr_files_recursive(client, str(fld.id)))
                for f in new_root_files:
                    ext = Path(str(getattr(f, "name", "") or "")).suffix.lower()
                    if ext in _ALLOWED_EXTS:
                        cand_files.append(
                            {
                                "folder_file_id": str(f.folder_file_id),
                                "name": str(f.name),
                                "size": int(getattr(f, "size", 0) or 0),
                                "is_video": ext in _VIDEO_EXTS,
                            }
                        )
                if cand_files and active_match is None:
                    ready_files = sorted(cand_files, key=lambda x: (x["is_video"], x["size"]), reverse=True)
                    break

            time.sleep(2.5)
            elapsed += 2.5

        if not ready_files:
            _cleanup_all_cloud_items(client)
            return [], f"Seedr cloud torrent timed out after {wait_limit}s."

        direct_items: list[tuple[str, str, int]] = []
        max_bytes = max_file_mb * 1024 * 1024 if max_file_mb > 0 else None
        for fmeta in ready_files:
            if max_bytes and fmeta["size"] > max_bytes:
                continue
            fetched = client.fetch_file(fmeta["folder_file_id"])
            if getattr(fetched, "result", False) and getattr(fetched, "url", None):
                direct_items.append((str(fetched.url), str(fetched.name or fmeta["name"]), fmeta["size"]))

        if not direct_items:
            _cleanup_all_cloud_items(client)
            return [], "No downloadable media files within size limit in Seedr folder."

        return direct_items, None
    except Exception as exc:
        _cleanup_all_cloud_items(client)
        return [], f"Seedr error: {exc}"
    finally:
        try:
            client.close()
        except Exception:
            pass


def cleanup_seedr_cloud_sync() -> None:
    if not is_seedr_configured():
        return
    try:
        client = _open_seedr_client()
        try:
            _cleanup_all_cloud_items(client)
        finally:
            client.close()
    except Exception:
        pass


async def seedr_fetch_direct_urls(magnet_uri: str, max_file_mb: int = 2000, cancel_event=None):
    """
    Async context helper / runner that acquires `_SEEDR_LOCK` so only one torrent uses
    the 2GB Seedr cloud account at a time. Returns `(lock, direct_items, err_msg)`.
    """
    await _SEEDR_LOCK.acquire()
    try:
        items, err = await asyncio.to_thread(_seedr_stage_magnet_sync, magnet_uri, max_file_mb, cancel_event)
        if not items:
            _SEEDR_LOCK.release()
            return None, [], err
        return _SEEDR_LOCK, items, None
    except Exception as exc:
        _SEEDR_LOCK.release()
        return None, [], str(exc)
