"""
Centralized configuration for the Telegram bot and multi-platform deployment
(Koyeb, Heroku, Render, VPS).
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _parse_bool(val: str | None, default: bool = False) -> bool:
    if val is None:
        return default
    v = val.strip().lower()
    if v in {"1", "true", "yes", "on", "enable", "enabled"}:
        return True
    if v in {"0", "false", "no", "off", "disable", "disabled"}:
        return False
    return default


def _parse_chat_id(raw: str | None) -> int | str | None:
    if not raw:
        return None
    val = raw.strip()
    if not val:
        return None
    if val.lstrip("-").isdigit():
        return int(val)
    return val


def _parse_chat_id_list(raw: str | None) -> list[int | str]:
    if not raw:
        return []
    items = []
    for part in raw.split(","):
        parsed = _parse_chat_id(part)
        if parsed is not None:
            items.append(parsed)
    return items


def _parse_int(raw: str | None, default: int = 0) -> int:
    if not raw:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _parse_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


@dataclass
class BotConfig:
    api_id: int = 0
    api_hash: str = ""
    bot_token: str = ""
    session_name: str = "vegamovies_bot"
    session_string: str | None = None
    in_memory: bool = True

    no_result_channel_ids: list[int | str] = field(default_factory=list)
    file_channel_id: int | str | None = None
    log_channel_id: int | str | None = None
    review_channel_id: int | str | None = None
    new_posts_channel_id: int | str | None = None
    admin_ids: list[int | str] = field(default_factory=list)

    default_city: str = "bengaluru"
    download_dir: Path = Path("downloads")
    thumb_dir: Path = Path("downloads/thumbs")
    workdir: Path = Path("sessions")
    feed_state_file: Path = Path("sessions/feed_seen.json")

    new_posts_poll_interval: int = 300
    feed_initial_post_limit: int = 2
    post_link_command: str = "/dl"
    mongodb_uri: str | None = None
    mongo_db_name: str = "vegamovies_bot"
    duplicate_cache_ttl_seconds: int = 3600

    preferred_qualities: list[str] = field(default_factory=lambda: ["360p", "480p", "720p", "1080p"])
    max_quality: str = "1080p"
    max_telegram_file_mb: int = 2000
    allow_2gb_plus_upload: bool = False
    premium_session_string: str | None = None
    max_premium_file_mb: int = 3950
    premium_client: object | None = field(default=None, repr=False)
    extra_bot_tokens: list[str] = field(default_factory=list)
    extra_session_strings: list[str] = field(default_factory=list)
    upload_clients: list[object] = field(default_factory=list, repr=False)
    premium_clients: list[object] = field(default_factory=list, repr=False)
    premium_session_failed: bool = False
    clients_initialized: bool = False
    process_workers: int = 2
    download_workers: int = 2
    upload_workers: int = 3
    magnet_downloader_cmd: str | None = None
    auto_process_no_results: bool = True
    delete_after_upload: bool = True

    port: int = 8000
    host: str = "0.0.0.0"

    @property
    def is_configured(self) -> bool:
        return bool(self.api_id and self.api_hash and (self.bot_token or self.session_string))

    @property
    def has_live_premium_client(self) -> bool:
        return bool(self.premium_clients or self.premium_client or (self.session_string and not self.bot_token))

    @property
    def has_premium_uploader(self) -> bool:
        if self.clients_initialized:
            return self.has_live_premium_client
        return bool(
            self.has_live_premium_client
            or (self.premium_session_string and not self.premium_session_failed)
        )

    @property
    def effective_max_file_mb(self) -> int:
        if self.allow_2gb_plus_upload and self.has_premium_uploader:
            limit = max(self.max_telegram_file_mb, self.max_premium_file_mb)
            return min(limit, 4000)
        if self.max_telegram_file_mb <= 0:
            return 2000
        return min(self.max_telegram_file_mb, 2000)


def load_config() -> BotConfig:
    download_dir = Path(os.getenv("DOWNLOAD_DIR", "downloads")).resolve()
    thumb_dir = Path(os.getenv("THUMB_DIR", str(download_dir / "thumbs"))).resolve()
    workdir = Path(os.getenv("SESSION_WORKDIR", "sessions")).resolve()

    download_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)

    pref_raw = os.getenv("PREFERRED_QUALITY", "360p,480p,720p,1080p")
    preferred_qualities = [p.strip().lower() for p in pref_raw.split(",") if p.strip()]
    max_quality = (os.getenv("MAX_QUALITY") or "1080p").strip().lower()
    premium_sess = (os.getenv("PREMIUM_SESSION_STRING") or "").strip() or None
    allow_2gb_plus = _parse_bool(os.getenv("ALLOW_2GB_PLUS_UPLOAD"), False)

    feed_state_raw = (os.getenv("FEED_STATE_FILE") or "").strip()
    feed_state_file = Path(feed_state_raw).resolve() if feed_state_raw else (workdir / "feed_seen.json")

    post_cmd = (os.getenv("POST_LINK_COMMAND") or "/dl").strip() or "/dl"
    if not post_cmd.startswith("/"):
        post_cmd = f"/{post_cmd}"

    return BotConfig(
        api_id=_parse_int(os.getenv("API_ID"), 0),
        api_hash=(os.getenv("API_HASH") or "").strip(),
        bot_token=(os.getenv("BOT_TOKEN") or "").strip(),
        session_name=(os.getenv("SESSION_NAME") or "vegamovies_bot").strip(),
        session_string=(os.getenv("SESSION_STRING") or "").strip() or None,
        in_memory=_parse_bool(os.getenv("IN_MEMORY_SESSION"), True),
        no_result_channel_ids=_parse_chat_id_list(os.getenv("NO_RESULT_CHANNEL_ID")),
        file_channel_id=_parse_chat_id(os.getenv("FILE_CHANNEL_ID")),
        log_channel_id=_parse_chat_id(os.getenv("LOG_CHANNEL_ID")),
        review_channel_id=_parse_chat_id(os.getenv("REQUEST_REVIEW_CHANNEL_ID") or os.getenv("REVIEW_CHANNEL_ID")),
        new_posts_channel_id=_parse_chat_id(os.getenv("NEW_POSTS_CHANNEL_ID") or os.getenv("UPDATES_CHANNEL_ID")),
        admin_ids=_parse_chat_id_list(os.getenv("ADMIN_IDS")),
        default_city=(os.getenv("DEFAULT_CITY") or "bengaluru").strip(),
        download_dir=download_dir,
        thumb_dir=thumb_dir,
        workdir=workdir,
        feed_state_file=feed_state_file,
        new_posts_poll_interval=max(60, _parse_int(os.getenv("NEW_POSTS_POLL_INTERVAL"), 300)),
        feed_initial_post_limit=max(0, _parse_int(os.getenv("FEED_INITIAL_POST_LIMIT"), 2)),
        post_link_command=post_cmd,
        mongodb_uri=(os.getenv("MONGODB_URI") or os.getenv("MONGO_URI") or os.getenv("DATABASE_URL") or "").strip() or None,
        mongo_db_name=(os.getenv("MONGO_DB_NAME") or "vegamovies_bot").strip() or "vegamovies_bot",
        duplicate_cache_ttl_seconds=max(60, _parse_int(os.getenv("DUPLICATE_CACHE_TTL_SECONDS"), 3600)),
        preferred_qualities=preferred_qualities,
        max_quality=max_quality,
        max_telegram_file_mb=_parse_int(os.getenv("MAX_TELEGRAM_FILE_MB"), 2000),
        allow_2gb_plus_upload=allow_2gb_plus,
        premium_session_string=premium_sess,
        max_premium_file_mb=_parse_int(os.getenv("MAX_PREMIUM_FILE_MB"), 3950),
        extra_bot_tokens=_parse_str_list(os.getenv("EXTRA_BOT_TOKENS")),
        extra_session_strings=_parse_str_list(os.getenv("EXTRA_SESSION_STRINGS")),
        process_workers=max(1, _parse_int(os.getenv("PROCESS_WORKERS"), 2)),
        download_workers=max(1, _parse_int(os.getenv("DOWNLOAD_WORKERS"), 2)),
        upload_workers=max(1, _parse_int(os.getenv("UPLOAD_WORKERS"), 3)),
        magnet_downloader_cmd=(os.getenv("MAGNET_DOWNLOADER_CMD") or "").strip() or None,
        auto_process_no_results=_parse_bool(os.getenv("AUTO_PROCESS_NO_RESULTS"), True),
        delete_after_upload=_parse_bool(os.getenv("DELETE_AFTER_UPLOAD"), True),
        port=_parse_int(os.getenv("PORT"), 8000),
        host=(os.getenv("HOST") or "0.0.0.0").strip(),
    )
