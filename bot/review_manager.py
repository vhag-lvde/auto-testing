"""
Interactive Review Channel & Custom Thumbnail Manager
=====================================================
When `REQUEST_REVIEW_CHANNEL_ID` is configured:
1. `#NoResults` requests are pre-scanned across all sites (languages, qualities, auto BMS/OTT poster).
2. A review post is created in `REQUEST_REVIEW_CHANNEL_ID` with 3 inline buttons:
   - `🖼 Set Thumbnail` (turns into `🖼 Thumbnail ✅` once custom image is set)
   - `▶️ Start Download`
   - `❌ Reject`
3. Clicking `Set Thumbnail` prompts for an image (`Request ID #... ke liye thumbnail send karo`),
   applies it, deletes the prompt message, updates the card's media + `✅` button.
4. Clicking `Start Download` runs the multi-worker download/upload queue using that thumbnail
   and deletes the review card message once all files finish uploading.
"""

from dataclasses import dataclass, field
import html
import logging
from pathlib import Path
import time

from cbgram.enums import ParseMode
from cbgram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Message
from PIL import Image, ImageDraw

from bot.media import _prepare_telegram_thumb
from bot.parser import NoResultRequest

logger = logging.getLogger("vegamovies.review")


def create_placeholder_poster(title: str, dest_path: Path) -> Path:
    """Create a crisp 1280x720 dark landscape banner when auto poster search finds nothing."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (1280, 720), (18, 22, 32))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 1240, 680], outline=(68, 84, 120), width=4)
    label = f"REQUEST: {(title or 'Unknown').strip()[:48]}"
    sub = "No Auto Thumbnail Found - Click 'Set Thumbnail' to upload"
    draw.text((80, 310), label, fill=(235, 240, 250))
    draw.text((80, 370), sub, fill=(160, 175, 200))
    img.save(dest_path, format="JPEG", quality=85)
    return dest_path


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
    thumb_path: Path | None = None
    raw_image_path: Path | None = None
    review_message_id: int | None = None
    prompt_message_id: int | None = None
    custom_thumb_set: bool = False
    started: bool = False
    created_at: float = field(default_factory=time.time)


class ReviewRequestManager:
    """Tracks pending review cards and awaiting custom-thumbnail prompts."""

    def __init__(self):
        self.jobs: dict[str, PendingReviewJob] = {}
        self.awaiting_prompt_msg_to_id: dict[int, str] = {}
        self.awaiting_channel_latest_id: str | None = None
        self.awaiting_user_to_id: dict[int, str] = {}

    def generate_short_id(self, seed: int | None = None) -> str:
        base = seed if seed else int(time.time() * 1000) % 1000000
        candidate = f"AF{base}"
        suffix = 1
        while candidate in self.jobs:
            candidate = f"AF{base}_{suffix}"
            suffix += 1
        return candidate

    def register(self, job: PendingReviewJob) -> None:
        self.jobs[job.short_id] = job

    def get(self, short_id: str) -> PendingReviewJob | None:
        return self.jobs.get(short_id)

    def remove(self, short_id: str) -> PendingReviewJob | None:
        job = self.jobs.pop(short_id, None)
        if job and job.prompt_message_id:
            self.awaiting_prompt_msg_to_id.pop(job.prompt_message_id, None)
        if self.awaiting_channel_latest_id == short_id:
            self.awaiting_channel_latest_id = None
        for uid, sid in list(self.awaiting_user_to_id.items()):
            if sid == short_id:
                self.awaiting_user_to_id.pop(uid, None)
        return job

    def set_awaiting_thumb(
        self,
        short_id: str,
        prompt_message_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        job = self.jobs.get(short_id)
        if not job:
            return
        if job.prompt_message_id:
            self.awaiting_prompt_msg_to_id.pop(job.prompt_message_id, None)
        job.prompt_message_id = prompt_message_id
        if prompt_message_id:
            self.awaiting_prompt_msg_to_id[prompt_message_id] = short_id
        self.awaiting_channel_latest_id = short_id
        if user_id:
            self.awaiting_user_to_id[user_id] = short_id

    def resolve_awaiting_job_for_message(self, message: Message, is_review_chat: bool) -> PendingReviewJob | None:
        reply = getattr(message, "reply_to_message", None)
        if reply and getattr(reply, "id", None) in self.awaiting_prompt_msg_to_id:
            sid = self.awaiting_prompt_msg_to_id[reply.id]
            return self.jobs.get(sid)

        if is_review_chat and self.awaiting_channel_latest_id:
            return self.jobs.get(self.awaiting_channel_latest_id)

        user = getattr(message, "from_user", None)
        if user and getattr(user, "id", None) in self.awaiting_user_to_id:
            sid = self.awaiting_user_to_id[user.id]
            return self.jobs.get(sid)

        return None

    def clear_awaiting_for_job(self, short_id: str) -> int | None:
        job = self.jobs.get(short_id)
        old_prompt_id = job.prompt_message_id if job else None
        if job:
            job.prompt_message_id = None
        if old_prompt_id:
            self.awaiting_prompt_msg_to_id.pop(old_prompt_id, None)
        if self.awaiting_channel_latest_id == short_id:
            self.awaiting_channel_latest_id = None
        for uid, sid in list(self.awaiting_user_to_id.items()):
            if sid == short_id:
                self.awaiting_user_to_id.pop(uid, None)
        return old_prompt_id

    @staticmethod
    def build_caption(job: PendingReviewJob, status_note: str | None = None) -> str:
        langs_txt = ", ".join(job.languages) if job.languages else "Unknown"
        quals_txt = ", ".join(job.qualities) if job.qualities else "N/A"
        sites_txt = ", ".join(job.sites) if job.sites else "N/A"
        if job.custom_thumb_set:
            thumb_line = "Custom Set ✅"
        elif job.bms_info.get("found"):
            thumb_src = str(job.bms_info.get("source") or "Auto")
            thumb_line = f"Auto ({thumb_src})"
        else:
            thumb_line = "Not Found ❌"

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


def prepare_custom_thumbnail(raw_downloaded: Path, thumb_dir: Path, short_id: str) -> tuple[Path, Path]:
    """Normalize uploaded image into clean raw JPG + Telegram-compliant <=320px thumb JPG."""
    thumb_dir.mkdir(parents=True, exist_ok=True)
    raw_jpg = thumb_dir / f"custom_{short_id}_raw.jpg"
    tg_thumb = thumb_dir / f"custom_{short_id}_tg.jpg"

    with Image.open(raw_downloaded) as img:
        rgb = img.convert("RGB")
        rgb.save(raw_jpg, format="JPEG", quality=92)

    _prepare_telegram_thumb(raw_jpg, tg_thumb)
    return raw_jpg, tg_thumb
