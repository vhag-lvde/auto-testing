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
    return val.strip().lower() in {"1", "true", "yes", "on"}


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
    admin_ids: list[int | str] = field(default_factory=list)

    default_city: str = "bengaluru"
    download_dir: Path = Path("downloads")
    thumb_dir: Path = Path("downloads/thumbs")
    workdir: Path = Path("sessions")

    preferred_qualities: list[str] = field(default_factory=lambda: ["1080p", "720p", "480p", "2160p", "4k"])
    max_telegram_file_mb: int = 2000
    magnet_downloader_cmd: str | None = None
    auto_process_no_results: bool = True
    delete_after_upload: bool = True

    port: int = 8000
    host: str = "0.0.0.0"

    @property
    def is_configured(self) -> bool:
        return bool(self.api_id and self.api_hash and (self.bot_token or self.session_string))


def load_config() -> BotConfig:
    download_dir = Path(os.getenv("DOWNLOAD_DIR", "downloads")).resolve()
    thumb_dir = Path(os.getenv("THUMB_DIR", str(download_dir / "thumbs"))).resolve()
    workdir = Path(os.getenv("SESSION_WORKDIR", "sessions")).resolve()

    download_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)

    pref_raw = os.getenv("PREFERRED_QUALITY", "1080p,720p,480p,2160p,4k")
    preferred_qualities = [p.strip().lower() for p in pref_raw.split(",") if p.strip()]

    return BotConfig(
        api_id=_parse_int(os.getenv("API_ID"), 0),
        api_hash=(os.getenv("API_HASH") or "").strip(),
        bot_token=(os.getenv("BOT_TOKEN") or "").strip(),
        session_name=(os.getenv("SESSION_NAME") or "vegamovies_bot").strip(),
        session_string=(os.getenv("SESSION_STRING") or "").strip() or None,
        in_memory=_parse_bool(os.getenv("IN_MEMORY_SESSION"), True),
        no_result_channel_ids=_parse_chat_id_list(os.getenv("NO_RESULT_CHANNEL_ID")),
        file_channel_id=_parse_chat_id(os.getenv("FILE_CHANNEL_ID")),
        admin_ids=_parse_chat_id_list(os.getenv("ADMIN_IDS")),
        default_city=(os.getenv("DEFAULT_CITY") or "bengaluru").strip(),
        download_dir=download_dir,
        thumb_dir=thumb_dir,
        workdir=workdir,
        preferred_qualities=preferred_qualities,
        max_telegram_file_mb=_parse_int(os.getenv("MAX_TELEGRAM_FILE_MB"), 2000),
        magnet_downloader_cmd=(os.getenv("MAGNET_DOWNLOADER_CMD") or "").strip() or None,
        auto_process_no_results=_parse_bool(os.getenv("AUTO_PROCESS_NO_RESULTS"), True),
        delete_after_upload=_parse_bool(os.getenv("DELETE_AFTER_UPLOAD"), True),
        port=_parse_int(os.getenv("PORT"), 8000),
        host=(os.getenv("HOST") or "0.0.0.0").strip(),
    )
