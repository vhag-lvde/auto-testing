"""
Parser for #NoResults messages posted in the No Result Telegram channel.

Example input:
    #NoResults

    Iᴅ : 8213761061
    Nᴀᴍᴇ : Ali

    Mᴇꜱꜱᴀɢᴇ : John Doe
"""

import re
import unicodedata
from dataclasses import dataclass

# Map stylized Unicode small-caps letters commonly used in Telegram bots to ASCII
_SMALL_CAPS_MAP = str.maketrans({
    "ᴀ": "A", "ʙ": "B", "ᴄ": "C", "ᴅ": "D", "ᴇ": "E", "ꜰ": "F",
    "ɢ": "G", "ʜ": "H", "ɪ": "I", "ᴊ": "J", "ᴋ": "K", "ʟ": "L",
    "ᴍ": "M", "ɴ": "N", "ᴏ": "O", "ᴘ": "P", "ǫ": "Q", "ʀ": "R",
    "ꜱ": "S", "ᴛ": "T", "ᴜ": "U", "ᴠ": "V", "ᴡ": "W", "x": "X",
    "ʏ": "Y", "ᴢ": "Z",
})

_NO_RESULT_TAG_RE = re.compile(r"#\s*no[\s_-]*results?\b", re.IGNORECASE)
_ID_RE = re.compile(r"(?:^|\n)\s*id\s*[:\-]\s*(.+)", re.IGNORECASE)
_NAME_RE = re.compile(r"(?:^|\n)\s*name\s*[:\-]\s*(.+)", re.IGNORECASE)
_MSG_RE = re.compile(r"(?:^|\n)\s*(?:message|msg|query|movie)\s*[:\-]\s*(.+)", re.IGNORECASE)


@dataclass
class NoResultRequest:
    query: str
    user_id: str | None = None
    name: str | None = None
    raw_text: str = ""


def normalize_stylized_text(text: str) -> str:
    """Normalize NFKC + Unicode small-caps characters to readable ASCII."""
    if not text:
        return ""
    return unicodedata.normalize("NFKC", text).translate(_SMALL_CAPS_MAP)


def is_no_result_message(text: str | None) -> bool:
    if not text:
        return False
    normalized = normalize_stylized_text(text)
    return bool(_NO_RESULT_TAG_RE.search(normalized))


def parse_no_result_message(text: str | None) -> NoResultRequest | None:
    """
    Extract requester ID, Name, and movie Message/query from a #NoResults post.
    Returns None if the message is not a valid #NoResults post or has no query.
    """
    if not is_no_result_message(text):
        return None

    raw = text or ""
    normalized = normalize_stylized_text(raw)

    id_match = _ID_RE.search(normalized)
    name_match = _NAME_RE.search(normalized)
    msg_match = _MSG_RE.search(normalized)

    user_id = id_match.group(1).strip() if id_match else None
    name = name_match.group(1).strip() if name_match else None

    query = ""
    if msg_match:
        # Capture from the Message line onward in case the query spans multiple words/lines
        query = msg_match.group(1).strip()
    else:
        # Fallback: take non-empty lines after stripping #NoResults, ID, Name
        lines = []
        for line in normalized.splitlines():
            s = line.strip()
            if not s or _NO_RESULT_TAG_RE.search(s):
                continue
            if re.match(r"^(?:id|name)\s*[:\-]", s, re.IGNORECASE):
                continue
            lines.append(s)
        query = " ".join(lines).strip()

    if not query:
        return None

    return NoResultRequest(
        query=query,
        user_id=user_id,
        name=name,
        raw_text=raw,
    )
