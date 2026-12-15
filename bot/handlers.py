"""
cbgram (Pyrogram-compatible) message handlers for:
- #NoResults channel automation (BMS xxlarge thumb + 1TamilMV + VegaMovies + File Channel upload)
- Admin/user test & status commands (/start, /status, /bms, /1tamilmv, /vega)
"""

import asyncio
import html
import logging
import os
import shutil
import time
import base64
from pathlib import Path

from cbgram import Client, filters
from cbgram.enums import ParseMode
from cbgram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from bot.config import BotConfig
from bot.db import BotMongoStore
from bot.downloader import (
    VIDEO_EXTENSIONS,
    check_free_disk_mb,
    download_any,
    download_candidate_pairs,
    get_active_downloader_backend,
    pick_best_magnet,
    pick_best_vegamovies_link,
    pick_ordered_vegamovies_links,
    resolve_episode_groups,
    _expand_raw_urls_to_candidates,
)
from bot.media import (
    extract_video_frame_thumbnail,
    fetch_bms_and_save_thumbnail,
    format_duration_hhmmss,
    probe_video_duration_seconds,
    probe_video_metadata,
)
from bot.parser import NoResultRequest, is_no_result_message, parse_no_result_message
from bot.review_manager import (
    PendingReviewJob,
    ReviewRequestManager,
    prepare_custom_thumbnail,
)
from bot.site_feed import (
    SeenFeedStore,
    _normalize_post_key,
    build_post_link_button_url,
    extract_post_slots_from_url,
    fetch_latest_site_posts,
    identify_site_from_url,
)
from bot.status_board import GlobalStatusManager
from cinevood_extractor import fetch_cinevood, search_cinevood
from hdhub4u_extractor import fetch_hdhub4u, search_hdhub4u
from search_utils import (
    build_release_queue,
    clean_movie_title,
    detect_resolution_info,
    detect_source_quality,
    extract_languages_from_text,
    extract_query_languages,
    format_af_release_name,
    format_clean_release_name,
    normalize_text,
    score_title_match,
)
from tamilmv_extractor import fetch_1tamilmv
from vegamovie import fetch_vegamovies, search_vegamovies

logger = logging.getLogger("vegamovies.bot")

_INFLIGHT_KEYS: set[str] = set()
_INFLIGHT_LOCK = asyncio.Lock()


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num_bytes} B"


def _build_upload_naming_and_caption(
    req: NoResultRequest,
    bms_info: dict,
    tmv_data: dict,
    chosen_quality: dict | None,
    file_path: Path | None = None,
    duration_sec: int = 0,
) -> tuple[str, str]:
    bms_data = (bms_info.get("bms") or {}).get("data") or {}
    meta_blob = " ".join(
        str(x)
        for x in (
            file_path.name if file_path else "",
            (chosen_quality or {}).get("quality") or "",
            (chosen_quality or {}).get("heading") or "",
            (chosen_quality or {}).get("post_title") or "",
            tmv_data.get("title") or "",
        )
        if x
    )

    file_res_rank, file_res_label = detect_resolution_info(file_path.name if file_path else "")
    _, res_label = detect_resolution_info(meta_blob)
    if file_res_rank > 0:
        res_label = file_res_label
    elif chosen_quality and chosen_quality.get("quality") in {"360p", "480p", "720p", "1080p", "2K", "4K"}:
        res_label = str(chosen_quality["quality"])
    _, src_label = detect_source_quality(meta_blob)
    if not src_label and chosen_quality and chosen_quality.get("source_label"):
        src_label = str(chosen_quality["source_label"])
    quality_line = f"{res_label} · {src_label}" if src_label else res_label

    langs = extract_languages_from_text(
        f"{file_path.name if file_path else ''} {(chosen_quality or {}).get('heading') or ''} {(chosen_quality or {}).get('post_title') or ''}"
    )
    if not langs and chosen_quality and chosen_quality.get("lang_bucket") and chosen_quality.get("lang_bucket") != "Default":
        langs = extract_languages_from_text(str(chosen_quality["lang_bucket"]))
    if not langs and bms_data.get("languages"):
        langs = [str(x).strip() for x in bms_data["languages"] if str(x).strip()]

    lang_line = " + ".join(langs) if langs else "Multi / Original"

    raw_name = (
        file_path.name
        if file_path
        else (chosen_quality or {}).get("heading")
        or tmv_data.get("title")
        or bms_data.get("title")
        or req.query
    )
    clean_file_name = format_af_release_name(str(raw_name), fallback_langs=langs)
    size_line = _format_size(file_path.stat().st_size) if (file_path and file_path.exists()) else "N/A"
    dur_line = format_duration_hhmmss(duration_sec) if duration_sec > 0 else None

    lines = [
        f"<b>🎬 {html.escape(clean_file_name)}</b>",
        "",
        f"<blockquote><b>⚙️ Quality  :</b> <code>{html.escape(quality_line)}</code>",
        f"<b>🔊 Lang     :</b> <code>{html.escape(lang_line)}</code>",
        f"<b>📦 Size     :</b> <code>{html.escape(size_line)}</code>" + (f"\n<b>⏱ Duration :</b> <code>{dur_line}</code></blockquote>" if dur_line else "</blockquote>"),
    ]
    return clean_file_name, "\n".join(lines)[:1024]


def _build_upload_caption(
    req: NoResultRequest,
    bms_info: dict,
    tmv_data: dict,
    chosen_quality: dict | None,
    file_path: Path | None = None,
) -> str:
    _, caption = _build_upload_naming_and_caption(
        req=req,
        bms_info=bms_info,
        tmv_data=tmv_data,
        chosen_quality=chosen_quality,
        file_path=file_path,
    )
    return caption


def _matches_channel(chat, allowed_ids: list[int | str]) -> bool:
    if not allowed_ids:
        return True
    chat_id = getattr(chat, "id", None)
    username = getattr(chat, "username", None)
    for target in allowed_ids:
        if isinstance(target, int) and chat_id == target:
            return True
        if isinstance(target, str):
            clean = target.lstrip("@").lower()
            if username and username.lower() == clean:
                return True
            if str(chat_id) == target:
                return True
    return False


def _is_admin_user(user, config: BotConfig) -> bool:
    if not config.admin_ids:
        return True
    if not user:
        return False
    uid = user.id
    uname = (user.username or "").lower()
    for admin in config.admin_ids:
        if isinstance(admin, int) and uid == admin:
            return True
        if isinstance(admin, str) and uname and uname == admin.lstrip("@").lower():
            return True
    return False


def _is_admin(message: Message, config: BotConfig) -> bool:
    return _is_admin_user(getattr(message, "from_user", None), config)


def _is_image_document(doc) -> bool:
    if not doc:
        return False
    mime = (getattr(doc, "mime_type", None) or "").lower()
    fname = (getattr(doc, "file_name", None) or "").lower()
    return mime.startswith("image/") or fname.endswith((".jpg", ".jpeg", ".png", ".webp"))


async def _await_with_cancel(coro, cancel_event: asyncio.Event | None):
    if cancel_event is None:
        return await coro
    if cancel_event.is_set():
        if asyncio.iscoroutine(coro):
            coro.close()
        raise asyncio.CancelledError("Cancelled by user.")
    task = asyncio.create_task(coro)
    waiter = asyncio.create_task(cancel_event.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if waiter in done and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            raise asyncio.CancelledError("Cancelled by user.")
        return await task
    finally:
        if not waiter.done():
            waiter.cancel()
            try:
                await waiter
            except asyncio.CancelledError:
                pass


async def _upload_file_to_channel(
    client: Client,
    chat_id: int | str,
    file_path: Path,
    thumb_path: Path | None,
    caption: str,
    progress_cb=None,
    upload_file_name: str | None = None,
    duration_sec: int = 0,
    width: int = 0,
    height: int = 0,
) -> Message | None:
    thumb_arg = str(thumb_path) if (thumb_path and thumb_path.exists()) else None
    is_video = file_path.suffix.lower() in VIDEO_EXTENSIONS
    total_size = file_path.stat().st_size if file_path.exists() else 0
    display_name = upload_file_name or format_af_release_name(file_path.name)

    async def _progress(current: int, total: int):
        if progress_cb:
            res = progress_cb(current, total or total_size)
            if asyncio.iscoroutine(res):
                await res

    if is_video:
        if duration_sec <= 0 or width <= 0 or height <= 0:
            p_dur, p_w, p_h = await asyncio.to_thread(probe_video_metadata, file_path)
            if duration_sec <= 0:
                duration_sec = p_dur
            if width <= 0:
                width = p_w
            if height <= 0:
                height = p_h

        video_kwargs: dict = {
            "chat_id": chat_id,
            "video": str(file_path),
            "caption": caption,
            "parse_mode": ParseMode.HTML,
            "thumb": thumb_arg,
            "file_name": display_name,
            "supports_streaming": True,
            "progress": _progress if progress_cb else None,
        }
        if duration_sec > 0:
            video_kwargs["duration"] = int(duration_sec)
        if width > 0 and height > 0:
            video_kwargs["width"] = int(width)
            video_kwargs["height"] = int(height)
        return await client.send_video(**video_kwargs)

    return await client.send_document(
        chat_id=chat_id,
        document=str(file_path),
        caption=caption,
        parse_mode=ParseMode.HTML,
        thumb=thumb_arg,
        file_name=display_name,
        progress=_progress if progress_cb else None,
    )


async def search_and_plan_request(
    req: NoResultRequest,
    config: BotConfig,
    status_mgr: GlobalStatusManager,
    req_id: str,
) -> dict:
    """Concurrently search BMS/OTT poster + 1TamilMV, VegaMovies, CineVood, HDHub4u and plan slots."""
    search_task_id = f"{req_id}_search"
    status_mgr.register_task(
        search_task_id,
        title=f"Searching: {req.query}",
        stage="Searching...",
        source="Multi-Site",
        mode_tag="#Search » #Extract",
    )

    try:
        bms_task = asyncio.to_thread(
            fetch_bms_and_save_thumbnail,
            req.query,
            config.thumb_dir,
            config.default_city,
        )
        tmv_task = asyncio.to_thread(fetch_1tamilmv, req.query, None, 4)
        vega_task = asyncio.to_thread(fetch_vegamovies, req.query, None, 1, True, 4)
        cine_task = asyncio.to_thread(fetch_cinevood, req.query, None, 1, True, 4)
        hdhub_task = asyncio.to_thread(fetch_hdhub4u, req.query, None, 1, True, 4)

        bms_info, tmv_res, vega_res, cine_res, hdhub_res = await asyncio.gather(
            bms_task,
            tmv_task,
            vega_task,
            cine_task,
            hdhub_task,
            return_exceptions=True,
        )
    finally:
        status_mgr.active_tasks.pop(search_task_id, None)
        status_mgr._wake()

    if isinstance(bms_info, Exception):
        logger.warning("BMS search error for %r: %s", req.query, bms_info)
        bms_info = {"found": False, "bms": {}, "telegram_thumb_path": None, "saved_image_path": None}
    if isinstance(tmv_res, Exception):
        logger.warning("1TamilMV search error for %r: %s", req.query, tmv_res)
        tmv_res = {"found": False, "qualities": []}
    if isinstance(vega_res, Exception):
        logger.warning("VegaMovies search error for %r: %s", req.query, vega_res)
        vega_res = {"found": False, "links": [], "matches": []}
    if isinstance(cine_res, Exception):
        logger.warning("CineVood search error for %r: %s", req.query, cine_res)
        cine_res = {"found": False, "links": [], "matches": []}
    if isinstance(hdhub_res, Exception):
        logger.warning("HDHub4u search error for %r: %s", req.query, hdhub_res)
        hdhub_res = {"found": False, "links": [], "matches": []}

    effective_max_mb = config.effective_max_file_mb

    tmv_items = [
        q_item for q_item in (tmv_res.get("qualities") or [])
        if score_title_match(req.query, str(q_item.get("post_title") or tmv_res.get("title") or "")) >= 50.0
    ]
    http_site_sources: list[tuple[str, str, list[dict]]] = []
    for label, src_key, res_obj in (
        ("VegaMovies", "vegamovies_nexdrive", vega_res),
        ("CineVood", "cinevood", cine_res),
        ("HDHub4u", "hdhub4u", hdhub_res),
    ):
        valid_links = [
            lk for lk in (res_obj.get("links") or [])
            if score_title_match(req.query, str(lk.get("post_title") or res_obj.get("title") or "")) >= 50.0
        ]
        if valid_links:
            http_site_sources.append((label, src_key, valid_links))

    release_slots = build_release_queue(
        query=req.query,
        tmv_topics=tmv_items,
        site_sources=http_site_sources,
        max_file_mb=effective_max_mb,
        max_quality=config.max_quality,
        real_debrid_enabled=bool(os.getenv("REAL_DEBRID_API")),
    )

    languages: list[str] = []
    qualities: list[str] = []
    sites: list[str] = []
    source_titles: dict[str, str] = {}
    for slot in release_slots:
        lb = slot.get("lang_bucket")
        if lb and lb not in languages:
            languages.append(lb)
        rs = slot.get("resolution")
        if rs and rs not in qualities:
            qualities.append(rs)
        for cand in (slot.get("candidates") or []):
            lbl = cand.get("label")
            if lbl and lbl not in sites:
                sites.append(lbl)
            if lbl and lbl not in source_titles:
                ptitle = str(cand.get("post_title") or "").strip()
                if ptitle:
                    source_titles[lbl] = ptitle

    fallback_site_titles = {
        "1TamilMV": str(tmv_res.get("title") or "").strip(),
        "VegaMovies": str(vega_res.get("title") or "").strip(),
        "CineVood": str(cine_res.get("title") or "").strip(),
        "HDHub4u": str(hdhub_res.get("title") or "").strip(),
    }
    for lbl in sites:
        if lbl not in source_titles and fallback_site_titles.get(lbl):
            source_titles[lbl] = fallback_site_titles[lbl]

    meta_map = {
        "1tamilmv": tmv_res,
        "cinevood": cine_res,
        "hdhub4u": hdhub_res,
        "vegamovies_nexdrive": vega_res,
    }
    return {
        "bms_info": bms_info,
        "meta_map": meta_map,
        "release_slots": release_slots,
        "languages": languages,
        "qualities": qualities,
        "sites": sites,
        "source_titles": source_titles,
    }


async def execute_release_slots(
    client: Client,
    req: NoResultRequest,
    config: BotConfig,
    status_mgr: GlobalStatusManager,
    req_id: str,
    bms_info: dict,
    release_slots: list[dict],
    meta_map: dict,
    target_chat: int | str,
    thumb_path: Path | None = None,
    thumb_getter=None,
    fallback_frame_seconds: int = 2400,
) -> dict:
    """
    Download and upload all planned release slots via multi-worker GlobalStatusManager.
    - Handles multi-episode NexDrive/MobileJSR series pages (uploads & deletes episode-by-episode).
    - Probes video duration (`ffprobe`) and passes `duration` + `Duration` caption field.
    - Extracts a real video frame via `ffmpeg` (`40 min` for NoResults / `90s` for `/dl`)
      whenever neither custom thumbnail nor BMS/OTT poster exists.
    """
    job_dir = config.download_dir / f"job_{int(time.time() * 1000)}_{req_id}"
    uploaded_ids: list[int] = []
    uploaded_qualities: list[str] = []
    used_sources: list[str] = []
    last_error: str | None = None
    last_backend: str = "none"
    default_thumb: Path | None = thumb_path or bms_info.get("telegram_thumb_path") or bms_info.get("saved_image_path")

    try:
        if status_mgr.is_request_cancelled(req_id):
            return {"status": "cancelled", "query": req.query}

        # Pre-register all slots so pending slots appear cleanly across paginated status pages
        slot_entries: dict[int, object] = {}
        for idx, slot in enumerate(release_slots, start=1):
            t_id = f"{req_id}_slot_{idx}"
            first_c = slot["candidates"][0]
            init_t = format_af_release_name(
                first_c.get("post_title") or req.query,
                fallback_langs=extract_languages_from_text(slot["lang_bucket"]),
            )
            slot_entries[idx] = status_mgr.register_task(
                t_id,
                title=init_t,
                stage="Queued (Waiting Slot)",
                source=f"{first_c['label']} · {slot['lang_bucket']} · {slot['resolution']}",
                mode_tag="#Torrent » #Upload" if first_c.get("is_torrent") else "#Direct » #Upload",
                req_id=req_id,
            )

        async def _upload_files_batch(
            files: list[Path],
            cand: dict,
            work_dir: Path,
            task_id: str,
            slot_lang: str,
            slot_res: str,
            cancel_event: asyncio.Event | None = None,
        ) -> bool:
            nonlocal last_error
            meta_title = meta_map.get(cand["source_key"], {})
            chosen_info = {
                "quality": slot_res,
                "source_label": cand["source_label"],
                "lang_bucket": slot_lang,
                "heading": cand["heading"],
                "post_title": cand["post_title"],
            }
            batch_ok = False
            async with status_mgr.upload_sem:
                for file_path in files:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    try:
                        file_size = file_path.stat().st_size if file_path.exists() else 0
                        needs_premium = file_size > 2000 * 1024 * 1024
                        if needs_premium and (not config.allow_2gb_plus_upload or not config.has_live_premium_client):
                            logger.warning(
                                "Skipping %s (%s): >2000 MiB and no live Telegram Premium uploader is connected.",
                                file_path.name,
                                _format_size(file_size),
                            )
                            continue

                        duration_sec = 0
                        if file_path.suffix.lower() in VIDEO_EXTENSIONS:
                            duration_sec = await asyncio.to_thread(probe_video_duration_seconds, file_path)

                        active_thumb = thumb_getter() if thumb_getter else None
                        if not (active_thumb and Path(active_thumb).exists()):
                            active_thumb = default_thumb if (default_thumb and Path(default_thumb).exists()) else None
                        temp_frame_thumb = None
                        if active_thumb is None and file_path.suffix.lower() in VIDEO_EXTENSIONS:
                            temp_frame_thumb = await asyncio.to_thread(
                                extract_video_frame_thumbnail,
                                file_path,
                                work_dir / f"frame_{file_path.stem[:30]}.jpg",
                                fallback_frame_seconds,
                            )
                            if temp_frame_thumb and temp_frame_thumb.exists():
                                active_thumb = temp_frame_thumb

                        upload_client = status_mgr.pick_upload_client(needs_premium=needs_premium)
                        clean_file_name, caption = _build_upload_naming_and_caption(
                            req=req,
                            bms_info=bms_info,
                            tmv_data=meta_title,
                            chosen_quality=chosen_info,
                            file_path=file_path,
                            duration_sec=duration_sec,
                        )
                        ul_start_ts = time.monotonic()
                        status_mgr.update_task(
                            task_id,
                            title=clean_file_name,
                            stage="Uploading...",
                            source="Telegram Premium" if needs_premium else "Telegram Bot",
                            mode_tag="#Telegram » #Channel",
                            current=0,
                            total=file_size,
                            percent=0.0,
                            speed_bps=0.0,
                            eta="",
                        )

                        async def _ul_prog(cur: int, tot: int) -> None:
                            elapsed = max(0.1, time.monotonic() - ul_start_ts)
                            status_mgr.update_task(
                                task_id,
                                stage="Uploading...",
                                current=cur,
                                total=tot or file_size,
                                speed_bps=cur / elapsed,
                            )

                        logger.info(
                            "Uploading %s (%s, dur=%ds, premium=%s) to chat_id=%s for %r",
                            clean_file_name,
                            _format_size(file_size),
                            duration_sec,
                            needs_premium,
                            target_chat,
                            req.query,
                        )
                        try:
                            sent = await _await_with_cancel(
                                _upload_file_to_channel(
                                    client=upload_client,
                                    chat_id=target_chat,
                                    file_path=file_path,
                                    thumb_path=Path(active_thumb) if active_thumb else None,
                                    caption=caption,
                                    progress_cb=_ul_prog,
                                    upload_file_name=clean_file_name,
                                    duration_sec=duration_sec,
                                ),
                                cancel_event,
                            )
                        except asyncio.CancelledError:
                            logger.info("Upload cancelled for %s (%r)", clean_file_name, req.query)
                            last_error = "Cancelled by user."
                            break
                        except Exception as exc:
                            logger.exception(
                                "Telegram upload failed for %s (chat_id=%s, size=%s): %s",
                                clean_file_name,
                                target_chat,
                                _format_size(file_size),
                                exc,
                            )
                            last_error = str(exc)
                            continue
                        finally:
                            if temp_frame_thumb and temp_frame_thumb.exists():
                                temp_frame_thumb.unlink(missing_ok=True)

                        if sent:
                            uploaded_ids.append(sent.id)
                            uploaded_qualities.append(f"{slot_lang}:{slot_res}")
                            if cand["source_key"] not in used_sources:
                                used_sources.append(cand["source_key"])
                            batch_ok = True
                            logger.info(
                                "Uploaded %s to chat_id=%s (msg_id=%s) for %r",
                                clean_file_name,
                                target_chat,
                                sent.id,
                                req.query,
                            )
                    finally:
                        if config.delete_after_upload and file_path.exists():
                            file_path.unlink(missing_ok=True)
            return batch_ok

        async def _run_slot(slot_idx: int, slot: dict) -> None:
            nonlocal last_error, last_backend
            slot_dir = job_dir / f"slot_{slot_idx}"
            slot_lang = slot["lang_bucket"]
            slot_res = slot["resolution"]
            task_id = f"{req_id}_slot_{slot_idx}"
            slot_entry = slot_entries.get(slot_idx)
            slot_cancel = slot_entry.cancel_event if slot_entry is not None else asyncio.Event()
            slot_ok = False
            ep_queued_ids: list[str] = []

            try:
                if slot_cancel.is_set() or status_mgr.is_request_cancelled(req_id):
                    slot_cancel.set()
                    return

                first_cand = slot["candidates"][0]
                init_title = format_af_release_name(
                    first_cand.get("post_title") or req.query,
                    fallback_langs=extract_languages_from_text(slot_lang),
                )
                status_mgr.update_task(
                    task_id,
                    title=init_title,
                    stage="Resolving...",
                    source=f"{first_cand['label']} · {slot_lang} · {slot_res}",
                    mode_tag="#Torrent » #Upload" if first_cand.get("is_torrent") else "#Direct » #Upload",
                )

                for cand in slot["candidates"]:
                    if slot_cancel.is_set() or status_mgr.is_request_cancelled(req_id):
                        slot_cancel.set()
                        last_error = "Cancelled by user."
                        break

                    logger.info(
                        "Slot %d/%d [%s | %s | tier=%d] trying %s: %s",
                        slot_idx,
                        len(release_slots),
                        slot_lang,
                        slot_res,
                        cand["source_tier"],
                        cand["label"],
                        cand["url"][:90],
                    )

                    async def _dl_prog(payload: dict) -> None:
                        status_mgr.update_task(
                            task_id,
                            stage="Downloading...",
                            current=payload.get("current"),
                            total=payload.get("total"),
                            percent=payload.get("percent"),
                            speed_bps=payload.get("speed_bps"),
                            eta=payload.get("eta"),
                        )

                    # Detect multi-episode series vs single file
                    is_magnet_url = cand["url"].startswith("magnet:") or cand["url"].lower().endswith(".torrent")
                    ep_groups = [] if is_magnet_url else await asyncio.to_thread(resolve_episode_groups, cand["url"])

                    if len(ep_groups) > 1:
                        ep_any_ok = False
                        ep_entries: dict[int, object] = {}
                        for e_idx in range(2, len(ep_groups) + 1):
                            ep_tid = f"{task_id}_ep_{e_idx}"
                            ep_queued_ids.append(ep_tid)
                            ep_entries[e_idx] = status_mgr.register_task(
                                ep_tid,
                                title=f"{init_title} [Ep {e_idx}/{len(ep_groups)}]",
                                stage="Queued (Episode)",
                                source=f"{cand['label']} · {slot_res}",
                                mode_tag="#Series » #Queue",
                                req_id=req_id,
                            )

                        for ep_idx, ep_grp in enumerate(ep_groups, start=1):
                            ep_tid = f"{task_id}_ep_{ep_idx}"
                            ep_entry = ep_entries.pop(ep_idx, None)
                            if ep_tid in ep_queued_ids:
                                status_mgr.active_tasks.pop(ep_tid, None)
                            if slot_cancel.is_set() or status_mgr.is_request_cancelled(req_id):
                                slot_cancel.set()
                                last_error = "Cancelled by user."
                                break
                            if ep_entry is not None and ep_entry.cancel_event.is_set():
                                logger.info("Skipping cancelled Episode %d/%d for %r", ep_idx, len(ep_groups), req.query)
                                continue

                            ep_label = str(ep_grp.get("label") or f"EP{ep_idx:02d}")
                            ep_dir = slot_dir / f"ep_{ep_idx:02d}"
                            free_mb = check_free_disk_mb(ep_dir)
                            if free_mb < 350:
                                logger.warning("Low disk (%.1f MiB free) before Ep %d; waiting 5s...", free_mb, ep_idx)
                                await asyncio.sleep(5)

                            async with status_mgr.download_sem:
                                if slot_cancel.is_set() or status_mgr.is_request_cancelled(req_id):
                                    slot_cancel.set()
                                    break
                                status_mgr.update_task(
                                    task_id,
                                    title=f"{init_title} [Ep {ep_idx}/{len(ep_groups)}]",
                                    stage="Downloading...",
                                    source=f"{cand['label']} · Ep {ep_idx}/{len(ep_groups)} · {slot_res}",
                                    mode_tag="#Series » #Upload",
                                    current=0,
                                    total=0,
                                    percent=0.0,
                                    speed_bps=0.0,
                                    eta="",
                                    reset_timer=True,
                                )
                                cands_list = ep_grp.get("candidates")
                                if cands_list is None:
                                    cands_list = await asyncio.to_thread(_expand_raw_urls_to_candidates, ep_grp.get("raw_urls") or [])
                                ep_res = await download_candidate_pairs(
                                    cands_list,
                                    output_dir=ep_dir,
                                    downloader_cmd=config.magnet_downloader_cmd,
                                    max_file_mb=config.effective_max_file_mb,
                                    progress_cb=_dl_prog,
                                    cancel_event=slot_cancel,
                                )
                                last_backend = ep_res.backend
                                if ep_res.backend == "cancelled" or slot_cancel.is_set():
                                    last_error = "Cancelled by user."
                                    break
                                if not (ep_res.success and ep_res.files):
                                    last_error = ep_res.error
                                    logger.warning("Episode %d (%s) failed: %s", ep_idx, ep_label, ep_res.error)
                                    continue

                            ep_uploaded = await _upload_files_batch(
                                ep_res.files,
                                cand=cand,
                                work_dir=ep_dir,
                                task_id=task_id,
                                slot_lang=slot_lang,
                                slot_res=slot_res,
                                cancel_event=slot_cancel,
                            )
                            if config.delete_after_upload and ep_dir.exists():
                                shutil.rmtree(ep_dir, ignore_errors=True)
                            if ep_uploaded:
                                ep_any_ok = True

                        for rem_tid in ep_queued_ids:
                            status_mgr.active_tasks.pop(rem_tid, None)
                        ep_queued_ids.clear()

                        if slot_cancel.is_set():
                            break
                        if ep_any_ok:
                            slot_ok = True
                            break
                    else:
                        async with status_mgr.download_sem:
                            if slot_cancel.is_set() or status_mgr.is_request_cancelled(req_id):
                                slot_cancel.set()
                                break
                            status_mgr.update_task(
                                task_id,
                                stage="Downloading...",
                                source=f"{cand['label']} · {slot_lang} · {slot_res}",
                                mode_tag="#Torrent » #Upload" if cand.get("is_torrent") else "#Direct » #Upload",
                                current=0,
                                total=0,
                                percent=0.0,
                                speed_bps=0.0,
                                eta="",
                                reset_timer=True,
                            )
                            if ep_groups and len(ep_groups) == 1:
                                cands_list = ep_groups[0].get("candidates")
                                if cands_list is None:
                                    cands_list = await asyncio.to_thread(_expand_raw_urls_to_candidates, ep_groups[0].get("raw_urls") or [])
                                dl_res = await download_candidate_pairs(
                                    cands_list,
                                    output_dir=slot_dir,
                                    downloader_cmd=config.magnet_downloader_cmd,
                                    max_file_mb=config.effective_max_file_mb,
                                    progress_cb=_dl_prog,
                                    cancel_event=slot_cancel,
                                )
                            else:
                                dl_res = await download_any(
                                    source_url=cand["url"],
                                    output_dir=slot_dir,
                                    downloader_cmd=config.magnet_downloader_cmd,
                                    max_file_mb=config.effective_max_file_mb,
                                    progress_cb=_dl_prog,
                                    cancel_event=slot_cancel,
                                )
                            last_backend = dl_res.backend

                        if dl_res.backend == "cancelled" or slot_cancel.is_set():
                            last_error = "Cancelled by user."
                            break

                        if dl_res.success and dl_res.files:
                            batch_ok = await _upload_files_batch(
                                dl_res.files,
                                cand=cand,
                                work_dir=slot_dir,
                                task_id=task_id,
                                slot_lang=slot_lang,
                                slot_res=slot_res,
                                cancel_event=slot_cancel,
                            )
                            if batch_ok:
                                slot_ok = True
                                break
                        else:
                            last_error = dl_res.error
                            logger.warning("%s candidate failed (%s): %s", cand["label"], slot_res, dl_res.error)

            finally:
                for rem_tid in ep_queued_ids:
                    status_mgr.active_tasks.pop(rem_tid, None)
                status_mgr.finish_task(task_id, success=slot_ok)
                if config.delete_after_upload and slot_dir.exists():
                    shutil.rmtree(slot_dir, ignore_errors=True)

        await asyncio.gather(*[_run_slot(idx, s) for idx, s in enumerate(release_slots, start=1)])

        if not uploaded_ids:
            logger.warning("All release slots failed for %r (last_error=%s)", req.query, last_error or "none")
            return {
                "status": "download_failed",
                "backend": last_backend,
                "error": last_error or "All release candidates failed.",
                "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
            }

        return {
            "status": "uploaded",
            "sources": used_sources,
            "uploaded_message_ids": uploaded_ids,
            "uploaded_qualities": uploaded_qualities,
            "file_channel": target_chat,
            "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
        }
    finally:
        if config.delete_after_upload and job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)


async def process_no_result_request(
    client: Client,
    req: NoResultRequest,
    config: BotConfig,
    source_message: Message | None = None,
    status_mgr: GlobalStatusManager | None = None,
    req_id: str | None = None,
) -> dict:
    """
    Core #NoResults automation pipeline:
    - Enforces 1-hour MongoDB TTL duplicate cache (`recent_requests`).
    - Searches BMS/OTT + all 4 movie sites.
    - Alerts Review/Log channel if nothing downloadable is found.
    - If `REQUEST_REVIEW_CHANNEL_ID` is set, posts interactive review card
      (photo card if auto BMS/OTT poster exists, clean text card otherwise; NO black placeholder).
    """
    dedupe_key = f"{req.query.lower()}::{req.user_id or ''}"
    mgr = status_mgr or getattr(client, "_status_manager", None) or GlobalStatusManager(client, config)
    review_mgr: ReviewRequestManager | None = getattr(client, "_review_manager", None)
    mongo_store: BotMongoStore | None = getattr(client, "_mongo_store", None)
    req_id = req_id or f"req_{int(time.time() * 1000)}_{req.user_id or '0'}"

    async with _INFLIGHT_LOCK:
        if dedupe_key in _INFLIGHT_KEYS:
            logger.info("Skipping duplicate in-flight request: %s", dedupe_key)
            mgr.queued_requests = [(rid, q) for rid, q in mgr.queued_requests if rid != req_id]
            return {"status": "duplicate", "query": req.query}
        _INFLIGHT_KEYS.add(dedupe_key)

    target_chat = config.file_channel_id or (source_message.chat.id if source_message else None)
    alert_chat = config.review_channel_id or config.log_channel_id
    dup_cache_key = normalize_text(req.query)

    try:
        if mongo_store and dup_cache_key:
            recent = mongo_store.get_recent_request(dup_cache_key)
            if recent:
                logger.info("Skipping recent duplicate (<1h TTL) request for %r", req.query)
                if alert_chat:
                    try:
                        await client.send_message(
                            chat_id=alert_chat,
                            text=(
                                f"⏭ <b>Duplicate Request (&lt;1h):</b> <code>{html.escape(req.query)}</code>\n"
                                f"Pehle se recent cache me hai (requested by <code>{html.escape(str(recent.get('requested_by') or 'user'))}</code>)."
                            ),
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                    except Exception:
                        pass
                return {"status": "recent_duplicate", "query": req.query}

        async with mgr.process_sem:
            mgr.start_processing_request(req_id)
            if mgr.is_request_cancelled(req_id):
                logger.info("Skipping cancelled #NoResults request: query=%r", req.query)
                return {"status": "cancelled", "query": req.query}
            logger.info("Processing #NoResults request: query=%r user_id=%s name=%s", req.query, req.user_id, req.name)
            plan = await search_and_plan_request(req=req, config=config, status_mgr=mgr, req_id=req_id)

        bms_info = plan["bms_info"]
        release_slots = plan["release_slots"]
        meta_map = plan["meta_map"]

        if mongo_store and dup_cache_key:
            mongo_store.set_recent_request(
                dup_cache_key,
                title=req.query,
                requested_by=req.name or str(req.user_id or ""),
                status="found" if release_slots else "not_found",
            )

        if not release_slots:
            logger.info(
                "No eligible release slots found within max_quality=%s and max_mb=%d for %r",
                config.max_quality,
                config.effective_max_file_mb,
                req.query,
            )
            if alert_chat:
                try:
                    req_by = req.name or str(req.user_id or "User")
                    await client.send_message(
                        chat_id=alert_chat,
                        text=(
                            f"❌ <b>No Downloadable Links Found</b>\n"
                            f"• <b>Request:</b> <code>{html.escape(req.query)}</code>\n"
                            f"• <b>Requested By:</b> <code>{html.escape(str(req_by))}</code>\n"
                            f"• <b>Max Quality Cap:</b> <code>{html.escape(config.max_quality.upper())}</code> | <code>{config.effective_max_file_mb} MB</code>"
                        ),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except Exception:
                    pass
            return {
                "status": "not_found",
                "query": req.query,
                "bms_found": bms_info.get("found"),
                "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
            }

        if not target_chat:
            logger.error("FILE_CHANNEL_ID is not configured; cannot upload downloaded files.")
            return {"status": "missing_file_channel", "slots": len(release_slots)}

        # Interactive Review Channel mode when `REQUEST_REVIEW_CHANNEL_ID` is set
        if config.review_channel_id and review_mgr is not None:
            short_id = review_mgr.generate_short_id(getattr(source_message, "id", None))
            auto_thumb = bms_info.get("telegram_thumb_path") or bms_info.get("saved_image_path")
            raw_img = bms_info.get("saved_image_path")
            job = PendingReviewJob(
                short_id=short_id,
                req_id=req_id,
                req=req,
                target_chat=target_chat,
                review_chat_id=config.review_channel_id,
                bms_info=bms_info,
                meta_map=meta_map,
                release_slots=release_slots,
                languages=plan["languages"],
                qualities=plan["qualities"],
                sites=plan["sites"],
                source_titles=plan.get("source_titles") or {},
                thumb_path=Path(auto_thumb) if auto_thumb else None,
                raw_image_path=Path(raw_img) if raw_img else None,
                is_photo_card=False,
                fallback_frame_seconds=2400,
            )
            caption = ReviewRequestManager.build_caption(job)
            markup = ReviewRequestManager.build_keyboard(job)
            sent_card = None
            if raw_img and Path(raw_img).exists():
                try:
                    sent_card = await client.send_photo(
                        chat_id=config.review_channel_id,
                        photo=str(raw_img),
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                    job.is_photo_card = True
                except Exception as exc:
                    logger.warning("Review card send_photo failed (%s); falling back to text card", exc)
                    sent_card = None

            if sent_card is None:
                sent_card = await client.send_message(
                    chat_id=config.review_channel_id,
                    text=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
                job.is_photo_card = False

            job.review_message_id = sent_card.id
            review_mgr.register(job)
            logger.info(
                "Posted review card #%s (msg_id=%s, photo=%s) in review channel %s for %r",
                short_id,
                sent_card.id,
                job.is_photo_card,
                config.review_channel_id,
                req.query,
            )
            return {
                "status": "pending_review",
                "short_id": short_id,
                "review_message_id": sent_card.id,
                "slots": len(release_slots),
            }

        # Direct auto-download mode (when REQUEST_REVIEW_CHANNEL_ID is not set)
        async with mgr.process_sem:
            return await execute_release_slots(
                client=client,
                req=req,
                config=config,
                status_mgr=mgr,
                req_id=req_id,
                bms_info=bms_info,
                release_slots=release_slots,
                meta_map=meta_map,
                target_chat=target_chat,
                fallback_frame_seconds=2400,
            )
    finally:
        mgr.clear_request_tracking(req_id)
        async with _INFLIGHT_LOCK:
            _INFLIGHT_KEYS.discard(dedupe_key)


def register_handlers(app: Client, config: BotConfig) -> None:
    """Attach all channel listeners and commands to the cbgram Client."""
    mongo_store = BotMongoStore(
        uri=config.mongodb_uri,
        db_name=config.mongo_db_name,
        ttl_seconds=config.duplicate_cache_ttl_seconds,
    )
    status_mgr = GlobalStatusManager(app, config)
    review_mgr = ReviewRequestManager(mongo_store=mongo_store, thumb_dir=config.thumb_dir)
    setattr(app, "_mongo_store", mongo_store)
    setattr(app, "_status_manager", status_mgr)
    setattr(app, "_review_manager", review_mgr)

    dl_commands = ["dl", "leech"]
    extra_cmd = config.post_link_command.lstrip("/").strip().lower()
    if extra_cmd and extra_cmd not in dl_commands:
        dl_commands.append(extra_cmd)

    async def _delete_msg_safe(chat_id: int | str, msg_id: int | None) -> None:
        if not msg_id:
            return
        try:
            await app.delete_messages(chat_id=chat_id, message_ids=msg_id)
        except Exception as exc:
            logger.debug("Could not delete message %s in %s: %s", msg_id, chat_id, exc)

    async def _edit_review_card_safe(job: PendingReviewJob, status_note: str | None = None) -> None:
        if not job.review_message_id:
            return
        caption = ReviewRequestManager.build_caption(job, status_note=status_note)
        markup = ReviewRequestManager.build_keyboard(job)
        try:
            if job.is_photo_card:
                await app.edit_message_caption(
                    chat_id=job.review_chat_id,
                    message_id=job.review_message_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            else:
                await app.edit_message_text(
                    chat_id=job.review_chat_id,
                    message_id=job.review_message_id,
                    text=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
        except Exception:
            pass

    async def _run_review_job_download(job: PendingReviewJob) -> None:
        dedupe_key = f"{job.req.query.lower()}::{job.req.user_id or ''}"
        async with _INFLIGHT_LOCK:
            _INFLIGHT_KEYS.add(dedupe_key)
        try:
            status_mgr.enqueue_request(job.req_id, job.req.query)
            async with status_mgr.process_sem:
                status_mgr.start_processing_request(job.req_id)
                if status_mgr.is_request_cancelled(job.req_id):
                    res = {"status": "cancelled", "error": "Cancelled by user."}
                else:
                    res = await execute_release_slots(
                        client=app,
                        req=job.req,
                        config=config,
                        status_mgr=status_mgr,
                        req_id=job.req_id,
                        bms_info=job.bms_info,
                        release_slots=job.release_slots,
                        meta_map=job.meta_map,
                        target_chat=job.target_chat,
                        thumb_path=job.thumb_path,
                        thumb_getter=lambda: job.thumb_path,
                        fallback_frame_seconds=job.fallback_frame_seconds,
                    )
            if res.get("status") == "uploaded":
                prompt_id = review_mgr.clear_awaiting_target("review", job.short_id)
                await _delete_msg_safe(job.review_chat_id, prompt_id)
                await _delete_msg_safe(job.review_chat_id, job.review_message_id)
                review_mgr.remove(job.short_id)
                logger.info("All files uploaded for #%s; deleted review card %s", job.short_id, job.review_message_id)
            else:
                job.started = False
                review_mgr.persist(job)
                await _edit_review_card_safe(job, status_note=f"Failed: {res.get('error') or res.get('status')}")
        finally:
            status_mgr.clear_request_tracking(job.req_id)
            async with _INFLIGHT_LOCK:
                _INFLIGHT_KEYS.discard(dedupe_key)

    async def _run_feed_instant_download(feed_doc: dict) -> None:
        feed_id = str(feed_doc.get("_id") or feed_doc.get("feed_id") or "feed")
        post_url = str(feed_doc.get("url") or "")
        post_title = str(feed_doc.get("title") or post_url)
        target_chat = config.file_channel_id
        if not target_chat:
            logger.error("FILE_CHANNEL_ID not configured; cannot run instant download for %s", feed_id)
            return

        req_id = f"feed_{feed_id}_{int(time.time() * 1000)}"
        poster_query = clean_movie_title(post_title) or post_title
        status_mgr.enqueue_request(req_id, poster_query)
        try:
            async with status_mgr.process_sem:
                status_mgr.start_processing_request(req_id)
                if status_mgr.is_request_cancelled(req_id):
                    return
                post_info = await asyncio.to_thread(
                    extract_post_slots_from_url,
                    post_url,
                    config.effective_max_file_mb,
                    config.max_quality,
                    bool(os.getenv("REAL_DEBRID_API")),
                )
                release_slots = post_info.get("release_slots") or []
                if not release_slots:
                    logger.warning("Instant Download found 0 eligible links for %s", post_url)
                    return

                custom_thumb = None
                b64 = feed_doc.get("custom_thumb_b64")
                if b64:
                    try:
                        config.thumb_dir.mkdir(parents=True, exist_ok=True)
                        raw_p = config.thumb_dir / f"feed_{feed_id}_raw.jpg"
                        raw_p.write_bytes(base64.b64decode(b64))
                        _, custom_thumb = await asyncio.to_thread(
                            prepare_custom_thumbnail, raw_p, config.thumb_dir, f"feed_{feed_id}"
                        )
                    except Exception:
                        custom_thumb = None

                bms_info = {"found": False, "bms": {}}
                if custom_thumb is None:
                    bms_info = await asyncio.to_thread(
                        fetch_bms_and_save_thumbnail,
                        poster_query,
                        config.thumb_dir,
                        config.default_city,
                    )

                req = NoResultRequest(query=poster_query, name=str(feed_doc.get("site") or "Feed"), raw_text=post_url)
                await execute_release_slots(
                    client=app,
                    req=req,
                    config=config,
                    status_mgr=status_mgr,
                    req_id=req_id,
                    bms_info=bms_info,
                    release_slots=release_slots,
                    meta_map=post_info.get("meta_map") or {},
                    target_chat=target_chat,
                    thumb_path=custom_thumb,
                    fallback_frame_seconds=90,
                )
        finally:
            status_mgr.clear_request_tracking(req_id)

    @app.on_callback_query(filters.regex(r"^status_pg:(prev|next|refresh)$"))
    async def on_status_pagination(client: Client, callback_query: CallbackQuery):
        if not _is_admin_user(getattr(callback_query, "from_user", None), config):
            await callback_query.answer("❌ Admin only action.", show_alert=True)
            return

        action = (callback_query.data or "").split(":", 1)[1]
        page_idx = status_mgr.change_page(action)
        text, markup = status_mgr.render_view()
        msg = callback_query.message
        if msg is not None:
            try:
                await msg.edit_text(
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
                if status_mgr._status_msg is not None and msg.id == status_mgr._status_msg.id:
                    status_mgr._last_text = text
                    status_mgr._last_edit_ts = time.monotonic()
            except Exception:
                pass
        await callback_query.answer(f"Page {page_idx + 1}")

    @app.on_callback_query(filters.regex(r"^rev:(thumb|start|reject|noop):(.+)$"))
    async def on_review_callback(client: Client, callback_query: CallbackQuery):
        if not _is_admin_user(getattr(callback_query, "from_user", None), config):
            await callback_query.answer("❌ Admin only action.", show_alert=True)
            return

        data = callback_query.data or ""
        parts = data.split(":", 2)
        if len(parts) != 3:
            await callback_query.answer("Invalid action.")
            return
        _, action, short_id = parts

        if action == "noop":
            await callback_query.answer("⏳ Download chal raha hai...")
            return

        job = review_mgr.get(short_id)
        if not job:
            await callback_query.answer("⚠️ Ye request expire ya complete ho chuki hai.", show_alert=True)
            return

        if action == "thumb":
            old_prompt_id = review_mgr.clear_awaiting_target("review", short_id)
            await _delete_msg_safe(job.review_chat_id, old_prompt_id)
            prompt = await client.send_message(
                chat_id=job.review_chat_id,
                text=(
                    f"🖼 <b>Request ID</b> <code>#{html.escape(short_id)}</code> "
                    f"(<b>{html.escape(job.req.query)}</b>) — is msg par <b>Reply karke thumbnail image send karo</b>."
                ),
                parse_mode=ParseMode.HTML,
            )
            uid = getattr(getattr(callback_query, "from_user", None), "id", None)
            review_mgr.set_awaiting_thumb("review", short_id, chat_id=job.review_chat_id, prompt_message_id=prompt.id, user_id=uid)
            await callback_query.answer(f"Request #{short_id} ke prompt par Reply karke thumbnail bhejo!")
            return

        if action == "reject":
            prompt_id = review_mgr.clear_awaiting_target("review", short_id)
            await _delete_msg_safe(job.review_chat_id, prompt_id)
            await _delete_msg_safe(job.review_chat_id, job.review_message_id)
            review_mgr.remove(short_id)
            await callback_query.answer("❌ Request rejected & removed.")
            return

        if action == "start":
            if job.started:
                await callback_query.answer("⏳ Download already chal raha hai!")
                return
            job.started = True
            review_mgr.persist(job)
            prompt_id = review_mgr.clear_awaiting_target("review", short_id)
            await _delete_msg_safe(job.review_chat_id, prompt_id)
            await _edit_review_card_safe(job, status_note="Downloading & Uploading...")
            await callback_query.answer("▶️ Download queue me start ho raha hai!")
            asyncio.create_task(_run_review_job_download(job))
            return

    @app.on_callback_query(filters.regex(r"^feed:(dl|thumb|noop):(.+)$"))
    async def on_feed_callback(client: Client, callback_query: CallbackQuery):
        if not _is_admin_user(getattr(callback_query, "from_user", None), config):
            await callback_query.answer("❌ Admin only action.", show_alert=True)
            return

        parts = (callback_query.data or "").split(":", 2)
        if len(parts) != 3:
            await callback_query.answer("Invalid action.")
            return
        _, action, feed_id = parts
        feed_doc = mongo_store.get_feed_post(feed_id)
        if not feed_doc:
            await callback_query.answer("⚠️ Ye feed post cache me nahi mili.", show_alert=True)
            return

        if action == "thumb":
            old_prompt_id = review_mgr.clear_awaiting_target("feed", feed_id)
            await _delete_msg_safe(feed_doc["channel_id"], old_prompt_id)
            prompt = await client.send_message(
                chat_id=feed_doc["channel_id"],
                text=(
                    f"🖼 <b>Feed Post</b> <code>#{html.escape(feed_id)}</code> "
                    f"(<b>{html.escape(str(feed_doc.get('title') or ''))}</b>) — "
                    f"is msg par <b>Reply karke thumbnail image send karo</b>."
                ),
                parse_mode=ParseMode.HTML,
            )
            uid = getattr(getattr(callback_query, "from_user", None), "id", None)
            review_mgr.set_awaiting_thumb("feed", feed_id, chat_id=feed_doc["channel_id"], prompt_message_id=prompt.id, user_id=uid)
            await callback_query.answer(f"Feed #{feed_id} par Reply karke thumbnail photo bhejo!")
            return

        if action == "dl":
            await callback_query.answer("⚡ Instant Download queue me start ho raha hai!")
            asyncio.create_task(_run_feed_instant_download(feed_doc))
            return

    @app.on_message((filters.channel | filters.group | filters.private) & (filters.photo | filters.document))
    async def on_review_thumbnail_upload(client: Client, message: Message):
        target_info = review_mgr.resolve_awaiting_target(message)
        if not target_info:
            return
        kind, target_id = target_info

        is_known_channel = (
            (config.review_channel_id and _matches_channel(message.chat, [config.review_channel_id]))
            or (config.new_posts_channel_id and _matches_channel(message.chat, [config.new_posts_channel_id]))
        )
        if not is_known_channel and not _is_admin(message, config):
            return
        if message.document and not _is_image_document(message.document):
            return

        temp_dl = config.thumb_dir / f"upload_tmp_{kind}_{target_id}_{message.id}"
        try:
            saved_dl = await client.download_media(message, file_name=str(temp_dl))
            if not saved_dl:
                return
            raw_jpg, tg_thumb = await asyncio.to_thread(
                prepare_custom_thumbnail,
                Path(saved_dl),
                config.thumb_dir,
                f"{kind}_{target_id}",
            )
            try:
                Path(saved_dl).unlink(missing_ok=True)
            except Exception:
                pass

            if kind == "review":
                job = review_mgr.get(target_id)
                if not job:
                    return
                job.raw_image_path = raw_jpg
                job.thumb_path = tg_thumb
                job.custom_thumb_set = True

                prompt_id = review_mgr.clear_awaiting_target("review", target_id)
                await _delete_msg_safe(job.review_chat_id, prompt_id)
                await _delete_msg_safe(message.chat.id, message.id)

                caption = ReviewRequestManager.build_caption(job)
                markup = ReviewRequestManager.build_keyboard(job)
                if job.review_message_id and job.is_photo_card:
                    await client.edit_message_media(
                        chat_id=job.review_chat_id,
                        message_id=job.review_message_id,
                        media=InputMediaPhoto(media=str(raw_jpg), caption=caption, parse_mode=ParseMode.HTML),
                        reply_markup=markup,
                    )
                else:
                    old_msg_id = job.review_message_id
                    new_card = await client.send_photo(
                        chat_id=job.review_chat_id,
                        photo=str(raw_jpg),
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                    job.review_message_id = new_card.id
                    job.is_photo_card = True
                    await _delete_msg_safe(job.review_chat_id, old_msg_id)
                review_mgr.persist(job)
                logger.info("Updated custom thumbnail for review #%s", target_id)

            elif kind == "feed":
                feed_doc = mongo_store.get_feed_post(target_id)
                if not feed_doc:
                    return
                prompt_id = review_mgr.clear_awaiting_target("feed", target_id)
                await _delete_msg_safe(feed_doc["channel_id"], prompt_id)
                await _delete_msg_safe(message.chat.id, message.id)

                feed_doc["custom_thumb_b64"] = base64.b64encode(raw_jpg.read_bytes()).decode("ascii")
                bot_un = feed_doc.get("bot_username") or ""
                caption, markup = _build_feed_post_card(feed_doc, bot_un, config.post_link_command)
                if feed_doc.get("message_id") and feed_doc.get("is_photo"):
                    await client.edit_message_media(
                        chat_id=feed_doc["channel_id"],
                        message_id=feed_doc["message_id"],
                        media=InputMediaPhoto(media=str(raw_jpg), caption=caption, parse_mode=ParseMode.HTML),
                        reply_markup=markup,
                    )
                else:
                    old_id = feed_doc.get("message_id")
                    new_msg = await client.send_photo(
                        chat_id=feed_doc["channel_id"],
                        photo=str(raw_jpg),
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                    feed_doc["message_id"] = new_msg.id
                    feed_doc["is_photo"] = True
                    await _delete_msg_safe(feed_doc["channel_id"], old_id)
                mongo_store.save_feed_post(target_id, feed_doc)
                logger.info("Updated custom thumbnail for feed post #%s", target_id)
        except Exception as exc:
            logger.exception("Failed to set custom thumbnail for %s #%s: %s", kind, target_id, exc)

    @app.on_message(filters.command(["start", "help"]) & filters.private)
    async def cmd_start(client: Client, message: Message):
        backend = get_active_downloader_backend(config.magnet_downloader_cmd)
        text = (
            "<b>⚡ VegaMovies + 1TamilMV + BMS Auto Bot</b>\n"
            "Powered by <code>cbgram</code> + <code>cbcrypto</code>\n\n"
            "<b>Commands:</b>\n"
            "• /status — Check channels, workers & clients\n"
            "• /tasks — View live multi-task queue & progress\n"
            "• /cancel <code>&lt;id&gt;</code> (or /cancel_<code>&lt;id&gt;</code>) — Cancel running/queued task\n"
            "• /cancelall — Cancel all active & queued tasks\n"
            "• /bms <code>movie name</code> — Search BMS & fetch xxlarge poster\n"
            "• /1tamilmv <code>movie name</code> — Search 1TamilMV magnets\n"
            "• /vega <code>movie name</code> — Search VegaMovies posts\n"
            "• /cinevood <code>movie name</code> — Search CineVood posts\n"
            "• /hdhub <code>movie name</code> — Search HDHub4u posts\n"
            "• /2gb <code>on|off</code> — Toggle 2GB+ Premium upload limit\n"
            "• /dl <code>url or magnet</code> — Download & upload any link to File Channel\n\n"
            f"<b>Downloader Backend:</b> <code>{backend}</code>"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    @app.on_message(filters.command(["tasks", "statusboard"]))
    async def cmd_tasks(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        text, markup = status_mgr.render_view()
        await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

    @app.on_message(filters.regex(r"^/cancel(?:_([A-Za-z0-9_-]+)|(?:@\w+)?\s+([A-Za-z0-9_-]+))(?:\s|$|@)"))
    async def cmd_cancel_id(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        raw_txt = (message.text or "").strip()
        import re as _re
        m = _re.match(r"^/cancel(?:_([A-Za-z0-9_-]+)|(?:@\w+)?\s+([A-Za-z0-9_-]+))", raw_txt, _re.IGNORECASE)
        cid = (m.group(1) or m.group(2) or "") if m else ""
        ok, reply_txt = status_mgr.cancel_by_id(cid)
        await message.reply_text(reply_txt, parse_mode=ParseMode.HTML)

    @app.on_message(filters.command(["cancelall", "cancel_all"]))
    async def cmd_cancel_all(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        cnt = status_mgr.cancel_all()
        await message.reply_text(
            f"🛑 <b>Cancelled {cnt} active/queued task(s).</b>",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command(["2gb", "bigfile"]))
    async def cmd_2gb(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) >= 2 and parts[1].strip():
            arg = parts[1].strip().lower()
            if arg in {"on", "true", "1", "yes", "enable"}:
                if not config.has_premium_uploader:
                    extra_reason = (
                        "\n\n❌ <code>PREMIUM_SESSION_STRING</code> connect nahi hua (<code>401 AUTH_KEY_UNREGISTERED</code>) — naya session generate karo."
                        if config.premium_session_failed
                        else "\nKoyeb env me <code>PREMIUM_SESSION_STRING</code> (ya <code>SESSION_STRING</code>) add karo, kyunki normal bot token sirf 2000 MB tak hi upload kar sakta hai."
                    )
                    await message.reply_text(
                        "⚠️ <b>2GB+ Upload ON karne ke liye live Telegram Premium session zaroori hai!</b>" + extra_reason,
                        parse_mode=ParseMode.HTML,
                    )
                    return
                config.allow_2gb_plus_upload = True
            elif arg in {"off", "false", "0", "no", "disable"}:
                config.allow_2gb_plus_upload = False
            else:
                await message.reply_text("Usage: <code>/2gb on</code> or <code>/2gb off</code>", parse_mode=ParseMode.HTML)
                return

        state = "ON ✅" if config.allow_2gb_plus_upload else "OFF ❌"
        if config.has_live_premium_client:
            sess_state = "Connected ✅"
        elif config.premium_session_failed:
            sess_state = "Auth Failed (Regenerate Session) ❌"
        elif config.premium_session_string:
            sess_state = "Configured (Offline) ⏳"
        else:
            sess_state = "Not set ❌"
        await message.reply_text(
            f"<b>📦 2GB+ Upload Mode:</b> <code>{state}</code>\n"
            f"<b>👤 Premium Session:</b> <code>{sess_state}</code>\n"
            f"<b>📏 Active Size Limit:</b> <code>{config.effective_max_file_mb} MB</code>\n"
            f"<b>🎞 Max Quality Cap:</b> <code>{html.escape(config.max_quality.upper())}</code>",
            parse_mode=ParseMode.HTML,
        )

    @app.on_message(filters.command("status"))
    async def cmd_status(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        backend = get_active_downloader_backend(config.magnet_downloader_cmd)
        no_res_ch = ", ".join(str(x) for x in config.no_result_channel_ids) or "All channels (not restricted)"
        file_ch = str(config.file_channel_id) if config.file_channel_id else "Not set"
        log_ch = str(config.log_channel_id) if config.log_channel_id else "Same as File Channel"
        rev_ch = str(config.review_channel_id) if config.review_channel_id else "Off (Direct Auto)"
        feed_ch = str(config.new_posts_channel_id) if config.new_posts_channel_id else "Off"
        mongo_state = f"Connected ✅ (TTL {config.duplicate_cache_ttl_seconds}s)" if mongo_store.enabled else "Off (Local JSON)"
        text = (
            "<b>🤖 Bot Status</b>\n"
            f"• <b>No Result Channel(s):</b> <code>{html.escape(no_res_ch)}</code>\n"
            f"• <b>Review Channel:</b> <code>{html.escape(rev_ch)}</code>\n"
            f"• <b>New Posts Feed Channel:</b> <code>{html.escape(feed_ch)}</code>\n"
            f"• <b>MongoDB Persistence:</b> <code>{html.escape(mongo_state)}</code>\n"
            f"• <b>File Channel:</b> <code>{html.escape(file_ch)}</code>\n"
            f"• <b>Log Dashboard Channel:</b> <code>{html.escape(log_ch)}</code>\n"
            f"• <b>Workers (Proc/DL/UL):</b> <code>{config.process_workers} / {config.download_workers} / {config.upload_workers}</code>\n"
            f"• <b>Upload Clients (Bot/Prem):</b> <code>{len(config.upload_clients) or 1} / {len(config.premium_clients)}</code>\n"
            f"• <b>Active / Queued / Done:</b> <code>{len(status_mgr.active_tasks)} / {len(status_mgr.queued_requests)} / {status_mgr.completed_count}</code>\n"
            f"• <b>Auto Process:</b> <code>{config.auto_process_no_results}</code>\n"
            f"• <b>Downloader Backend:</b> <code>{backend}</code>\n"
            f"• <b>Max Quality:</b> <code>{html.escape(config.max_quality.upper())}</code>\n"
            f"• <b>2GB+ Upload:</b> <code>{'ON' if config.allow_2gb_plus_upload else 'OFF'}</code> (limit: <code>{config.effective_max_file_mb} MB</code>)\n"
            f"• <b>Quality Sequence:</b> <code>{' -> '.join(config.preferred_qualities)}</code>"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

    @app.on_message(filters.command("bms"))
    async def cmd_bms(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Usage: <code>/bms John Doe</code>", parse_mode=ParseMode.HTML)
            return
        query = parts[1].strip()
        status_msg = await message.reply_text(f"🔍 Searching BMS for <b>{html.escape(query)}</b>...", parse_mode=ParseMode.HTML)
        info = await asyncio.to_thread(fetch_bms_and_save_thumbnail, query, config.thumb_dir, config.default_city)
        if not info.get("found"):
            await status_msg.edit_text("❌ BMS par koi result nahi mila.")
            return

        data = (info.get("bms") or {}).get("data") or {}
        caption = (
            f"<b>🎬 {html.escape(str(data.get('title') or query))}</b>\n"
            f"<b>Image Type:</b> <code>{html.escape(str(info.get('image_type') or 'none'))}</code>\n"
            f"<b>Rating:</b> {html.escape(str(data.get('rating') or 'N/A'))}\n"
            f"<b>Languages:</b> {html.escape(', '.join(data.get('languages') or []) or 'N/A')}"
        )
        img_path = info.get("saved_image_path")
        if img_path and Path(img_path).exists():
            await message.reply_photo(photo=str(img_path), caption=caption, parse_mode=ParseMode.HTML)
            await status_msg.delete()
        else:
            await status_msg.edit_text(caption, parse_mode=ParseMode.HTML)

    @app.on_message(filters.command("1tamilmv"))
    async def cmd_1tamilmv(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Usage: <code>/1tamilmv movie name</code>", parse_mode=ParseMode.HTML)
            return
        query = parts[1].strip()
        status_msg = await message.reply_text(f"🔍 Searching 1TamilMV for <b>{html.escape(query)}</b>...", parse_mode=ParseMode.HTML)
        try:
            data = await asyncio.to_thread(fetch_1tamilmv, query)
        except Exception as exc:
            await status_msg.edit_text(f"❌ 1TamilMV error: <code>{html.escape(str(exc))}</code>", parse_mode=ParseMode.HTML)
            return

        if not data.get("found") or not data.get("qualities"):
            await status_msg.edit_text("❌ 1TamilMV par koi magnet link nahi mila.")
            return

        lines = [f"<b>🧲 {html.escape(str(data.get('title') or query))}</b>\n"]
        for idx, item in enumerate(data["qualities"][:5], start=1):
            q_name = html.escape(str(item.get("quality") or "Unknown"))
            magnet = html.escape(str(item.get("magnet") or ""))
            lines.append(f"{idx}. <b>{q_name}</b>\n<code>{magnet[:120]}...</code>")

        await status_msg.edit_text("\n".join(lines)[:4000], parse_mode=ParseMode.HTML)

    @app.on_message(filters.command("vega"))
    async def cmd_vega(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Usage: <code>/vega john wick</code>", parse_mode=ParseMode.HTML)
            return
        query = parts[1].strip()
        status_msg = await message.reply_text(f"🔍 Searching VegaMovies for <b>{html.escape(query)}</b>...", parse_mode=ParseMode.HTML)
        try:
            data = await asyncio.to_thread(search_vegamovies, query)
        except Exception as exc:
            await status_msg.edit_text(f"❌ VegaMovies error: <code>{html.escape(str(exc))}</code>", parse_mode=ParseMode.HTML)
            return

        results = data.get("results") or []
        if not results:
            await status_msg.edit_text("❌ VegaMovies par koi result nahi mila.")
            return

        lines = [f"<b>🎥 VegaMovies Results ({data.get('found', len(results))})</b>\n"]
        for idx, item in enumerate(results[:5], start=1):
            title = html.escape(str(item.get("title") or "Untitled"))
            url = html.escape(str(item.get("url") or ""))
            lines.append(f"{idx}. <a href=\"{url}\">{title}</a>")

        await status_msg.edit_text("\n".join(lines)[:4000], parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @app.on_message(filters.command(["hdhub", "hdhub4u"]))
    async def cmd_hdhub(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Usage: <code>/hdhub john wick</code>", parse_mode=ParseMode.HTML)
            return
        query = parts[1].strip()
        status_msg = await message.reply_text(f"🔍 Searching HDHub4u for <b>{html.escape(query)}</b>...", parse_mode=ParseMode.HTML)
        try:
            data = await asyncio.to_thread(search_hdhub4u, query)
        except Exception as exc:
            await status_msg.edit_text(f"❌ HDHub4u error: <code>{html.escape(str(exc))}</code>", parse_mode=ParseMode.HTML)
            return

        results = data.get("results") or []
        if not results:
            await status_msg.edit_text("❌ HDHub4u par koi result nahi mila.")
            return

        lines = [f"<b>🎬 HDHub4u Results ({data.get('found', len(results))})</b>\n"]
        for idx, item in enumerate(results[:5], start=1):
            title = html.escape(str(item.get("title") or "Untitled"))
            url = html.escape(str(item.get("url") or ""))
            lines.append(f"{idx}. <a href=\"{url}\">{title}</a>")

        await status_msg.edit_text("\n".join(lines)[:4000], parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @app.on_message(filters.command(["cinevood", "cine"]))
    async def cmd_cinevood(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Usage: <code>/cinevood john wick</code>", parse_mode=ParseMode.HTML)
            return
        query = parts[1].strip()
        status_msg = await message.reply_text(f"🔍 Searching CineVood for <b>{html.escape(query)}</b>...", parse_mode=ParseMode.HTML)
        try:
            data = await asyncio.to_thread(search_cinevood, query)
        except Exception as exc:
            await status_msg.edit_text(f"❌ CineVood error: <code>{html.escape(str(exc))}</code>", parse_mode=ParseMode.HTML)
            return

        results = data.get("results") or []
        if not results:
            await status_msg.edit_text("❌ CineVood par koi result nahi mila.")
            return

        lines = [f"<b>🎬 CineVood Results ({data.get('found', len(results))})</b>\n"]
        for idx, item in enumerate(results[:5], start=1):
            title = html.escape(str(item.get("title") or "Untitled"))
            url = html.escape(str(item.get("url") or ""))
            lines.append(f"{idx}. <a href=\"{url}\">{title}</a>")

        await status_msg.edit_text("\n".join(lines)[:4000], parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    @app.on_message(filters.command(dl_commands))
    async def cmd_dl(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Usage: <code>/dl &lt;post url, magnet or link&gt;</code>", parse_mode=ParseMode.HTML)
            return

        target_url = parts[1].strip()
        target_chat = config.file_channel_id or message.chat.id

        # If URL is a movie site post (1TamilMV / CineVood / VegaMovies / HDHub4u),
        # extract all available qualities and queue them via multi-worker GlobalStatusManager.
        if identify_site_from_url(target_url):
            status_msg = await message.reply_text(
                f"🔍 <b>Post link detected!</b> Sabhi qualities extract kar raha hoon...\n<code>{html.escape(target_url)}</code>",
                parse_mode=ParseMode.HTML,
            )
            try:
                post_info = await asyncio.to_thread(
                    extract_post_slots_from_url,
                    target_url,
                    config.effective_max_file_mb,
                    config.max_quality,
                    bool(os.getenv("REAL_DEBRID_API")),
                )
            except Exception as exc:
                await status_msg.edit_text(
                    f"❌ Post links extract fail: <code>{html.escape(str(exc))}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return

            release_slots = post_info.get("release_slots") or []
            if not release_slots:
                await status_msg.edit_text("❌ Is post me koi eligible download quality link nahi mila.")
                return

            post_title = str(post_info.get("title") or target_url)
            poster_query = clean_movie_title(post_title) or post_title
            bms_info = await asyncio.to_thread(
                fetch_bms_and_save_thumbnail,
                poster_query,
                config.thumb_dir,
                config.default_city,
            )
            req = NoResultRequest(
                query=poster_query,
                user_id=getattr(getattr(message, "from_user", None), "id", None),
                name=getattr(getattr(message, "from_user", None), "first_name", None),
                raw_text=target_url,
            )
            req_id = f"dl_{message.id}_{int(time.time() * 1000)}"
            short_id = review_mgr.generate_short_id(message.id)
            auto_thumb = bms_info.get("telegram_thumb_path") or bms_info.get("saved_image_path")
            raw_img = bms_info.get("saved_image_path")
            job = PendingReviewJob(
                short_id=short_id,
                req_id=req_id,
                req=req,
                target_chat=target_chat,
                review_chat_id=message.chat.id,
                bms_info=bms_info,
                meta_map=post_info.get("meta_map") or {},
                release_slots=release_slots,
                languages=post_info.get("languages") or ["Multi"],
                qualities=post_info.get("qualities") or ["Auto"],
                sites=[str(post_info.get("site") or "Site")],
                source_titles=(
                    {str(post_info.get("site") or "Site"): str(post_info.get("title") or "").strip()}
                    if post_info.get("title")
                    else {}
                ),
                thumb_path=Path(auto_thumb) if auto_thumb else None,
                raw_image_path=Path(raw_img) if raw_img else None,
                is_photo_card=False,
                fallback_frame_seconds=90,
            )
            caption = ReviewRequestManager.build_caption(job)
            markup = ReviewRequestManager.build_keyboard(job)
            await _delete_msg_safe(message.chat.id, status_msg.id)
            sent_card = None
            if raw_img and Path(raw_img).exists():
                try:
                    sent_card = await message.reply_photo(
                        photo=str(raw_img),
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                    job.is_photo_card = True
                except Exception:
                    sent_card = None
            if sent_card is None:
                sent_card = await message.reply_text(
                    caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
                job.is_photo_card = False

            job.review_message_id = sent_card.id
            review_mgr.register(job)
            return

        status_msg = await message.reply_text("⬇️ Resolving & downloading via WZML-X engine...")
        job_dir = config.download_dir / f"manual_{int(time.time())}"
        try:
            dl_res = await download_any(
                source_url=target_url,
                output_dir=job_dir,
                downloader_cmd=config.magnet_downloader_cmd,
                max_file_mb=config.effective_max_file_mb,
            )
            if not dl_res.success or not dl_res.files:
                await status_msg.edit_text(
                    f"❌ Download failed (<code>{html.escape(dl_res.backend)}</code>):\n<code>{html.escape(str(dl_res.error or 'Unknown error'))}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return

            await status_msg.edit_text(f"⬆️ Uploading {len(dl_res.files)} file(s) to <code>{target_chat}</code>...", parse_mode=ParseMode.HTML)
            for fpath in dl_res.files:
                fsize = fpath.stat().st_size if fpath.exists() else 0
                if fsize > 2000 * 1024 * 1024 and (not config.allow_2gb_plus_upload or not config.has_live_premium_client):
                    await message.reply_text(
                        f"⚠️ Skipped <code>{html.escape(fpath.name)}</code> ({_format_size(fsize)}): >2000 MiB without live Premium session.",
                        parse_mode=ParseMode.HTML,
                    )
                    continue
                dur_sec = await asyncio.to_thread(probe_video_duration_seconds, fpath) if fpath.suffix.lower() in VIDEO_EXTENSIONS else 0
                thumb_p = None
                if fpath.suffix.lower() in VIDEO_EXTENSIONS:
                    thumb_p = await asyncio.to_thread(
                        extract_video_frame_thumbnail, fpath, job_dir / f"frame_{fpath.stem[:30]}.jpg", 90
                    )
                up_client = (config.premium_client or client) if (fsize > 2000 * 1024 * 1024 and config.allow_2gb_plus_upload and config.has_live_premium_client) else client
                clean_dl_name = format_af_release_name(fpath.name)
                dur_line = f"\n<b>⏱ Duration :</b> <code>{format_duration_hhmmss(dur_sec)}</code>" if dur_sec > 0 else ""
                caption = (
                    f"<b>🎬 {html.escape(clean_dl_name)}</b>\n"
                    f"<blockquote><b>📦 Size     :</b> <code>{_format_size(fsize)}</code>"
                    f"{dur_line}\n<b>⚡ Backend  :</b> <code>{html.escape(dl_res.backend)}</code></blockquote>"
                )
                await _upload_file_to_channel(
                    up_client,
                    target_chat,
                    fpath,
                    thumb_p,
                    caption,
                    upload_file_name=clean_dl_name,
                    duration_sec=dur_sec,
                )
            await status_msg.edit_text(f"✅ Uploaded {len(dl_res.files)} file(s) via <code>{html.escape(dl_res.backend)}</code>.", parse_mode=ParseMode.HTML)
        finally:
            if config.delete_after_upload and job_dir.exists():
                shutil.rmtree(job_dir, ignore_errors=True)

    @app.on_message((filters.channel | filters.group) & (filters.text | filters.caption))
    async def on_no_result_post(client: Client, message: Message):
        if not config.auto_process_no_results:
            return
        if not _matches_channel(message.chat, config.no_result_channel_ids):
            return

        text = message.text or message.caption or ""
        if not is_no_result_message(text):
            return

        req = parse_no_result_message(text)
        if not req:
            logger.warning("Detected #NoResults tag but could not parse query from message %s", message.id)
            return

        # Ignore non-movie paragraph/news spam (e.g. >100 chars or >14 words or multi-semicolon text)
        clean_q = req.query.strip()
        if len(clean_q) > 100 or len(clean_q.split()) > 14 or clean_q.count(";") >= 2:
            logger.info("Ignoring spam/non-movie #NoResults paragraph (len=%d): %r", len(clean_q), clean_q[:60])
            return

        req_id = f"req_{message.id}_{int(time.time() * 1000)}"
        status_mgr.enqueue_request(req_id, req.query)
        asyncio.create_task(
            process_no_result_request(
                client=client,
                req=req,
                config=config,
                source_message=message,
                status_mgr=status_mgr,
                req_id=req_id,
            )
        )


def _build_feed_post_card(feed_doc: dict, bot_username: str, command_prefix: str) -> tuple[str, InlineKeyboardMarkup]:
    feed_id = str(feed_doc.get("feed_id") or feed_doc.get("_id") or "")
    site = str(feed_doc.get("site") or "Movie Site")
    title = str(feed_doc.get("title") or "New Release")
    post_url = str(feed_doc.get("url") or "")
    thumb_done = bool(feed_doc.get("custom_thumb_b64"))
    thumb_btn_txt = "🖼 Thumbnail ✅" if thumb_done else "🖼 Set Thumbnail"

    btn_url = build_post_link_button_url(bot_username, command_prefix, post_url)
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⚡ Instant Download", callback_data=f"feed:dl:{feed_id}"),
                InlineKeyboardButton(thumb_btn_txt, callback_data=f"feed:thumb:{feed_id}"),
            ],
            [InlineKeyboardButton("📥 Open in Bot", url=btn_url)],
        ]
    )
    caption = (
        f"<b>🆕 {html.escape(site)}</b>\n"
        f"<b>🎬 {html.escape(title)}</b>\n"
        f"<b>🆔 Feed ID:</b> <code>#{html.escape(feed_id)}</code>\n\n"
        f"<code>{html.escape(post_url)}</code>"
    )[:1024]
    return caption, markup


async def _send_new_post_to_channel(
    client: Client,
    channel_id: int | str,
    bot_username: str,
    command_prefix: str,
    post: dict,
    mongo_store: BotMongoStore | None = None,
) -> None:
    site = str(post.get("site") or "Movie Site")
    title = str(post.get("title") or "New Release")
    post_url = str(post.get("url") or "")
    poster = post.get("poster")
    feed_id = f"FP{int(time.time() * 1000) % 1000000}"

    feed_doc = {
        "feed_id": feed_id,
        "site": site,
        "title": title,
        "url": post_url,
        "poster": poster,
        "channel_id": channel_id,
        "bot_username": bot_username,
        "message_id": None,
        "is_photo": False,
        "custom_thumb_b64": None,
    }
    caption, markup = _build_feed_post_card(feed_doc, bot_username, command_prefix)

    sent = None
    if isinstance(poster, str) and poster.startswith(("http://", "https://")):
        try:
            sent = await client.send_photo(
                chat_id=channel_id,
                photo=poster,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            feed_doc["is_photo"] = True
        except Exception:
            sent = None

    if sent is None:
        sent = await client.send_message(
            chat_id=channel_id,
            text=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=True,
        )
        feed_doc["is_photo"] = False

    feed_doc["message_id"] = getattr(sent, "id", None)
    if mongo_store is not None:
        mongo_store.save_feed_post(feed_id, feed_doc)


async def run_new_posts_watcher(client: Client, config: BotConfig) -> None:
    """
    Background loop that watches all supported sites for new downloadable movie posts
    and pushes them to `NEW_POSTS_CHANNEL_ID` with Instant Download + Set Thumbnail + Bot link.
    """
    if not config.new_posts_channel_id:
        return

    mongo_store: BotMongoStore | None = getattr(client, "_mongo_store", None)
    store = SeenFeedStore(config.feed_state_file, mongo_store=mongo_store)
    try:
        me = await client.get_me()
        bot_username = (getattr(me, "username", None) or "").strip()
    except Exception as exc:
        logger.warning("Failed to get bot username for new-posts watcher: %s", exc)
        return

    if not bot_username:
        logger.warning("Bot username empty; new-posts watcher disabled.")
        return

    logger.info(
        "New-posts feed watcher started -> channel=%s | interval=%ds | bot=@%s | mongo=%s",
        config.new_posts_channel_id,
        config.new_posts_poll_interval,
        bot_username,
        bool(mongo_store and mongo_store.enabled),
    )

    while True:
        try:
            first_boot = not store.is_initialized
            latest = await asyncio.to_thread(fetch_latest_site_posts, 8)
            if first_boot:
                per_site_sent: dict[str, int] = {}
                to_send: list[dict] = []
                all_keys: list[str] = []
                for post in latest:
                    key = _normalize_post_key(post.get("url") or "")
                    if not key:
                        continue
                    all_keys.append(key)
                    skey = str(post.get("site") or "site")
                    count = per_site_sent.get(skey, 0)
                    if count < config.feed_initial_post_limit:
                        to_send.append(post)
                        per_site_sent[skey] = count + 1
                for post in reversed(to_send):
                    try:
                        await _send_new_post_to_channel(
                            client,
                            config.new_posts_channel_id,
                            bot_username,
                            config.post_link_command,
                            post,
                            mongo_store=mongo_store,
                        )
                        await asyncio.sleep(0.8)
                    except Exception as exc:
                        logger.warning("Failed sending initial feed post %s: %s", post.get("url"), exc)
                store.mark_seen(all_keys)
            else:
                new_items = []
                for post in latest:
                    key = _normalize_post_key(post.get("url") or "")
                    if key and not store.contains(key):
                        new_items.append((key, post))
                for key, post in reversed(new_items):
                    try:
                        await _send_new_post_to_channel(
                            client,
                            config.new_posts_channel_id,
                            bot_username,
                            config.post_link_command,
                            post,
                            mongo_store=mongo_store,
                        )
                        store.mark_seen([key])
                        await asyncio.sleep(0.8)
                    except Exception as exc:
                        logger.warning("Failed sending new feed post %s: %s", post.get("url"), exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("New-posts watcher poll error: %s", exc)

        await asyncio.sleep(config.new_posts_poll_interval)
