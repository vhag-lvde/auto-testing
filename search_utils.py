"""
Shared Search Query Normalization & Fuzzy Ranking Utilities
===========================================================
Improves search accuracy, sequel/language precision, and typo tolerance
across 1TamilMV, CineVood, VegaMovies, and HDHub4u.
"""

from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
import re

_STOPWORDS = {
    "the", "a", "an", "of", "in", "on", "to", "for", "and", "or",
    "movie", "movies", "full", "download", "free", "hd", "watch", "online",
    "hindi", "english", "tamil", "telugu", "malayalam", "kannada", "punjabi",
    "bengali", "marathi", "dubbed", "dual", "audio", "web", "series", "season", "episode",
}

_LANG_TOKENS = (
    "hindi", "english", "tamil", "telugu", "malayalam", "kannada",
    "punjabi", "bengali", "marathi", "dual audio",
)

_RELEASE_NOISE_RE = re.compile(
    r"\b(?:download|full\s+movie|watch\s+online|dual\s+audio|multi\s+audio|"
    r"hindi\s+dubbed|hindi|english|tamil|telugu|malayalam|kannada|punjabi|bengali|marathi|"
    r"web-dl|webdl|webrip|hdrip|bluray|brrip|hdcam|hdtc|dvdrip|camrip|"
    r"480p|720p|1080p|2160p|4k|ds4k|hq|x264|x265|hevc|10bit|esub|esubs|msubs|"
    r"dd\+?\d\.\d|aac|nf|amzn|primevideo|sonyliv|hotstar|jiocinema)\b",
    re.IGNORECASE,
)


def normalize_text(text: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_movie_title(title: str | None) -> str:
    txt = title or ""
    txt = re.sub(r"\[[^\]]*\]", " ", txt)
    txt = re.sub(r"\([^)]*\)", " ", txt)
    txt = _RELEASE_NOISE_RE.sub(" ", txt)
    return normalize_text(txt)


_SEASON_NUM_RE = re.compile(r"\b(?:season|s)\s*0*(\d{1,2})\b", re.IGNORECASE)
_EPISODE_NUM_RE = re.compile(r"\b(?:episode|ep)\s*0*(\d{1,3})\b", re.IGNORECASE)


def extract_season_numbers(text: str | None) -> set[int]:
    return {int(m) for m in _SEASON_NUM_RE.findall(text or "")}


_EP_RANGE_RE = re.compile(r"\b(?:episode|ep|e)\s*0*\d{1,3}\s*(?:-|to|–|&)\s*0*\d{1,3}\b", re.IGNORECASE)


def extract_episode_number(text: str | None) -> int | None:
    txt = text or ""
    if _EP_RANGE_RE.search(txt):
        # Multi-episode season packs like 'Episode 1-9' belong to slot ep_num=0, not Episode 1
        return None
    m = _EPISODE_NUM_RE.search(txt)
    if m:
        return int(m.group(1))
    m2 = re.search(r"\bs\d{1,2}\s*e0*(\d{1,3})\b", txt, re.IGNORECASE)
    return int(m2.group(1)) if m2 else None


def has_season_mismatch(query: str, title: str) -> bool:
    """Return True when query asks for a specific Season N (e.g. 'season 1') and title is for a different Season M."""
    q_seasons = extract_season_numbers(query)
    if not q_seasons:
        return False
    t_seasons = extract_season_numbers(title)
    if not t_seasons:
        return False
    return not q_seasons.intersection(t_seasons)


def extract_query_languages(query: str | None) -> list[str]:
    q_low = (query or "").lower()
    return [lang for lang in _LANG_TOKENS if re.search(rf"\b{re.escape(lang)}\b", q_low)]


def _match_token(qt: str, t_tokens: list[str]) -> float:
    if qt in t_tokens:
        return 1.0
    best = 0.0
    for tt in t_tokens:
        if (
            len(qt) >= 4
            and len(tt) >= 4
            and abs(len(qt) - len(tt)) <= 2
            and (tt.startswith(qt) or qt.startswith(tt))
        ):
            best = max(best, 0.9)
        ratio = SequenceMatcher(None, qt, tt).ratio()
        if ratio > best:
            best = ratio
    return best


def score_title_match(query: str, title: str) -> float:
    """
    Compute relevance score between user `query` and post `title`.
    Returns 0.0 when core alphabetical movie keywords fail to match
    (preventing unrelated results matching only on sequel digits or 'hindi').
    """
    q_norm = normalize_text(query)
    q_core = clean_movie_title(query) or q_norm
    t_norm = normalize_text(title)
    t_clean = clean_movie_title(title) or t_norm
    if not q_core or not t_norm:
        return 0.0

    q_tokens = [tok for tok in q_core.split() if tok]
    t_tokens = [tok for tok in t_clean.split() if tok]
    if not q_tokens or not t_tokens:
        return 0.0

    core_alpha = [
        tok for tok in q_tokens
        if tok not in _STOPWORDS and any(c.isalpha() for c in tok) and len(tok) >= 3
    ]
    if not core_alpha:
        core_alpha = [tok for tok in q_tokens if tok not in _STOPWORDS] or q_tokens

    # Every core alphabetical movie word group must have real overlap
    core_matched = 0
    for tok in core_alpha:
        if _match_token(tok, t_tokens) >= 0.82:
            core_matched += 1

    if core_matched == 0:
        return 0.0
    if len(core_alpha) == 2 and core_matched < 2:
        return 0.0
    if len(core_alpha) >= 3 and (core_matched / len(core_alpha)) < 0.66:
        return 0.0

    # Sequel / part number guard (ignore 4-digit years): if user asked for part "2",
    # reject titles that do not contain that sequel number
    if has_season_mismatch(query, title):
        return 0.0

    sequel_digits = [tok for tok in q_tokens if tok.isdigit() and len(tok) <= 2]
    for dig in sequel_digits:
        if dig not in t_tokens and dig not in t_norm.split():
            return 0.0

    score = 0.0
    if q_core == t_clean or q_core == t_norm:
        score += 200.0
    elif re.search(rf"\b{re.escape(q_core)}\b", t_clean):
        score += 135.0
    elif q_core in t_clean or q_core in t_norm:
        score += 95.0

    matched = 0
    for qt in q_tokens:
        ratio = _match_token(qt, t_tokens)
        if qt in t_tokens:
            matched += 1
            score += 22.0 if qt not in _STOPWORDS else 8.0
        elif ratio >= 0.72:
            matched += 1
            score += 18.0 * ratio

    coverage = matched / len(q_tokens)
    score += 35.0 * coverage

    seq_ratio = SequenceMatcher(None, q_core, t_clean[: max(len(q_core) + 12, 32)]).ratio()
    score += 25.0 * seq_ratio

    # Penalize trailer/teaser posts unless explicitly requested
    q_low = (query or "").lower()
    t_low = (title or "").lower()
    if any(w in t_low for w in ("trailer", "teaser", "promo")) and not any(
        w in q_low for w in ("trailer", "teaser", "promo")
    ):
        score -= 35.0

    # Language preference bonus / mismatch penalty
    req_langs = extract_query_languages(query)
    if req_langs:
        if any(re.search(rf"\b{re.escape(lang)}\b", t_low) for lang in req_langs):
            score += 25.0
        else:
            score -= 15.0

    return round(max(0.0, score), 2)


def rank_search_results(
    query: str,
    results: list[dict],
    min_score: float = 25.0,
) -> list[dict]:
    """Sort search results by title relevance score and drop unrelated matches (< min_score)."""
    if not results:
        return []
    scored = []
    for idx, item in enumerate(results):
        sc = score_title_match(query, item.get("title") or "")
        if sc >= min_score:
            scored.append((sc, -idx, item))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored]


def build_fallback_queries(query: str) -> list[str]:
    """
    Generate ordered fallback search terms when an exact query yields 0 results.
    """
    raw = (query or "").strip()
    if not raw:
        return []

    candidates: list[str] = []

    def _add(q: str):
        q = re.sub(r"\s+", " ", (q or "")).strip()
        if q and q.lower() != raw.lower() and q.lower() not in {c.lower() for c in candidates}:
            candidates.append(q)

    # 1. Noise-free core title FIRST (e.g. "jailer 2 hindi" -> "jailer 2")
    core = clean_movie_title(raw)
    _add(core)

    # 2. Punctuation cleanup (e.g. "O.M" -> "O M" / "OM")
    norm = normalize_text(raw)
    _add(norm)
    if "." in raw or "-" in raw or ":" in raw:
        _add(re.sub(r"[.\-:_]+", "", raw))

    # 3. Longest distinctive words (>= 4 chars) for partial typo tolerance
    words = sorted(
        {w for w in (core or norm).split() if len(w) >= 4 and w not in _STOPWORDS},
        key=len,
        reverse=True,
    )
    for w in words[:2]:
        _add(w)
        if len(w) >= 6:
            _add(w[-5:])

    return candidates[:4]


_CANONICAL_LANG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Hindi", re.compile(r"\b(?:hindi|hin)\b", re.IGNORECASE)),
    ("Tamil", re.compile(r"\b(?:tamil|tam)\b", re.IGNORECASE)),
    ("Telugu", re.compile(r"\b(?:telugu|tel)\b", re.IGNORECASE)),
    ("Malayalam", re.compile(r"\b(?:malayalam|mal)\b", re.IGNORECASE)),
    ("Kannada", re.compile(r"\b(?:kannada|kan)\b", re.IGNORECASE)),
    ("English", re.compile(r"\b(?:english|eng)\b", re.IGNORECASE)),
    ("Punjabi", re.compile(r"\b(?:punjabi|pun)\b", re.IGNORECASE)),
    ("Bengali", re.compile(r"\b(?:bengali|ben)\b", re.IGNORECASE)),
    ("Marathi", re.compile(r"\b(?:marathi|mar)\b", re.IGNORECASE)),
    ("Korean", re.compile(r"\b(?:korean|kor)\b", re.IGNORECASE)),
    ("Japanese", re.compile(r"\b(?:japanese|jap)\b", re.IGNORECASE)),
    ("Chinese", re.compile(r"\b(?:chinese|chi)\b", re.IGNORECASE)),
    ("Urdu", re.compile(r"\burdu\b", re.IGNORECASE)),
]


def extract_languages_from_text(text: str | None) -> list[str]:
    """Extract canonical language names (handling abbreviations like Tam/Tel/Hin/Eng)."""
    if not text:
        return []
    found: list[str] = []
    # Normalize dot/dash separators so `Hindi.English` or `Hindi-Tamil` still splits cleanly
    cleaned = re.sub(r"[._+|/\\-]+", " ", text)
    for canonical, pat in _CANONICAL_LANG_PATTERNS:
        if pat.search(cleaned) and canonical not in found:
            found.append(canonical)
    if not found and re.search(r"\bdual\s+audio\b", cleaned, re.IGNORECASE):
        found.append("Dual Audio")
    return found


def detect_source_quality(text: str | None) -> tuple[int, str]:
    """
    Return `(tier_score, label)` ranking release source quality from highest to lowest:
    BluRay/BDRip (70) > WEB-DL (60) > WEBRip (50) > HDRip (40) > DVDRip (30) > HDTC/TS/PreDVD (20) > CAMRip (10).
    """
    t = (text or "").lower()
    if re.search(r"\b(?:bluray|blu-ray|bdrip|brrip|remux)\b", t):
        return (70, "BDRip" if "bdrip" in t else "BluRay")
    if re.search(r"\b(?:true\s*web-?dl|web-?dl)\b", t):
        return (60, "WEB-DL")
    if re.search(r"\bweb-?rip\b", t):
        return (50, "WEBRip")
    if re.search(r"\bhd-?rip\b", t):
        return (40, "HDRip")
    if re.search(r"\bdvd-?rip\b", t):
        return (30, "DVDRip")
    if re.search(r"\b(?:hq-?hdtc|hdtc|telecine|tc)\b", t):
        return (22, "HDTC")
    if re.search(r"\b(?:hdts|telesync|ts)\b", t):
        return (20, "HDTS")
    if re.search(r"\b(?:predvd|dvdscr|screener)\b", t):
        return (18, "PreDVD")
    if re.search(r"\b(?:hdcam|camrip|cam)\b", t):
        return (10, "CAMRip")
    return (35, "")


def detect_resolution_info(text: str | None) -> tuple[int, str]:
    """
    Return `(order_rank, label)` ordered low -> high:
    360p (1) -> 480p (2) -> 720p (3) -> 1080p (4) -> 2K/1440p (5) -> 4K/2160p (6).
    """
    t = (text or "").lower()
    if re.search(r"\b360p\b", t):
        return (1, "360p")
    if re.search(r"\b480p\b", t):
        return (2, "480p")
    if re.search(r"\b720p\b", t):
        return (3, "720p")
    if re.search(r"\b1080p\b", t):
        return (4, "1080p")
    if re.search(r"\b(?:1440p|2k)\b", t):
        return (5, "2K")
    if re.search(r"\b(?:2160p|4k|uhd)\b", t):
        return (6, "4K")
    return (3, "HD")


def infer_resolution_info(
    text: str | None,
    est_mb: float | None = None,
    is_episode: bool = False,
) -> tuple[int, str]:
    """
    Detect resolution `(order_rank, label)` and split untagged movie releases
    (like `1TamilMV` `700MB` / `400MB` / `250MB` x264) into `480p` / `360p` slots by size:
    - `<= 450 MB` -> `(1, "360p")`
    - `<= 850 MB` -> `(2, "480p")`
    """
    rank, label = detect_resolution_info(text)
    if label == "HD" and est_mb is not None and not is_episode:
        if est_mb <= 450:
            return (1, "360p")
        if est_mb <= 850:
            return (2, "480p")
    return (rank, label)


def max_quality_to_rank(max_quality: str | None) -> int:
    q = (max_quality or "1080p").strip().lower()
    if q in {"360p", "360"}:
        return 1
    if q in {"480p", "480"}:
        return 2
    if q in {"720p", "720"}:
        return 3
    if q in {"2k", "1440p", "1440"}:
        return 5
    if q in {"4k", "2160p", "2160", "uhd"}:
        return 6
    return 4


def has_unrequested_sequel(query: str, title: str) -> bool:
    """Return True if candidate title adds an explicit sequel number (e.g. '2') not in `query`."""
    q_nums = {tok for tok in normalize_text(clean_movie_title(query) or query).split() if tok.isdigit() and 1 < int(tok) <= 20}
    t_nums = {tok for tok in normalize_text(clean_movie_title(title) or title).split() if tok.isdigit() and 1 < int(tok) <= 20}
    return bool(t_nums - q_nums)


_SITE_WATERMARK_RE = re.compile(
    r"(?:^|[\s._\-\[\(]+)(?:"
    r"(?:www\.)?1?tamilmv(?:\.[a-z0-9]+)*|"
    r"1?vegamovie[sz]?(?:\.(?:tw|tv|to|cv|nl|lease|in|com|org|net)|[\s._-]*tv)?|"
    r"hdhub4u(?:\.[a-z0-9]+)*|"
    r"cinevood(?:\.[a-z0-9]+)*|"
    r"nexdrive(?:\.[a-z0-9]+)*|"
    r"mobilejsr(?:\.[a-z0-9]+)*|"
    r"katmoviehd(?:\.[a-z0-9]+)*|"
    r"moviesmod(?:\.[a-z0-9]+)*|"
    r"filmyzilla(?:\.[a-z0-9]+)*|"
    r"skymovieshd(?:\.[a-z0-9]+)*|"
    r"mkvcinemas(?:\.[a-z0-9]+)*|"
    r"ssrmovies(?:\.[a-z0-9]+)*"
    r")(?=$|[\s._\-\]\)]+)",
    re.IGNORECASE,
)


def format_clean_release_name(
    raw_name: str | None,
    fallback_langs: list[str] | None = None,
) -> str:
    """
    Produce a clean Telegram-friendly filename without site branding (`VegaMoviez.TV`,
    `1TamilMV`, etc.), convert dot-separated words into spaces, format `(YYYY)`, and
    inject missing language names (replacing vague `DUAL` tags when actual languages are known).
    """
    text = (raw_name or "").strip()
    if not text:
        return "Movie.mkv"

    text = re.sub(r"\.torrent$", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^\[\s*af\s*\]\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^\s*(?:www\.)?1tamilmv\.[a-z0-9]+\s*[-–|:]\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\s*download\s+", "", text, flags=re.IGNORECASE)

    # Separate file extension if present
    ext = ""
    m_ext = re.search(r"(\.(?:mkv|mp4|avi|mov|webm|m4v|ts|zip|rar|7z))$", text, re.IGNORECASE)
    if m_ext:
        ext = m_ext.group(1).lower()
        stem = text[: m_ext.start()]
    else:
        stem = text

    # Strip site domains / watermarks
    stem = _SITE_WATERMARK_RE.sub(" ", stem)
    stem = re.sub(r"\[\s*\]|\(\s*\)", " ", stem)

    # Protect codecs (`H.264`, `H.265`) ONLY if dot was originally present, and short audio/size decimals (`5.1`, `2.0`, `1.6GB`)
    # without matching `2026.480p` (where 2026 is a 4-digit year)
    stem = re.sub(r"\b([Hx])\.(26[45])\b", r"\1_DOT_\2", stem, flags=re.IGNORECASE)
    stem = re.sub(r"(?<!\d)(\d{1,2})\.(\d)(?!\d)", r"\1_DOT_\2", stem)
    stem = stem.replace(".", " ").replace("_", " ")
    stem = stem.replace(" DOT ", ".")
    stem = stem.replace("_DOT_", ".")

    # Normalize hyphens used as site/group separators when spaces exist around them
    stem = re.sub(r"\s*[-–]+\s*$", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" -–|_.")

    # Format bare release year ` 2026 ` -> ` (2026) ` (skip if already parenthesized)
    stem = re.sub(r"(?<!\()\b((?:19|20)\d{2})\b(?!\))", r"(\1)", stem)

    # Inject language right after `(YYYY)` if filename lacks explicit language (removing vague DUAL/MULTI tag)
    clean_fallback = [l for l in (fallback_langs or []) if l and l != "Dual Audio"]
    existing_langs = [l for l in extract_languages_from_text(stem) if l != "Dual Audio"]
    if not existing_langs and clean_fallback:
        lang_tag = " + ".join(clean_fallback[:3])
        stem = re.sub(r"\b(?:DUAL|MULTI)(?:\s+AUDIO)?\b", "", stem, flags=re.IGNORECASE)
        stem = re.sub(r"\s+", " ", stem).strip()
        if re.search(r"\(\d{4}\)", stem):
            stem = re.sub(r"(\(\d{4}\))", rf"\1 {lang_tag}", stem, count=1)
        elif re.search(r"\b(?:360p|480p|720p|1080p|2K|4K|WEB-?DL|WEBRip|HDRip|HDTC|HDTS|BluRay|BDRip|DVDRip|CAMRip)\b", stem, re.IGNORECASE):
            stem = re.sub(
                r"(\b(?:360p|480p|720p|1080p|2K|4K|WEB-?DL|WEBRip|HDRip|HDTC|HDTS|BluRay|BDRip|DVDRip|CAMRip)\b)",
                rf"{lang_tag} \1",
                stem,
                count=1,
                flags=re.IGNORECASE,
            )
        else:
            stem = f"{stem} {lang_tag}"

    stem = re.sub(r"\s+", " ", stem).strip(" -–|_.")
    return f"{stem}{ext}"


def format_af_release_name(
    raw_name: str | None,
    fallback_langs: list[str] | None = None,
) -> str:
    """
    Strip site branding, fix dots/language, and prefix with `[ AF ] `.
    """
    clean = format_clean_release_name(raw_name, fallback_langs=fallback_langs)
    return f"[ AF ] {clean}"


def estimate_size_mb(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|GiB|MB|MiB)\b", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("g"):
        return val * 1024.0
    return val


def collect_multi_match_links(
    query: str,
    matches: list[dict],
    extract_fn,
    max_matches: int = 1,
) -> tuple[str | None, list[dict]]:
    """
    Concurrently extract links/qualities from up to `max_matches` top matching posts
    for `query`, skipping unrequested sequels when primary matches exist.
    Each extracted item is tagged with `post_title` and `post_url`.
    """
    if not matches:
        return None, []

    primary = [m for m in matches if not has_unrequested_sequel(query, m.get("title") or "")]
    pool = primary or matches
    selected = [m for m in pool[: max(1, max_matches)] if m.get("url")]
    if not selected:
        return (pool[0].get("title") if pool else None), []

    def _run_one(match_item: dict):
        try:
            post_title, items = extract_fn(match_item["url"])
            title_final = post_title or match_item.get("title") or ""
            tagged = []
            for it in items or []:
                copy = dict(it)
                copy.setdefault("post_title", title_final)
                copy.setdefault("post_url", match_item["url"])
                tagged.append(copy)
            return title_final, tagged
        except Exception:
            return match_item.get("title") or "", []

    if len(selected) == 1:
        t0, l0 = _run_one(selected[0])
        return t0, l0

    all_items: list[dict] = []
    top_title: str | None = None
    with ThreadPoolExecutor(max_workers=min(4, len(selected))) as ex:
        results = list(ex.map(_run_one, selected))

    for idx, (pt, items) in enumerate(results):
        if idx == 0 and pt:
            top_title = pt
        all_items.extend(items)
    return top_title or selected[0].get("title"), all_items


_LANG_PRIORITY_ORDER = {
    "Hindi": 0,
    "Dual Audio": 1,
    "Tamil": 2,
    "Telugu": 3,
    "Malayalam": 4,
    "Kannada": 5,
    "English": 6,
    "Punjabi": 7,
    "Bengali": 8,
    "Marathi": 9,
}


def build_release_queue(
    query: str,
    tmv_topics: list[dict],
    site_sources: list[tuple[str, str, list[dict]]],
    max_file_mb: int = 2000,
    max_quality: str = "1080p",
    real_debrid_enabled: bool = False,
) -> list[dict]:
    """
    Build an ordered list of download slots grouped by `(lang_bucket, resolution)` in
    sequence `360p -> 480p -> 720p -> 1080p (..2K)`.
    Within each slot, candidates are sorted by highest Source Tier first
    (`BluRay > WEB-DL > WEBRip > HDRip > DVDRip > HDTC/PreDVD > CAMRip`).
    Returns a list of slot dicts:
      `{"lang_bucket": str, "resolution": str, "res_rank": int, "candidates": list[dict]}`
    """
    req_langs = [lang.title() for lang in extract_query_languages(query) if lang != "dual audio"]
    max_res_rank = max_quality_to_rank(max_quality)

    def _server_rank(url: str, server: str) -> int:
        u = (url or "").lower()
        s = (server or "").lower()
        if "nexdrive" in u or "mobilejsr" in u:
            return 0
        if "vcloud" in u or "mcloud" in u or "g-direct" in s or "hubcdn" in u:
            return 1
        if "fastdl" in u or "hubcloud" in u or "hubdrive" in u:
            return 2
        if "m-drive" in u or "vegadrive" in u:
            return 3
        return 4

    raw_candidates: list[dict] = []

    # 1. Normalize 1TamilMV magnet items
    for item in tmv_topics or []:
        mag = item.get("magnet")
        if not mag:
            continue
        post_title = item.get("post_title") or ""
        q_text = item.get("quality") or ""
        meta = f"{post_title} {q_text}"
        if has_season_mismatch(query, meta):
            continue
        est_mb = estimate_size_mb(q_text)
        if max_file_mb > 0 and est_mb is not None and est_mb > max_file_mb:
            continue
        ep_num = extract_episode_number(q_text) or 0
        res_rank, res_label = infer_resolution_info(q_text or post_title, est_mb=est_mb, is_episode=bool(ep_num))
        if res_rank > max_res_rank:
            continue
        src_tier, src_label = detect_source_quality(meta)
        langs = extract_languages_from_text(q_text) or extract_languages_from_text(post_title)
        raw_candidates.append(
            {
                "url": mag,
                "label": "1TamilMV",
                "source_key": "1tamilmv",
                "post_title": post_title or q_text,
                "heading": q_text,
                "quality": res_label,
                "res_rank": res_rank,
                "source_tier": src_tier,
                "source_label": src_label,
                "langs": langs,
                "est_mb": est_mb,
                "ep_num": ep_num,
                "is_torrent": True,
                "server_rank": 0,
                "audio_clean": 1 if re.search(r"\b(?:org|dd\+?5\.1|true)\b", meta, re.I) else 0,
            }
        )

    # 2. Normalize HTTP site items (VegaMovies, CineVood, HDHub4u)
    for idx_site, (label, src_key, links) in enumerate(site_sources or []):
        non_batch = [lk for lk in (links or []) if lk.get("type") != "batch_zip"]
        pool = non_batch or (links or [])
        for lk in pool:
            u = (lk.get("url") or "").strip()
            if not u:
                continue
            post_title = lk.get("post_title") or ""
            heading = lk.get("heading") or ""
            server = lk.get("server") or ""
            meta = f"{post_title} {heading} {server}"
            if has_season_mismatch(query, meta):
                continue
            est_mb = estimate_size_mb(f"{heading} {server}")
            if max_file_mb > 0 and est_mb is not None and est_mb > max_file_mb:
                continue
            ep_num = extract_episode_number(f"{heading} {server}") or 0
            res_rank, res_label = infer_resolution_info(
                f"{lk.get('quality') or ''} {heading} {server}",
                est_mb=est_mb,
                is_episode=bool(ep_num),
            )
            if res_rank > max_res_rank:
                continue
            src_tier, src_label = detect_source_quality(f"{heading} {server} {post_title}")
            langs = (
                extract_languages_from_text(f"{heading} {server}")
                or extract_languages_from_text(post_title)
            )
            raw_candidates.append(
                {
                    "url": u,
                    "label": label,
                    "source_key": src_key,
                    "post_title": post_title or heading,
                    "heading": heading or server,
                    "quality": res_label,
                    "res_rank": res_rank,
                    "source_tier": src_tier,
                    "source_label": src_label,
                    "langs": langs,
                    "est_mb": est_mb,
                    "ep_num": ep_num,
                    "is_torrent": False,
                    "server_rank": _server_rank(u, server),
                    "audio_clean": 1 if re.search(r"\b(?:org|dd\+?5\.1|true|clean)\b", meta, re.I) else 0,
                    "site_bias": idx_site,
                }
            )

    if not raw_candidates:
        return []

    # Language filtering when user explicitly asked for specific language(s)
    if req_langs:
        req_set = set(req_langs)
        lang_matched = [c for c in raw_candidates if req_set.intersection(c["langs"])]
        if not lang_matched:
            lang_matched = [c for c in raw_candidates if "Dual Audio" in c["langs"]]
        filtered = lang_matched or raw_candidates
    else:
        filtered = raw_candidates

    # Group by (lang_bucket, res_rank, ep_num) so multi-episode post links keep all episodes
    grouped: dict[tuple[str, int, int], list[dict]] = {}
    res_label_map: dict[int, str] = {}
    for cand in filtered:
        if req_langs:
            bucket = " + ".join(cand["langs"]) if cand["langs"] else " + ".join(req_langs)
        else:
            bucket = " + ".join(cand["langs"]) if cand["langs"] else "Default"
        key = (bucket, cand["res_rank"], int(cand.get("ep_num") or 0))
        if cand["res_rank"] not in res_label_map or cand["quality"] != "HD":
            res_label_map[cand["res_rank"]] = cand["quality"]
        grouped.setdefault(key, []).append(cand)

    def _cand_sort_key(c: dict) -> tuple:
        # When RD is off, prefer reliable direct HTTP over P2P torrents if source tier is equal or higher
        proto_bias = 0 if (not c["is_torrent"] or real_debrid_enabled) else -1
        return (
            c["source_tier"],       # BluRay > WEB-DL > WEBRip > HDRip > DVDRip > HDTC > CAM
            c["audio_clean"],       # ORG / DD5.1 / Clean
            proto_bias,             # HTTP/RD preferred when no RD
            -c["server_rank"],      # NexDrive / VCloud / HubCDN / FastDL
        )

    # Order language buckets cleanly
    buckets = sorted(
        {b for b, _, _ in grouped.keys()},
        key=lambda b: (
            0 if (req_langs and any(rl in b for rl in req_langs)) else 1,
            min(_LANG_PRIORITY_ORDER.get(part.strip(), 50) for part in b.split("+")),
            -len(b.split("+")),
            b,
        ),
    )

    slots: list[dict] = []
    seen_global_urls: set[str] = set()
    for bucket in buckets:
        res_ep_pairs = sorted((rr, ep) for b, rr, ep in grouped.keys() if b == bucket)
        for rr, ep in res_ep_pairs:
            cands = grouped[(bucket, rr, ep)]
            cands.sort(key=_cand_sort_key, reverse=True)
            seen_urls = set()
            uniq_cands = []
            for c in cands:
                u = c["url"]
                if u not in seen_urls and u not in seen_global_urls:
                    seen_urls.add(u)
                    seen_global_urls.add(u)
                    uniq_cands.append(c)
            if not uniq_cands:
                continue
            slots.append(
                {
                    "lang_bucket": bucket,
                    "resolution": res_label_map.get(rr, "HD"),
                    "res_rank": rr,
                    "episode_num": ep if ep > 0 else None,
                    "candidates": uniq_cands,
                }
            )

    return slots


