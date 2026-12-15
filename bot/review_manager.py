"""
Interactive Review & Feed Thumbnail Manager (with optional MongoDB persistence)
================================================================================
- Supports BOTH `#NoResults` Review Channel cards (`REQUEST_REVIEW_CHANNEL_ID`)
  AND `/dl <post_url>` confirmation cards.
- No black placeholder images: sends clean text card when auto poster wasn't found,
  and when custom thumbnail is uploaded (or video frame extracted via ffmpeg at upload
  time: 40 min for #NoResults / 90s for `/dl`), upgrades cleanly!
- Also tracks pending `Set Thumbnail` prompts for `NEW_POSTS_CHANNEL_ID` feed posts.
"""

import base64
from dataclasses import dataclass, field
import html
import logging
from pathlib import Path
import time

from cbgram.enums import ParseMode
from cbgram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from PIL import Image

from bot.media import _prepare_telegram_thumb
from bot.parser import NoResultRequest

logger = logging.getLogger("vegamovies.review")


@dataclass
class PendingReviewJob:
    short_id: str
    req_id: str
    req: NoResultRequest
    target_chat: int | str
    review_chat_id: int | str
    bms_info: dict
    meta_map: dict
    release_slots: list[dict]
    languages: list[str]
    qualities: list[str]
    sites: list[str]
    source_titles: dict[str, str] = field(default_factory=dict)
    thumb_path: Path | None = None
    raw_image_path: Path | None = None
    review_message_id: int | None = None
    is_photo_card: bool = False
    prompt_message_id: int | None = None
    custom_thumb_set: bool = False
    started: bool = False
    fallback_frame_seconds: int = 2400  # 40 min for NoResults; 90s for /dl
    created_at: float = field(default_factory=time.time)


class ReviewRequestManager:
    """Tracks pending review cards, feed post thumb prompts, and optional MongoDB backup."""

    def __init__(self, mongo_store=None, thumb_dir: Path | None = None):
        self.mongo_store = mongo_store
        self.thumb_dir = thumb_dir or Path("downloads/thumbs")
        self.jobs: dict[str, PendingReviewJob] = {}
        # Maps prompt_message_id -> ("review"|"feed", target_id)
        self.awaiting_prompt_msg: dict[int, tuple[str, str]] = {}
        # Maps chat_id -> ("review"|"feed", target_id)
        self.awaiting_chat_latest: dict[int | str, tuple[str, str]] = {}
        # Maps user_id -> ("review"|"feed", target_id)
        self.awaiting_user: dict[int, tuple[str, str]] = {}

    def generate_short_id(self, seed: int | None = None) -> str:
        base = seed if seed else int(time.time() * 1000) % 1000000
        candidate = f"AF{base}"
        suffix = 1
        while candidate in self.jobs or (self.mongo_store and self.mongo_store.get_review_job(candidate)):
            candidate = f"AF{base}_{suffix}"
            suffix += 1
        return candidate

    def _serialize_job(self, job: PendingReviewJob) -> dict:
        custom_b64 = None
        if job.custom_thumb_set and job.raw_image_path and Path(job.raw_image_path).exists():
            try:
                custom_b64 = base64.b64encode(Path(job.raw_image_path).read_bytes()).decode("ascii")
            except Exception:
                pass
        return {
            "short_id": job.short_id,
            "req_id": job.req_id,
            "req": {
                "query": job.req.query,
                "user_id": job.req.user_id,
                "name": job.req.name,
                "raw_text": job.req.raw_text,
            },
            "target_chat": job.target_chat,
            "review_chat_id": job.review_chat_id,
            "bms_info": {
                "found": bool((job.bms_info or {}).get("found")),
                "source": (job.bms_info or {}).get("source"),
                "title": (job.bms_info or {}).get("title"),
                "image_url": (job.bms_info or {}).get("image_url"),
            },
            "meta_map": {},
            "release_slots": job.release_slots,
            "languages": job.languages,
            "qualities": job.qualities,
            "sites": job.sites,
            "source_titles": job.source_titles,
            "review_message_id": job.review_message_id,
            "is_photo_card": job.is_photo_card,
            "custom_thumb_set": job.custom_thumb_set,
            "custom_thumb_b64": custom_b64,
            "started": job.started,
            "fallback_frame_seconds": job.fallback_frame_seconds,
            "created_at": job.created_at,
        }

    def _deserialize_job(self, doc: dict) -> PendingReviewJob | None:
        try:
            sid = str(doc["short_id"])
            req_d = doc.get("req") or {}
            req = NoResultRequest(
                query=str(req_d.get("query") or ""),
                user_id=req_d.get("user_id"),
                name=req_d.get("name"),
                raw_text=req_d.get("raw_text") or "",
            )
            raw_path = None
            thumb_path = None
            b64 = doc.get("custom_thumb_b64")
            if b64:
                self.thumb_dir.mkdir(parents=True, exist_ok=True)
                raw_path = self.thumb_dir / f"custom_{sid}_raw.jpg"
                thumb_path = self.thumb_dir / f"custom_{sid}_tg.jpg"
                raw_path.write_bytes(base64.b64decode(b64))
                _prepare_telegram_thumb(raw_path, thumb_path)
            return PendingReviewJob(
                short_id=sid,
                req_id=str(doc.get("req_id") or sid),
                req=req,
                target_chat=doc["target_chat"],
                review_chat_id=doc["review_chat_id"],
                bms_info=doc.get("bms_info") or {"found": False},
                meta_map=doc.get("meta_map") or {},
                release_slots=doc.get("release_slots") or [],
                languages=doc.get("languages") or [],
                qualities=doc.get("qualities") or [],
                sites=doc.get("sites") or [],
                source_titles=doc.get("source_titles") or {},
                thumb_path=thumb_path,
                raw_image_path=raw_path,
                review_message_id=doc.get("review_message_id"),
                is_photo_card=bool(doc.get("is_photo_card")),
                custom_thumb_set=bool(doc.get("custom_thumb_set")),
                started=False,
                fallback_frame_seconds=int(doc.get("fallback_frame_seconds") or 2400),
                created_at=float(doc.get("created_at") or time.time()),
            )
        except Exception as exc:
            logger.debug("Failed deserializing review job: %s", exc)
            return None

    def register(self, job: PendingReviewJob) -> None:
        self.jobs[job.short_id] = job
        if self.mongo_store:
            self.mongo_store.save_review_job(job.short_id, self._serialize_job(job))

    def persist(self, job: PendingReviewJob) -> None:
        if self.mongo_store:
            self.mongo_store.save_review_job(job.short_id, self._serialize_job(job))

    def get(self, short_id: str) -> PendingReviewJob | None:
        job = self.jobs.get(short_id)
        if job is not None:
            return job
        if self.mongo_store:
            doc = self.mongo_store.get_review_job(short_id)
            if doc:
                restored = self._deserialize_job(doc)
                if restored:
                    self.jobs[short_id] = restored
                    return restored
        return None

    def remove(self, short_id: str) -> PendingReviewJob | None:
        job = self.jobs.pop(short_id, None)
        if job and job.prompt_message_id:
            self.awaiting_prompt_msg.pop(job.prompt_message_id, None)
        for ch, tup in list(self.awaiting_chat_latest.items()):
            if tup == ("review", short_id):
                self.awaiting_chat_latest.pop(ch, None)
        for uid, tup in list(self.awaiting_user.items()):
            if tup == ("review", short_id):
                self.awaiting_user.pop(uid, None)
        if self.mongo_store:
            self.mongo_store.delete_review_job(short_id)
        return job

    def set_awaiting_thumb(
        self,
        kind: str,
        target_id: str,
        chat_id: int | str,
        prompt_message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        if kind == "review" and target_id in self.jobs:
            job = self.jobs[target_id]
            if job.prompt_message_id:
                self.awaiting_prompt_msg.pop(job.prompt_message_id, None)
            job.prompt_message_id = prompt_message_id
        if prompt_message_id:
            self.awaiting_prompt_msg[prompt_message_id] = (kind, target_id)
        self.awaiting_chat_latest[str(chat_id)] = (kind, target_id)
        if user_id:
            self.awaiting_user[user_id] = (kind, target_id)

    def clear_awaiting_target(self, kind: str, target_id: str) -> int | None:
        old_prompt_id = None
        if kind == "review" and target_id in self.jobs:
            old_prompt_id = self.jobs[target_id].prompt_message_id
            self.jobs[target_id].prompt_message_id = None
        for pmid, tup in list(self.awaiting_prompt_msg.items()):
            if tup == (kind, target_id):
                if old_prompt_id is None:
                    old_prompt_id = pmid
                self.awaiting_prompt_msg.pop(pmid, None)
        for ch, tup in list(self.awaiting_chat_latest.items()):
            if tup == (kind, target_id):
                self.awaiting_chat_latest.pop(ch, None)
        for uid, tup in list(self.awaiting_user.items()):
            if tup == (kind, target_id):
                self.awaiting_user.pop(uid, None)
        return old_prompt_id

    def resolve_awaiting_target(self, message: Message) -> tuple[str, str] | None:
        reply = getattr(message, "reply_to_message", None)
        if reply and getattr(reply, "id", None) in self.awaiting_prompt_msg:
            return self.awaiting_prompt_msg[reply.id]

        chat_key = str(getattr(getattr(message, "chat", None), "id", ""))
        if chat_key and chat_key in self.awaiting_chat_latest:
            return self.awaiting_chat_latest[chat_key]

        user = getattr(message, "from_user", None)
        if user and getattr(user, "id", None) in self.awaiting_user:
            return self.awaiting_user[user.id]
        return None

    @staticmethod
    def build_caption(job: PendingReviewJob, status_note: str | None = None) -> str:
        langs_txt = ", ".join(job.languages) if job.languages else "Unknown"
        quals_txt = ", ".join(job.qualities) if job.qualities else "N/A"
        sites_txt = ", ".join(job.sites) if job.sites else "N/A"
        frame_txt = "1m30s" if job.fallback_frame_seconds <= 120 else "40m"
        if job.custom_thumb_set:
            thumb_line = "Custom Set ✅"
        elif job.bms_info.get("found"):
            thumb_src = str(job.bms_info.get("source") or "Auto")
            thumb_line = f"Auto ({thumb_src})"
        else:
            thumb_line = f"Auto Video Frame ({frame_txt})"

        req_by = job.req.name or "User"
        if job.req.user_id:
            req_by = f"{req_by} ({job.req.user_id})"

        lines = [
            f"<b>🎬 Request:</b> <code>{html.escape(job.req.query)}</code>",
            f"<b>🆔 Request ID:</b> <code>#{html.escape(job.short_id)}</code>",
            f"<b>👤 Requested By:</b> <code>{html.escape(req_by)}</code>",
            "",
            f"<blockquote><b>🔊 Languages :</b> <code>{html.escape(langs_txt)}</code>",
            f"<b>⚙️ Qualities :</b> <code>{html.escape(quals_txt)}</code> ({len(job.release_slots)} files)",
            f"<b>🌐 Sources   :</b> <code>{html.escape(sites_txt)}</code>",
            f"<b>🖼 Thumbnail :</b> <code>{html.escape(thumb_line)}</code></blockquote>",
        ]
        if job.source_titles:
            title_lines = []
            for site_lbl, post_t in list(job.source_titles.items())[:4]:
                clean_t = str(post_t or "").strip()
                if len(clean_t) > 72:
                    clean_t = clean_t[:69] + "..."
                title_lines.append(f"• <b>{html.escape(str(site_lbl))}:</b> <code>{html.escape(clean_t)}</code>")
            if title_lines:
                lines.append("")
                lines.append("<b>📑 Matched Titles:</b>\n<blockquote>" + "\n".join(title_lines) + "</blockquote>")
        if status_note:
            lines.append(f"\n<b>⏳ Status:</b> <code>{html.escape(status_note)}</code>")
        return "\n".join(lines)[:1024]

    @staticmethod
    def build_keyboard(job: PendingReviewJob) -> InlineKeyboardMarkup:
        thumb_label = "🖼 Thumbnail ✅" if job.custom_thumb_set else "🖼 Set Thumbnail"
        if job.started:
            return InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton(thumb_label, callback_data=f"rev:thumb:{job.short_id}")],
                    [InlineKeyboardButton("⏳ Downloading...", callback_data=f"rev:noop:{job.short_id}")],
                ]
            )
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(thumb_label, callback_data=f"rev:thumb:{job.short_id}")],
                [
                    InlineKeyboardButton("▶️ Start Download", callback_data=f"rev:start:{job.short_id}"),
                    InlineKeyboardButton("❌ Reject", callback_data=f"rev:reject:{job.short_id}"),
                ],
            ]
        )


def prepare_custom_thumbnail(raw_downloaded: Path, thumb_dir: Path, tag_id: str) -> tuple[Path, Path]:
    """Normalize uploaded image into clean raw JPG (<=1920px) + Telegram <=320px thumb JPG."""
    thumb_dir.mkdir(parents=True, exist_ok=True)
    raw_jpg = thumb_dir / f"custom_{tag_id}_raw.jpg"
    tg_thumb = thumb_dir / f"custom_{tag_id}_tg.jpg"

    with Image.open(raw_downloaded) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
        rgb.save(raw_jpg, format="JPEG", quality=92, optimize=True)

    _prepare_telegram_thumb(raw_jpg, tg_thumb)
    return raw_jpg, tg_thumb
