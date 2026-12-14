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
from bot.downloader import (
    VIDEO_EXTENSIONS,
    download_any,
    get_active_downloader_backend,
    pick_best_magnet,
    pick_best_vegamovies_link,
    pick_ordered_vegamovies_links,
)
from bot.media import fetch_bms_and_save_thumbnail
from bot.parser import NoResultRequest, is_no_result_message, parse_no_result_message
from bot.review_manager import (
    PendingReviewJob,
    ReviewRequestManager,
    create_placeholder_poster,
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

    _, res_label = detect_resolution_info(meta_blob)
    if chosen_quality and chosen_quality.get("quality") in {"360p", "480p", "720p", "1080p", "2K", "4K"}:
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

    lines = [
        f"<b>🎬 {html.escape(clean_file_name)}</b>",
        "",
        f"<blockquote><b>⚙️ Quality :</b> <code>{html.escape(quality_line)}</code>",
        f"<b>🔊 Lang    :</b> <code>{html.escape(lang_line)}</code>",
        f"<b>📦 Size    :</b> <code>{html.escape(size_line)}</code></blockquote>",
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


async def _upload_file_to_channel(
    client: Client,
    chat_id: int | str,
    file_path: Path,
    thumb_path: Path | None,
    caption: str,
    progress_cb=None,
    upload_file_name: str | None = None,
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
        return await client.send_video(
            chat_id=chat_id,
            video=str(file_path),
            caption=caption,
            parse_mode=ParseMode.HTML,
            thumb=thumb_arg,
            file_name=display_name,
            supports_streaming=True,
            progress=_progress if progress_cb else None,
        )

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
        if score_title_match(req.query, str(q_item.get("post_title") or tmv_res.get("title") or "")) >= 25.0
    ]
    http_site_sources: list[tuple[str, str, list[dict]]] = []
    for label, src_key, res_obj in (
        ("VegaMovies", "vegamovies_nexdrive", vega_res),
        ("CineVood", "cinevood", cine_res),
        ("HDHub4u", "hdhub4u", hdhub_res),
    ):
        valid_links = [
            lk for lk in (res_obj.get("links") or [])
            if score_title_match(req.query, str(lk.get("post_title") or res_obj.get("title") or "")) >= 25.0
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
) -> dict:
    """Download and upload all planned release slots via multi-worker GlobalStatusManager."""
    job_dir = config.download_dir / f"job_{int(time.time() * 1000)}_{req_id}"
    uploaded_ids: list[int] = []
    uploaded_qualities: list[str] = []
    used_sources: list[str] = []
    last_error: str | None = None
    last_backend: str = "none"
    default_thumb: Path | None = thumb_path or bms_info.get("telegram_thumb_path") or bms_info.get("saved_image_path")

    try:
        async def _run_slot(slot_idx: int, slot: dict) -> None:
            nonlocal last_error, last_backend
            slot_dir = job_dir / f"slot_{slot_idx}"
            slot_lang = slot["lang_bucket"]
            slot_res = slot["resolution"]
            task_id = f"{req_id}_slot_{slot_idx}"

            dl_res = None
            winning_cand = None

            try:
                async with status_mgr.download_sem:
                    first_cand = slot["candidates"][0]
                    init_title = format_af_release_name(
                        first_cand.get("post_title") or req.query,
                        fallback_langs=extract_languages_from_text(slot_lang),
                    )
                    status_mgr.register_task(
                        task_id,
                        title=init_title,
                        stage="Downloading...",
                        source=f"{first_cand['label']} · {slot_lang} · {slot_res}",
                        mode_tag="#Torrent » #Upload" if first_cand.get("is_torrent") else "#Direct » #Upload",
                    )

                    for cand in slot["candidates"]:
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

                        dl_res = await download_any(
                            source_url=cand["url"],
                            output_dir=slot_dir,
                            downloader_cmd=config.magnet_downloader_cmd,
                            max_file_mb=config.effective_max_file_mb,
                            progress_cb=_dl_prog,
                        )
                        last_backend = dl_res.backend
                        if dl_res.success and dl_res.files:
                            winning_cand = cand
                            break
                        last_error = dl_res.error
                        logger.warning("%s candidate failed (%s): %s", cand["label"], slot_res, dl_res.error)

                if not winning_cand or not dl_res or not dl_res.success or not dl_res.files:
                    status_mgr.finish_task(task_id, success=False)
                    return

                meta_title = meta_map.get(winning_cand["source_key"], {})
                chosen_info = {
                    "quality": slot_res,
                    "source_label": winning_cand["source_label"],
                    "lang_bucket": slot_lang,
                    "heading": winning_cand["heading"],
                    "post_title": winning_cand["post_title"],
                }

                async with status_mgr.upload_sem:
                    slot_ok = False
                    for file_path in dl_res.files:
                        file_size = file_path.stat().st_size if file_path.exists() else 0
                        needs_premium = file_size > 2000 * 1024 * 1024
                        if needs_premium and (not config.allow_2gb_plus_upload or not config.has_premium_uploader):
                            logger.warning(
                                "Skipping %s (%s): >2000 MiB and 2GB+ Premium upload is disabled/unconfigured.",
                                file_path.name,
                                _format_size(file_size),
                            )
                            continue

                        upload_client = status_mgr.pick_upload_client(needs_premium=needs_premium)
                        clean_file_name, caption = _build_upload_naming_and_caption(
                            req=req,
                            bms_info=bms_info,
                            tmv_data=meta_title,
                            chosen_quality=chosen_info,
                            file_path=file_path,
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

                        active_thumb = (thumb_getter() if thumb_getter else None) or default_thumb
                        logger.info(
                            "Uploading %s (%s, premium=%s) to chat_id=%s for %r",
                            clean_file_name,
                            _format_size(file_size),
                            needs_premium,
                            target_chat,
                            req.query,
                        )
                        try:
                            sent = await _upload_file_to_channel(
                                client=upload_client,
                                chat_id=target_chat,
                                file_path=file_path,
                                thumb_path=active_thumb,
                                caption=caption,
                                progress_cb=_ul_prog,
                                upload_file_name=clean_file_name,
                            )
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

                        if sent:
                            uploaded_ids.append(sent.id)
                            uploaded_qualities.append(f"{slot_lang}:{slot_res}")
                            if winning_cand["source_key"] not in used_sources:
                                used_sources.append(winning_cand["source_key"])
                            slot_ok = True
                            logger.info(
                                "Uploaded %s to chat_id=%s (msg_id=%s) for %r",
                                clean_file_name,
                                target_chat,
                                sent.id,
                                req.query,
                            )

                    status_mgr.finish_task(task_id, success=slot_ok)
            finally:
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
    - Searches BMS/OTT + all 4 movie sites.
    - If `REQUEST_REVIEW_CHANNEL_ID` is configured, posts an interactive review card
      with `[Set Thumbnail]`, `[Start Download]`, `[Reject]` instead of downloading blindly.
    - Otherwise immediately runs multi-worker download & upload.
    """
    dedupe_key = f"{req.query.lower()}::{req.user_id or ''}"
    mgr = status_mgr or getattr(client, "_status_manager", None) or GlobalStatusManager(client, config)
    review_mgr: ReviewRequestManager | None = getattr(client, "_review_manager", None)
    req_id = req_id or f"req_{int(time.time() * 1000)}_{req.user_id or '0'}"

    async with _INFLIGHT_LOCK:
        if dedupe_key in _INFLIGHT_KEYS:
            logger.info("Skipping duplicate in-flight request: %s", dedupe_key)
            mgr.queued_requests = [(rid, q) for rid, q in mgr.queued_requests if rid != req_id]
            return {"status": "duplicate", "query": req.query}
        _INFLIGHT_KEYS.add(dedupe_key)

    target_chat = config.file_channel_id or (source_message.chat.id if source_message else None)
    release_dedupe_in_finally = True
    try:
        async with mgr.process_sem:
            mgr.start_processing_request(req_id)
            logger.info("Processing #NoResults request: query=%r user_id=%s name=%s", req.query, req.user_id, req.name)
            plan = await search_and_plan_request(req=req, config=config, status_mgr=mgr, req_id=req_id)

        bms_info = plan["bms_info"]
        release_slots = plan["release_slots"]
        meta_map = plan["meta_map"]

        if not release_slots:
            logger.info(
                "No eligible release slots found within max_quality=%s and max_mb=%d for %r",
                config.max_quality,
                config.effective_max_file_mb,
                req.query,
            )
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
            if not (raw_img and Path(raw_img).exists()):
                raw_img = create_placeholder_poster(
                    req.query,
                    config.thumb_dir / f"placeholder_{short_id}.jpg",
                )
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
                thumb_path=Path(auto_thumb) if auto_thumb else None,
                raw_image_path=Path(raw_img),
            )
            sent_card = await client.send_photo(
                chat_id=config.review_channel_id,
                photo=str(job.raw_image_path),
                caption=ReviewRequestManager.build_caption(job),
                parse_mode=ParseMode.HTML,
                reply_markup=ReviewRequestManager.build_keyboard(job),
            )
            job.review_message_id = sent_card.id
            review_mgr.register(job)
            logger.info(
                "Posted review card #%s (msg_id=%s) in review channel %s for %r",
                short_id,
                sent_card.id,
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
            )
    finally:
        mgr.start_processing_request(req_id)
        if release_dedupe_in_finally:
            async with _INFLIGHT_LOCK:
                _INFLIGHT_KEYS.discard(dedupe_key)


def register_handlers(app: Client, config: BotConfig) -> None:
    """Attach all channel listeners and commands to the cbgram Client."""
    status_mgr = GlobalStatusManager(app, config)
    review_mgr = ReviewRequestManager()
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

    async def _run_review_job_download(job: PendingReviewJob) -> None:
        dedupe_key = f"{job.req.query.lower()}::{job.req.user_id or ''}"
        async with _INFLIGHT_LOCK:
            _INFLIGHT_KEYS.add(dedupe_key)
        try:
            status_mgr.enqueue_request(job.req_id, job.req.query)
            async with status_mgr.process_sem:
                status_mgr.start_processing_request(job.req_id)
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
                )
            if res.get("status") == "uploaded":
                prompt_id = review_mgr.clear_awaiting_for_job(job.short_id)
                await _delete_msg_safe(job.review_chat_id, prompt_id)
                await _delete_msg_safe(job.review_chat_id, job.review_message_id)
                review_mgr.remove(job.short_id)
                logger.info("All files uploaded for #%s; deleted review card %s", job.short_id, job.review_message_id)
            else:
                job.started = False
                if job.review_message_id:
                    try:
                        await app.edit_message_caption(
                            chat_id=job.review_chat_id,
                            message_id=job.review_message_id,
                            caption=ReviewRequestManager.build_caption(job, status_note=f"Failed: {res.get('error') or res.get('status')}"),
                            parse_mode=ParseMode.HTML,
                            reply_markup=ReviewRequestManager.build_keyboard(job),
                        )
                    except Exception:
                        pass
        finally:
            status_mgr.start_processing_request(job.req_id)
            async with _INFLIGHT_LOCK:
                _INFLIGHT_KEYS.discard(dedupe_key)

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
            old_prompt_id = review_mgr.clear_awaiting_for_job(short_id)
            await _delete_msg_safe(job.review_chat_id, old_prompt_id)
            prompt = await client.send_message(
                chat_id=job.review_chat_id,
                text=(
                    f"🖼 <b>Request ID</b> <code>#{html.escape(short_id)}</code> "
                    f"(<b>{html.escape(job.req.query)}</b>) ke liye thumbnail image send karo."
                ),
                parse_mode=ParseMode.HTML,
            )
            uid = getattr(getattr(callback_query, "from_user", None), "id", None)
            review_mgr.set_awaiting_thumb(short_id, prompt_message_id=prompt.id, user_id=uid)
            await callback_query.answer(f"Request #{short_id} ke liye thumbnail photo bhejo!")
            return

        if action == "reject":
            prompt_id = review_mgr.clear_awaiting_for_job(short_id)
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
            prompt_id = review_mgr.clear_awaiting_for_job(short_id)
            await _delete_msg_safe(job.review_chat_id, prompt_id)
            try:
                await callback_query.message.edit_caption(
                    caption=ReviewRequestManager.build_caption(job, status_note="Downloading & Uploading..."),
                    parse_mode=ParseMode.HTML,
                    reply_markup=ReviewRequestManager.build_keyboard(job),
                )
            except Exception:
                pass
            await callback_query.answer("▶️ Download queue me start ho raha hai!")
            asyncio.create_task(_run_review_job_download(job))
            return

    @app.on_message((filters.channel | filters.group | filters.private) & (filters.photo | filters.document))
    async def on_review_thumbnail_upload(client: Client, message: Message):
        if not config.review_channel_id:
            return
        is_review_chat = _matches_channel(message.chat, [config.review_channel_id])
        if not is_review_chat and not _is_admin(message, config):
            return
        if message.document and not _is_image_document(message.document):
            return

        job = review_mgr.resolve_awaiting_job_for_message(message, is_review_chat=is_review_chat)
        if not job:
            return

        temp_dl = config.thumb_dir / f"upload_tmp_{job.short_id}_{message.id}"
        try:
            saved_dl = await client.download_media(message, file_name=str(temp_dl))
            if not saved_dl:
                return
            raw_jpg, tg_thumb = await asyncio.to_thread(
                prepare_custom_thumbnail,
                Path(saved_dl),
                config.thumb_dir,
                job.short_id,
            )
            try:
                Path(saved_dl).unlink(missing_ok=True)
            except Exception:
                pass

            job.raw_image_path = raw_jpg
            job.thumb_path = tg_thumb
            job.custom_thumb_set = True

            prompt_id = review_mgr.clear_awaiting_for_job(job.short_id)
            await _delete_msg_safe(job.review_chat_id, prompt_id)
            if is_review_chat:
                await _delete_msg_safe(job.review_chat_id, message.id)

            if job.review_message_id:
                await client.edit_message_media(
                    chat_id=job.review_chat_id,
                    message_id=job.review_message_id,
                    media=InputMediaPhoto(
                        media=str(raw_jpg),
                        caption=ReviewRequestManager.build_caption(job),
                        parse_mode=ParseMode.HTML,
                    ),
                    reply_markup=ReviewRequestManager.build_keyboard(job),
                )
            logger.info("Updated custom thumbnail for review #%s", job.short_id)
        except Exception as exc:
            logger.exception("Failed to set custom thumbnail for #%s: %s", job.short_id, exc)

    @app.on_message(filters.command(["start", "help"]) & filters.private)
    async def cmd_start(client: Client, message: Message):
        backend = get_active_downloader_backend(config.magnet_downloader_cmd)
        text = (
            "<b>⚡ VegaMovies + 1TamilMV + BMS Auto Bot</b>\n"
            "Powered by <code>cbgram</code> + <code>cbcrypto</code>\n\n"
            "<b>Commands:</b>\n"
            "• /status — Check channels, workers & clients\n"
            "• /tasks — View live multi-task queue & progress\n"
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
        await message.reply_text(status_mgr.render_text(), parse_mode=ParseMode.HTML)

    @app.on_message(filters.command(["2gb", "bigfile"]))
    async def cmd_2gb(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) >= 2 and parts[1].strip():
            arg = parts[1].strip().lower()
            if arg in {"on", "true", "1", "yes", "enable"}:
                if not config.has_premium_uploader:
                    await message.reply_text(
                        "⚠️ <b>2GB+ Upload ON karne ke liye Telegram Premium session zaroori hai!</b>\n"
                        "Koyeb env me <code>PREMIUM_SESSION_STRING</code> (ya <code>SESSION_STRING</code>) add karo, kyunki normal bot token sirf 2000 MB tak hi upload kar sakta hai.",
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
        sess_state = "Connected ✅" if config.has_premium_uploader else "Not set ❌"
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
        text = (
            "<b>🤖 Bot Status</b>\n"
            f"• <b>No Result Channel(s):</b> <code>{html.escape(no_res_ch)}</code>\n"
            f"• <b>Review Channel:</b> <code>{html.escape(rev_ch)}</code>\n"
            f"• <b>New Posts Feed Channel:</b> <code>{html.escape(feed_ch)}</code>\n"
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
            langs_txt = ", ".join(post_info.get("languages") or []) or "Multi"
            quals_txt = ", ".join(post_info.get("qualities") or []) or "Auto"
            await status_msg.edit_text(
                f"✅ <b>{html.escape(post_title)}</b>\n"
                f"• <b>Site:</b> <code>{html.escape(str(post_info.get('site') or 'Site'))}</code>\n"
                f"• <b>Languages:</b> <code>{html.escape(langs_txt)}</code>\n"
                f"• <b>Qualities:</b> <code>{html.escape(quals_txt)}</code> ({len(release_slots)} files queued)\n"
                f"⏳ Download & upload start ho raha hai...",
                parse_mode=ParseMode.HTML,
            )

            async def _run_post_dl():
                status_mgr.enqueue_request(req_id, poster_query)
                try:
                    async with status_mgr.process_sem:
                        status_mgr.start_processing_request(req_id)
                        res = await execute_release_slots(
                            client=client,
                            req=req,
                            config=config,
                            status_mgr=status_mgr,
                            req_id=req_id,
                            bms_info=bms_info,
                            release_slots=release_slots,
                            meta_map=post_info.get("meta_map") or {},
                            target_chat=target_chat,
                        )
                    if res.get("status") == "uploaded":
                        await status_msg.edit_text(
                            f"✅ <b>Completed:</b> <code>{html.escape(poster_query)}</code>\n"
                            f"Uploaded <b>{len(res.get('uploaded_message_ids') or [])}</b> file(s) to <code>{target_chat}</code>.",
                            parse_mode=ParseMode.HTML,
                        )
                    else:
                        await status_msg.edit_text(
                            f"❌ Download failed: <code>{html.escape(str(res.get('error') or res.get('status')))}</code>",
                            parse_mode=ParseMode.HTML,
                        )
                finally:
                    status_mgr.start_processing_request(req_id)

            asyncio.create_task(_run_post_dl())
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
                up_client = (config.premium_client or client) if (fsize > 2000 * 1024 * 1024 and config.allow_2gb_plus_upload and config.has_premium_uploader) else client
                clean_dl_name = format_af_release_name(fpath.name)
                caption = f"<b>🎬 {html.escape(clean_dl_name)}</b>\n<blockquote><b>📦 Size:</b> <code>{_format_size(fsize)}</code>\n<b>⚡ Backend:</b> <code>{html.escape(dl_res.backend)}</code></blockquote>"
                await _upload_file_to_channel(up_client, target_chat, fpath, None, caption, upload_file_name=clean_dl_name)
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


async def _send_new_post_to_channel(
    client: Client,
    channel_id: int | str,
    bot_username: str,
    command_prefix: str,
    post: dict,
) -> None:
    site = str(post.get("site") or "Movie Site")
    title = str(post.get("title") or "New Release")
    post_url = str(post.get("url") or "")
    poster = post.get("poster")

    btn_url = build_post_link_button_url(bot_username, command_prefix, post_url)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("📥 Post Link", url=btn_url)]])
    caption = (
        f"<b>🆕 {html.escape(site)}</b>\n"
        f"<b>🎬 {html.escape(title)}</b>\n\n"
        f"<code>{html.escape(post_url)}</code>"
    )[:1024]

    if isinstance(poster, str) and poster.startswith(("http://", "https://")):
        try:
            await client.send_photo(
                chat_id=channel_id,
                photo=poster,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            return
        except Exception:
            pass

    await client.send_message(
        chat_id=channel_id,
        text=caption,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        disable_web_page_preview=True,
    )


async def run_new_posts_watcher(client: Client, config: BotConfig) -> None:
    """
    Background loop that watches all supported sites for new posts and pushes them
    to `NEW_POSTS_CHANNEL_ID` with a deep-link `Post Link` button (`/dl <post_url>`).
    """
    if not config.new_posts_channel_id:
        return

    store = SeenFeedStore(config.feed_state_file)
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
        "New-posts feed watcher started -> channel=%s | interval=%ds | bot=@%s",
        config.new_posts_channel_id,
        config.new_posts_poll_interval,
        bot_username,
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
