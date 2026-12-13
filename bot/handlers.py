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
from cbgram.types import Message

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
from cinevood_extractor import fetch_cinevood, search_cinevood
from hdhub4u_extractor import fetch_hdhub4u, search_hdhub4u
from search_utils import (
    build_release_queue,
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
    clean_file_name = format_clean_release_name(str(raw_name), fallback_langs=langs)
    af_title = f"[ AF ] {clean_file_name}"
    size_line = _format_size(file_path.stat().st_size) if (file_path and file_path.exists()) else "N/A"

    lines = [
        f"<b>🎬 {html.escape(af_title)}</b>",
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


def _is_admin(message: Message, config: BotConfig) -> bool:
    if not config.admin_ids:
        return True
    user = getattr(message, "from_user", None)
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


def _render_progress_bar(percent: float, width: int = 12) -> str:
    pct = max(0.0, min(100.0, percent))
    filled = int(round((pct / 100.0) * width))
    return "█" * filled + "░" * (width - filled)


class _TelegramProgressTracker:
    """Rate-limited live progress message updater inside the destination channel."""

    def __init__(self, client: Client, chat_id: int | str | None, query: str, min_interval: float = 4.5):
        self.client = client
        self.chat_id = chat_id
        self.query = query
        self.min_interval = min_interval
        self.status_msg: Message | None = None
        self.source_label = ""
        self.quality_label = ""
        self._last_edit_ts = 0.0
        self._last_text = ""
        self._upload_start_ts = 0.0
        self._lock = asyncio.Lock()

    def set_source(self, source_label: str, quality_label: str) -> None:
        self.source_label = source_label
        self.quality_label = quality_label

    async def start(self, text: str) -> None:
        if not self.chat_id:
            return
        async with self._lock:
            try:
                self.status_msg = await self.client.send_message(
                    chat_id=self.chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                )
                self._last_text = text
                self._last_edit_ts = time.monotonic()
            except Exception as exc:
                logger.debug("Could not send initial progress message: %s", exc)

    async def update(self, text: str, force: bool = False) -> None:
        if not self.chat_id or not self.status_msg:
            return
        now = time.monotonic()
        if not force and (now - self._last_edit_ts) < self.min_interval:
            return
        if text == self._last_text:
            return
        async with self._lock:
            now = time.monotonic()
            if not force and (now - self._last_edit_ts) < self.min_interval:
                return
            if text == self._last_text:
                return
            try:
                await self.status_msg.edit_text(text=text, parse_mode=ParseMode.HTML)
                self._last_text = text
                self._last_edit_ts = now
            except Exception:
                pass

    async def on_download_progress(self, payload: dict) -> None:
        cur = int(payload.get("current") or 0)
        tot = int(payload.get("total") or 0)
        pct = float(payload.get("percent") or 0.0)
        if not pct and tot > 0:
            pct = (cur * 100.0) / tot
        speed = payload.get("speed_bps")
        eta = payload.get("eta")

        bar = _render_progress_bar(pct)
        src = html.escape(f"{self.source_label} · {self.quality_label}".strip(" ·"))
        size_line = f"{_format_size(cur)} / {_format_size(tot)}" if tot else _format_size(cur)
        speed_txt = f"{_format_size(int(speed))}/s" if speed else "..."
        eta_txt = f" | ⏱ {html.escape(str(eta))}" if eta else ""
        text = (
            f"⬇️ <b>Downloading</b> ({src})\n"
            f"🎬 <code>{html.escape(self.query)}</code>\n"
            f"<code>[{bar}]</code> <b>{pct:.1f}%</b>\n"
            f"📦 {size_line} | ⚡ {speed_txt}{eta_txt}"
        )
        await self.update(text, force=False)

    def begin_upload(self, file_name: str, total_bytes: int) -> None:
        self._upload_start_ts = time.monotonic()

    async def on_upload_progress(self, file_name: str, current: int, total: int) -> None:
        pct = (current * 100.0 / total) if total > 0 else 0.0
        elapsed = max(0.1, time.monotonic() - (self._upload_start_ts or time.monotonic()))
        speed = current / elapsed
        bar = _render_progress_bar(pct)
        text = (
            f"⬆️ <b>Uploading to Channel</b>\n"
            f"🎬 <code>{html.escape(file_name)}</code>\n"
            f"<code>[{bar}]</code> <b>{pct:.1f}%</b>\n"
            f"📦 {_format_size(current)} / {_format_size(total)} | ⚡ {_format_size(int(speed))}/s"
        )
        await self.update(text, force=False)

    async def finish(self, delete: bool = True, final_text: str | None = None) -> None:
        if not self.status_msg:
            return
        if delete:
            try:
                await self.status_msg.delete()
                self.status_msg = None
            except Exception:
                pass
        elif final_text:
            await self.update(final_text, force=True)


async def _upload_file_to_channel(
    client: Client,
    chat_id: int | str,
    file_path: Path,
    thumb_path: Path | None,
    caption: str,
    progress_tracker: _TelegramProgressTracker | None = None,
    upload_file_name: str | None = None,
) -> Message | None:
    thumb_arg = str(thumb_path) if (thumb_path and thumb_path.exists()) else None
    is_video = file_path.suffix.lower() in VIDEO_EXTENSIONS
    total_size = file_path.stat().st_size if file_path.exists() else 0
    display_name = upload_file_name or format_clean_release_name(file_path.name)

    async def _progress(current: int, total: int):
        if progress_tracker:
            await progress_tracker.on_upload_progress(display_name, current, total or total_size)

    if progress_tracker:
        progress_tracker.begin_upload(display_name, total_size)
        await progress_tracker.update(
            f"⬆️ <b>Uploading:</b> <code>{html.escape(display_name)}</code> ({_format_size(total_size)})...",
            force=True,
        )

    if is_video:
        return await client.send_video(
            chat_id=chat_id,
            video=str(file_path),
            caption=caption,
            parse_mode=ParseMode.HTML,
            thumb=thumb_arg,
            file_name=display_name,
            supports_streaming=True,
            progress=_progress if progress_tracker else None,
        )

    return await client.send_document(
        chat_id=chat_id,
        document=str(file_path),
        caption=caption,
        parse_mode=ParseMode.HTML,
        thumb=thumb_arg,
        file_name=display_name,
        progress=_progress if progress_tracker else None,
    )


async def process_no_result_request(
    client: Client,
    req: NoResultRequest,
    config: BotConfig,
    source_message: Message | None = None,
) -> dict:
    """
    Core #NoResults automation pipeline:
    1. Search BMS -> download xxlarge image & prepare Telegram thumbnail
    2. Search 1TamilMV (magnet) & VegaMovies (post -> NexDrive bypass -> direct link) concurrently
    3. Download via WZML-X multi-protocol engine (1TamilMV magnet first, VegaMovies->NexDrive fallback)
    4. Upload file(s) to FILE_CHANNEL_ID with caption & BMS thumbnail
    """
    dedupe_key = f"{req.query.lower()}::{req.user_id or ''}"
    async with _INFLIGHT_LOCK:
        if dedupe_key in _INFLIGHT_KEYS:
            logger.info("Skipping duplicate in-flight request: %s", dedupe_key)
            return {"status": "duplicate", "query": req.query}
        _INFLIGHT_KEYS.add(dedupe_key)

    job_dir = config.download_dir / f"job_{int(time.time())}"
    target_chat = config.file_channel_id or (source_message.chat.id if source_message else None)
    tracker = _TelegramProgressTracker(client=client, chat_id=target_chat, query=req.query)
    keep_status_on_error = False
    try:
        logger.info("Processing #NoResults request: query=%r user_id=%s name=%s", req.query, req.user_id, req.name)
        await tracker.start(f"🔎 <b>Searching:</b> <code>{html.escape(req.query)}</code>...")

        # Run BMS, 1TamilMV, VegaMovies, CineVood, and HDHub4u searches concurrently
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

        thumb_path: Path | None = bms_info.get("telegram_thumb_path") or bms_info.get("saved_image_path")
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

        if not release_slots:
            logger.info("No eligible release slots found within max_quality=%s and max_mb=%d for %r", config.max_quality, effective_max_mb, req.query)
            return {
                "status": "not_found",
                "query": req.query,
                "bms_found": bms_info.get("found"),
                "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
            }

        if not target_chat:
            logger.error("FILE_CHANNEL_ID is not configured; cannot upload downloaded files.")
            return {"status": "missing_file_channel", "slots": len(release_slots)}

        meta_map = {
            "1tamilmv": tmv_res,
            "cinevood": cine_res,
            "hdhub4u": hdhub_res,
            "vegamovies_nexdrive": vega_res,
        }

        uploaded_ids: list[int] = []
        uploaded_qualities: list[str] = []
        used_sources: list[str] = []
        last_dl_res = None

        for slot_idx, slot in enumerate(release_slots, start=1):
            slot_dir = job_dir / f"slot_{slot_idx}"
            slot_lang = slot["lang_bucket"]
            slot_res = slot["resolution"]
            slot_uploaded = False

            try:
                for cand in slot["candidates"]:
                    cand_label = f"{cand['label']} ({slot_lang} · {slot_res})"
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
                    tracker.set_source(cand["label"], f"{slot_lang} · {slot_res}")
                    await tracker.update(
                        f"⬇️ <b>[{slot_idx}/{len(release_slots)}] Resolving {html.escape(cand_label)}:</b> <code>{html.escape(req.query)}</code>...",
                        force=True,
                    )
                    dl_res = await download_any(
                        source_url=cand["url"],
                        output_dir=slot_dir,
                        downloader_cmd=config.magnet_downloader_cmd,
                        max_file_mb=effective_max_mb,
                        progress_cb=tracker.on_download_progress,
                    )
                    last_dl_res = dl_res
                    if not dl_res.success or not dl_res.files:
                        logger.warning("%s candidate failed (%s): %s", cand["label"], slot_res, dl_res.error)
                        continue

                    meta_title = meta_map.get(cand["source_key"], vega_res)
                    chosen_info = {
                        "quality": slot_res,
                        "source_label": cand["source_label"],
                        "lang_bucket": slot_lang,
                        "heading": cand["heading"],
                        "post_title": cand["post_title"],
                    }

                    for file_path in dl_res.files:
                        file_size = file_path.stat().st_size if file_path.exists() else 0
                        needs_premium = file_size > 2000 * 1024 * 1024
                        if needs_premium:
                            if not config.allow_2gb_plus_upload or not config.has_premium_uploader:
                                logger.warning(
                                    "Skipping %s (%s): >2000 MiB and 2GB+ Premium upload is disabled/unconfigured.",
                                    file_path.name,
                                    _format_size(file_size),
                                )
                                continue
                            upload_client = config.premium_client or client
                        else:
                            upload_client = client

                        clean_file_name, caption = _build_upload_naming_and_caption(
                            req=req,
                            bms_info=bms_info,
                            tmv_data=meta_title,
                            chosen_quality=chosen_info,
                            file_path=file_path,
                        )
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
                                thumb_path=thumb_path,
                                caption=caption,
                                progress_tracker=tracker,
                                upload_file_name=clean_file_name,
                            )
                        except Exception as exc:
                            logger.exception(
                                "Telegram upload failed for %s (chat_id=%s, size=%s): %s",
                                file_path.name,
                                target_chat,
                                _format_size(file_size),
                                exc,
                            )
                            keep_status_on_error = True
                            await tracker.finish(
                                delete=False,
                                final_text=f"❌ <b>Upload failed</b> for <code>{html.escape(req.query)}</code>: {html.escape(str(exc)[:180])}",
                            )
                            raise
                        if sent:
                            uploaded_ids.append(sent.id)
                            uploaded_qualities.append(f"{slot_lang}:{slot_res}")
                            if cand["source_key"] not in used_sources:
                                used_sources.append(cand["source_key"])
                            slot_uploaded = True
                            logger.info(
                                "Uploaded %s to chat_id=%s (msg_id=%s) for %r",
                                file_path.name,
                                target_chat,
                                sent.id,
                                req.query,
                            )

                    if slot_uploaded:
                        break
            finally:
                if config.delete_after_upload and slot_dir.exists():
                    shutil.rmtree(slot_dir, ignore_errors=True)

        if not uploaded_ids:
            logger.warning(
                "All release slots failed for %r (last_error=%s)",
                req.query,
                last_dl_res.error if last_dl_res else "none",
            )
            return {
                "status": "download_failed",
                "backend": last_dl_res.backend if last_dl_res else "none",
                "error": last_dl_res.error if last_dl_res else "All release candidates failed.",
                "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
            }

        await tracker.finish(delete=True)
        return {
            "status": "uploaded",
            "sources": used_sources,
            "uploaded_message_ids": uploaded_ids,
            "uploaded_qualities": uploaded_qualities,
            "file_channel": target_chat,
            "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
        }
    finally:
        if not keep_status_on_error:
            await tracker.finish(delete=True)
        async with _INFLIGHT_LOCK:
            _INFLIGHT_KEYS.discard(dedupe_key)
        if config.delete_after_upload and job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)


def register_handlers(app: Client, config: BotConfig) -> None:
    """Attach all channel listeners and commands to the cbgram Client."""

    @app.on_message(filters.command(["start", "help"]) & filters.private)
    async def cmd_start(client: Client, message: Message):
        backend = get_active_downloader_backend(config.magnet_downloader_cmd)
        text = (
            "<b>⚡ VegaMovies + 1TamilMV + BMS Auto Bot</b>\n"
            "Powered by <code>cbgram</code> + <code>cbcrypto</code>\n\n"
            "<b>Commands:</b>\n"
            "• /status — Check channels & downloader status\n"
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
        text = (
            "<b>🤖 Bot Status</b>\n"
            f"• <b>No Result Channel(s):</b> <code>{html.escape(no_res_ch)}</code>\n"
            f"• <b>File Channel:</b> <code>{html.escape(file_ch)}</code>\n"
            f"• <b>Auto Process:</b> <code>{config.auto_process_no_results}</code>\n"
            f"• <b>Downloader Backend:</b> <code>{backend}</code>\n"
            f"• <b>Max Quality:</b> <code>{html.escape(config.max_quality.upper())}</code>\n"
            f"• <b>2GB+ Upload:</b> <code>{'ON' if config.allow_2gb_plus_upload else 'OFF'}</code> (limit: <code>{config.effective_max_file_mb} MB</code>)\n"
            f"• <b>Premium Session:</b> <code>{'Connected' if config.has_premium_uploader else 'Not set'}</code>\n"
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

    @app.on_message(filters.command(["dl", "leech"]))
    async def cmd_dl(client: Client, message: Message):
        if not _is_admin(message, config):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.reply_text("Usage: <code>/dl &lt;magnet or link&gt;</code>", parse_mode=ParseMode.HTML)
            return

        target_url = parts[1].strip()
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

            target_chat = config.file_channel_id or message.chat.id
            await status_msg.edit_text(f"⬆️ Uploading {len(dl_res.files)} file(s) to <code>{target_chat}</code>...", parse_mode=ParseMode.HTML)
            for fpath in dl_res.files:
                fsize = fpath.stat().st_size if fpath.exists() else 0
                up_client = (config.premium_client or client) if (fsize > 2000 * 1024 * 1024 and config.allow_2gb_plus_upload and config.has_premium_uploader) else client
                clean_dl_name = format_clean_release_name(fpath.name)
                caption = f"<b>🎬 {html.escape(f'[ AF ] {clean_dl_name}')}</b>\n<blockquote><b>📦 Size:</b> <code>{_format_size(fsize)}</code>\n<b>⚡ Backend:</b> <code>{html.escape(dl_res.backend)}</code></blockquote>"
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

        asyncio.create_task(
            process_no_result_request(
                client=client,
                req=req,
                config=config,
                source_message=message,
            )
        )
