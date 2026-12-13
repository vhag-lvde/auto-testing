"""
Shared Search Query Normalization & Fuzzy Ranking Utilities
===========================================================
Improves search accuracy and typo tolerance across CineVood, VegaMovies, and HDHub4u.
"""

from difflib import SequenceMatcher
import re

_STOPWORDS = {
    "the", "a", "an", "of", "in", "on", "to", "for", "and", "or",
    "movie", "movies", "full", "download", "free", "hd", "watch", "online",
    "hindi", "english", "tamil", "telugu", "malayalam", "kannada", "punjabi",
    "dubbed", "dual", "audio", "web", "series", "season", "episode",
}

_RELEASE_NOISE_RE = re.compile(
    r"\b(?:download|full\s+movie|watch\s+online|dual\s+audio|multi\s+audio|"
    r"hindi\s+dubbed|hindi|english|tamil|telugu|malayalam|kannada|punjabi|"
    r"web-dl|webdl|webrip|hdrip|bluray|brrip|hdcam|hdtc|dvdrip|camrip|"
    r"480p|720p|1080p|2160p|4k|ds4k|hq|x264|x265|hevc|10bit|esub|esubs|"
    r"dd\+?\d\.\d|aac|nf|amzn|primevideo|sonyliv|hotstar|jiocinema)\b",
    re.IGNORECASE,
)


def normalize_text(text: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_movie_title(title: str | None) -> str:
    txt = title or ""
    # Strip trailing bracketed/parenthesized metadata clutter after first pass if needed
    txt = re.sub(r"\[[^\]]*\]", " ", txt)
    txt = re.sub(r"\([^)]*\)", " ", txt)
    txt = _RELEASE_NOISE_RE.sub(" ", txt)
    return normalize_text(txt)


def score_title_match(query: str, title: str) -> float:
    """
    Compute relevance score between user `query` and post `title`.
    Higher score = stronger match; returns 0.0 for unrelated titles.
    """
    q_norm = normalize_text(query)
    t_norm = normalize_text(title)
    t_clean = clean_movie_title(title) or t_norm
    if not q_norm or not t_norm:
        return 0.0

    score = 0.0
    if q_norm == t_clean or q_norm == t_norm:
        score += 200.0
    elif re.search(rf"\b{re.escape(q_norm)}\b", t_clean):
        score += 130.0
    elif q_norm in t_clean or q_norm in t_norm:
        score += 95.0

    q_tokens = [tok for tok in q_norm.split() if len(tok) >= 1]
    t_tokens = [tok for tok in t_clean.split() if len(tok) >= 1]
    if not q_tokens or not t_tokens:
        return score

    matched = 0
    fuzzy_sum = 0.0
    for qt in q_tokens:
        if qt in t_tokens:
            matched += 1
            score += 22.0 if qt not in _STOPWORDS else 8.0
            continue

        best_tok = 0.0
        for tt in t_tokens:
            if len(qt) >= 3 and (tt.startswith(qt) or qt.startswith(tt)):
                best_tok = max(best_tok, 0.88)
            ratio = SequenceMatcher(None, qt, tt).ratio()
            if ratio > best_tok:
                best_tok = ratio

        if best_tok >= 0.72:
            matched += 1
            fuzzy_sum += best_tok
            score += 18.0 * best_tok

    if matched == 0:
        return 0.0

    coverage = matched / len(q_tokens)
    score += 35.0 * coverage

    seq_ratio = SequenceMatcher(None, q_norm, t_clean[: max(len(q_norm) + 12, 32)]).ratio()
    score += 25.0 * seq_ratio

    # Penalize trailer/teaser posts unless query explicitly asked for trailer/teaser
    q_low = (query or "").lower()
    t_low = (title or "").lower()
    if any(w in t_low for w in ("trailer", "teaser", "promo")) and not any(
        w in q_low for w in ("trailer", "teaser", "promo")
    ):
        score -= 30.0

    # Slight penalty if not all non-stopword query tokens matched
    significant_q = [qt for qt in q_tokens if qt not in _STOPWORDS and len(qt) >= 3]
    if significant_q and coverage < 0.5 and score < 50.0:
        return 0.0

    return round(max(0.0, score), 2)


def rank_search_results(
    query: str,
    results: list[dict],
    min_score: float = 0.0,
) -> list[dict]:
    """Sort search results by title relevance score (stable on ties)."""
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

    # 1. Cleaned punctuation (e.g., "O.M" -> "O M" / "OM")
    norm = normalize_text(raw)
    _add(norm)
    if "." in raw or "-" in raw or ":" in raw:
        _add(re.sub(r"[.\-:_]+", "", raw))

    # 2. Noise-free core title
    core = clean_movie_title(raw)
    _add(core)

    # 3. Longest distinctive words (>= 4 chars) for partial typo tolerance
    words = sorted(
        {w for w in norm.split() if len(w) >= 4 and w not in _STOPWORDS},
        key=len,
        reverse=True,
    )
    for w in words[:2]:
        _add(w)
        # Adjacent transposition fix probe for longer words (e.g. "opreation" -> "operation")
        if len(w) >= 6:
            _add(w[-5:])

    return candidates[:4]
