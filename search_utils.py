"""
Shared Search Query Normalization & Fuzzy Ranking Utilities
===========================================================
Improves search accuracy, sequel/language precision, and typo tolerance
across 1TamilMV, CineVood, VegaMovies, and HDHub4u.
"""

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


def extract_query_languages(query: str | None) -> list[str]:
    q_low = (query or "").lower()
    return [lang for lang in _LANG_TOKENS if re.search(rf"\b{re.escape(lang)}\b", q_low)]


def _match_token(qt: str, t_tokens: list[str]) -> float:
    if qt in t_tokens:
        return 1.0
    best = 0.0
    for tt in t_tokens:
        if len(qt) >= 3 and (tt.startswith(qt) or qt.startswith(tt)):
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
        if _match_token(tok, t_tokens) >= 0.72:
            core_matched += 1

    if core_matched == 0:
        return 0.0
    if len(core_alpha) >= 2 and (core_matched / len(core_alpha)) < 0.5:
        return 0.0

    # Sequel / part number guard (ignore 4-digit years): if user asked for part "2",
    # reject titles that do not contain that sequel number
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
