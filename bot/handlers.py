"""
cbgram (Pyrogram-compatible) message handlers for:
- #NoResults channel automation (BMS xxlarge thumb + 1TamilMV + VegaMovies + File Channel upload)
- Admin/user test & status commands (/start, /status, /bms, /1tamilmv, /vega)
"""

import asyncio
import html
import logging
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
from search_utils import extract_query_languages, score_title_match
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


def _build_upload_caption(
    req: NoResultRequest,
    bms_info: dict,
    tmv_data: dict,
    chosen_quality: dict | None,
    file_path: Path | None = None,
) -> str:
    bms_data = (bms_info.get("bms") or {}).get("data") or {}
    title = bms_data.get("title") or tmv_data.get("title") or req.query
    lines = [f"<b>🎬 {html.escape(str(title))}</b>"]

    meta_parts = []
    if bms_data.get("rating"):
        meta_parts.append(f"⭐ {html.escape(str(bms_data['rating']))}")
    if bms_data.get("duration"):
        meta_parts.append(f"⏱ {html.escape(str(bms_data['duration']))}")
    if bms_data.get("certificate"):
        meta_parts.append(f"🔞 {html.escape(str(bms_data['certificate']))}")
    if meta_parts:
        lines.append(" | ".join(meta_parts))

    if bms_data.get("languages"):
        lines.append(f"<b>Audio/Lang:</b> {html.escape(', '.join(bms_data['languages']))}")
    if bms_data.get("genres"):
        lines.append(f"<b>Genres:</b> {html.escape(', '.join(bms_data['genres']))}")
    if bms_data.get("release_date"):
        lines.append(f"<b>Release:</b> {html.escape(str(bms_data['release_date']))}")

    if chosen_quality and chosen_quality.get("quality"):
        lines.append(f"<b>Quality:</b> <code>{html.escape(str(chosen_quality['quality']))}</code>")

    if file_path and file_path.exists():
        lines.append(f"<b>File:</b> <code>{html.escape(file_path.name)}</code> ({_format_size(file_path.stat().st_size)})")

    if req.name or req.user_id:
        requester = html.escape(req.name or "User")
        uid = f" (<code>{html.escape(req.user_id)}</code>)" if req.user_id else ""
        lines.append(f"<b>Requested By:</b> {requester}{uid}")

    return "\n".join(lines)[:1024]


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
) -> Message | None:
    thumb_arg = str(thumb_path) if (thumb_path and thumb_path.exists()) else None
    is_video = file_path.suffix.lower() in VIDEO_EXTENSIONS
    total_size = file_path.stat().st_size if file_path.exists() else 0

    async def _progress(current: int, total: int):
        if progress_tracker:
            await progress_tracker.on_upload_progress(file_path.name, current, total or total_size)

    if progress_tracker:
        progress_tracker.begin_upload(file_path.name, total_size)
        await progress_tracker.update(
            f"⬆️ <b>Uploading:</b> <code>{html.escape(file_path.name)}</code> ({_format_size(total_size)})...",
            force=True,
        )

    if is_video:
        return await client.send_video(
            chat_id=chat_id,
            video=str(file_path),
            caption=caption,
            parse_mode=ParseMode.HTML,
            thumb=thumb_arg,
            file_name=file_path.name,
            supports_streaming=True,
            progress=_progress if progress_tracker else None,
        )

    return await client.send_document(
        chat_id=chat_id,
        document=str(file_path),
        caption=caption,
        parse_mode=ParseMode.HTML,
        thumb=thumb_arg,
        file_name=file_path.name,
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
        tmv_task = asyncio.to_thread(fetch_1tamilmv, req.query)
        vega_task = asyncio.to_thread(fetch_vegamovies, req.query, None, 1, True)
        cine_task = asyncio.to_thread(fetch_cinevood, req.query, None, 1, True)
        hdhub_task = asyncio.to_thread(fetch_hdhub4u, req.query, None, 1, True)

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

        chosen_tmv = pick_best_magnet(
            tmv_res.get("qualities") or [],
            config.preferred_qualities,
            max_file_mb=config.max_telegram_file_mb,
        )
        vega_links = pick_ordered_vegamovies_links(
            vega_res.get("links") or [],
            config.preferred_qualities,
            max_file_mb=config.max_telegram_file_mb,
        )
        cine_links = pick_ordered_vegamovies_links(
            cine_res.get("links") or [],
            config.preferred_qualities,
            max_file_mb=config.max_telegram_file_mb,
        )
        hdhub_links = pick_ordered_vegamovies_links(
            hdhub_res.get("links") or [],
            config.preferred_qualities,
            max_file_mb=config.max_telegram_file_mb,
        )
        thumb_path: Path | None = bms_info.get("telegram_thumb_path") or bms_info.get("saved_image_path")

        dl_res = None
        chosen_quality = chosen_tmv
        used_source = None

        req_langs = extract_query_languages(req.query)

        tmv_title = (tmv_res.get("title") or ((tmv_res.get("top_match") or {}).get("title")) or "")
        tmv_score = score_title_match(req.query, tmv_title) if chosen_tmv else 0.0
        tmv_has_req_lang = (
            not req_langs
            or any(lang in f"{tmv_title} {chosen_tmv.get('quality') or ''}".lower() for lang in req_langs)
        ) if chosen_tmv else False

        http_sources = [
            ("VegaMovies", "vegamovies_nexdrive", vega_res, vega_links, 3),
            ("CineVood", "cinevood", cine_res, cine_links, 2),
            ("HDHub4u", "hdhub4u", hdhub_res, hdhub_links, 1),
        ]
        scored_http_sources = []
        for label, src_key, res_obj, cand_links, tie_bias in http_sources:
            if not cand_links:
                continue
            src_title = res_obj.get("title") or ((res_obj.get("top_match") or {}).get("title")) or ""
            sc = score_title_match(req.query, src_title)
            if sc < 25.0:
                logger.info("Skipping %s for %r due to low title match score (%.1f): %r", label, req.query, sc, src_title[:70])
                continue
            has_lang = not req_langs or any(lang in src_title.lower() for lang in req_langs)
            scored_http_sources.append((has_lang, sc, tie_bias, label, src_key, cand_links))

        scored_http_sources.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

        async def _try_1tamilmv():
            nonlocal dl_res, used_source, chosen_quality
            if not (chosen_tmv and chosen_tmv.get("magnet")) or tmv_score < 25.0:
                if chosen_tmv and tmv_score < 25.0:
                    logger.info("Skipping 1TamilMV for %r due to low match score (%.1f): %r", req.query, tmv_score, tmv_title[:70])
                return
            logger.info("Trying 1TamilMV magnet (%s) for %r", chosen_tmv.get("quality"), req.query)
            tracker.set_source("1TamilMV", str(chosen_tmv.get("quality") or "Magnet"))
            await tracker.update(
                f"🧲 <b>Trying 1TamilMV:</b> <code>{html.escape(req.query)}</code>...",
                force=True,
            )
            res = await download_any(
                source_url=chosen_tmv["magnet"],
                output_dir=job_dir,
                downloader_cmd=config.magnet_downloader_cmd,
                max_file_mb=config.max_telegram_file_mb,
                progress_cb=tracker.on_download_progress,
            )
            dl_res = res
            if res.success and res.files:
                used_source = "1tamilmv"
                chosen_quality = chosen_tmv
            else:
                logger.warning("1TamilMV download failed for %r: %s", req.query, res.error)

        async def _try_http_sources():
            nonlocal dl_res, used_source, chosen_quality
            for _, _, _, label, src_key, cand_links in scored_http_sources:
                if dl_res is not None and dl_res.success and dl_res.files:
                    break
                for link_item in cand_links:
                    if not link_item.get("url"):
                        continue
                    qual_label = str(link_item.get("quality") or "HD")
                    logger.info("Trying %s pipeline (%s) for %r: %s", label, qual_label, req.query, link_item["url"])
                    tracker.set_source(label, qual_label)
                    await tracker.update(
                        f"⬇️ <b>Resolving {html.escape(label)} ({html.escape(qual_label)}):</b> <code>{html.escape(req.query)}</code>...",
                        force=True,
                    )
                    res = await download_any(
                        source_url=link_item["url"],
                        output_dir=job_dir,
                        downloader_cmd=config.magnet_downloader_cmd,
                        max_file_mb=config.max_telegram_file_mb,
                        progress_cb=tracker.on_download_progress,
                    )
                    dl_res = res
                    if res.success and res.files:
                        used_source = src_key
                        chosen_quality = {"quality": qual_label}
                        return
                    logger.warning("%s candidate failed (%s): %s", label, qual_label, res.error)

        # Prefer matching-language HTTP source ahead of wrong-language 1TamilMV when query requests a language
        best_http_has_lang = bool(scored_http_sources and scored_http_sources[0][0])
        if req_langs and not tmv_has_req_lang and best_http_has_lang:
            await _try_http_sources()
            if dl_res is None or not dl_res.success or not dl_res.files:
                await _try_1tamilmv()
        else:
            await _try_1tamilmv()
            if dl_res is None or not dl_res.success or not dl_res.files:
                await _try_http_sources()

        if dl_res is None:
            logger.info("No 1TamilMV, VegaMovies, CineVood, or HDHub4u link found for %r", req.query)
            return {
                "status": "not_found",
                "query": req.query,
                "bms_found": bms_info.get("found"),
                "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
            }

        if not dl_res.success or not dl_res.files:
            logger.warning(
                "All download attempts failed (%s) for %r: %s",
                dl_res.backend,
                req.query,
                dl_res.error,
            )
            return {
                "status": "download_failed",
                "backend": dl_res.backend,
                "error": dl_res.error,
                "saved_thumb": str(bms_info.get("saved_image_path")) if bms_info.get("saved_image_path") else None,
            }

        if not target_chat:
            logger.error("FILE_CHANNEL_ID is not configured; cannot upload downloaded file.")
            return {"status": "missing_file_channel", "files": [str(f) for f in dl_res.files]}

        if used_source == "1tamilmv":
            meta_title = tmv_res
        elif used_source == "cinevood":
            meta_title = cine_res
        elif used_source == "hdhub4u":
            meta_title = hdhub_res
        else:
            meta_title = vega_res
        uploaded_ids = []
        for file_path in dl_res.files:
            file_size = file_path.stat().st_size if file_path.exists() else 0
            caption = _build_upload_caption(
                req=req,
                bms_info=bms_info,
                tmv_data=meta_title,
                chosen_quality=chosen_quality,
                file_path=file_path,
            )
            logger.info(
                "Uploading %s (%s) to chat_id=%s for %r",
                file_path.name,
                _format_size(file_size),
                target_chat,
                req.query,
            )
            try:
                sent = await _upload_file_to_channel(
                    client=client,
                    chat_id=target_chat,
                    file_path=file_path,
                    thumb_path=thumb_path,
                    caption=caption,
                    progress_tracker=tracker,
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
                logger.info(
                    "Uploaded %s to chat_id=%s (msg_id=%s) for %r",
                    file_path.name,
                    target_chat,
                    sent.id,
                    req.query,
                )

        await tracker.finish(delete=True)
        return {
            "status": "uploaded",
            "source": used_source,
            "backend": dl_res.backend,
            "uploaded_message_ids": uploaded_ids,
            "file_channel": target_chat,
            "quality": chosen_quality.get("quality") if chosen_quality else None,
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
            "• /dl <code>url or magnet</code> — Download & upload any link to File Channel\n\n"
            f"<b>Downloader Backend:</b> <code>{backend}</code>"
        )
        await message.reply_text(text, parse_mode=ParseMode.HTML)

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
            f"• <b>Preferred Qualities:</b> <code>{', '.join(config.preferred_qualities)}</code>"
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
                max_file_mb=config.max_telegram_file_mb,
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
                caption = f"<b>📁 {html.escape(fpath.name)}</b>\n<b>Size:</b> {_format_size(fpath.stat().st_size)}\n<b>Backend:</b> <code>{html.escape(dl_res.backend)}</code>"
                await _upload_file_to_channel(client, target_chat, fpath, None, caption)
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
