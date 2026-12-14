import json
import os
import re
from io import BytesIO
from urllib.parse import quote_plus

import requests as _stdlib_requests
from PIL import Image

from search_utils import has_unrequested_sequel, score_title_match

try:
    from curl_cffi import requests as _cffi_requests
except Exception:
    _cffi_requests = None


JUSTWATCH_GRAPHQL_URL = "https://apis.justwatch.com/graphql"
JUSTWATCH_IMAGE_BASE = "https://images.justwatch.com"
YOUTUBE_SEARCH_URL = "https://www.youtube.com/results"
APPLE_SEARCH_URL = "https://itunes.apple.com/search"

SUPPORTED_OTT_PLATFORMS: dict[str, list[str]] = {
    "major": [
        "Netflix",
        "Prime Video",
        "Amazon Video",
        "Apple TV+",
        "JioHotstar",
        "SonyLIV",
        "ZEE5",
    ],
    "regional_indian": [
        "Aha",
        "Sun NXT",
        "ETV Win",
        "JOJO",
        "Hoichoi",
        "Chaupal",
        "Stage",
        "KableOne",
        "Waves OTT",
        "TarangPlus",
        "Addatimes",
        "AAO NXT",
        "ManoramaMax",
        "TentKotta",
        "ShortFlix",
    ],
    "international": [
        "Mubi",
        "Viki",
        "iQIYI",
        "WeTV",
        "VivaMax",
        "Crunchyroll",
        "NowTV",
    ],
    "others": [
        "Hungama",
        "Eros Now",
        "Shemaroo",
        "Ultra Play",
        "UltraJhakaas",
        "PlayFlix",
        "Plex",
        "Klikk",
        "SainaPlay",
        "Atrangii",
        "BongoBD",
        "Chorki",
        "Utshob",
    ],
    "ticketing_extras": [
        "BookMyShow",
        "Ticketnew",
        "District",
        "Airtel Xstream",
        "TataPlay Binge",
        "YouTube",
    ],
}

# Normalize JustWatch/TMDB/region offer names to the platform names the user expects.
_PLATFORM_ALIASES: dict[str, str] = {
    "netflix": "Netflix",
    "amazon prime video": "Prime Video",
    "prime video": "Prime Video",
    "amazon video": "Amazon Video",
    "apple tv plus": "Apple TV+",
    "apple tv+": "Apple TV+",
    "apple tv": "Apple TV+",
    "hotstar": "JioHotstar",
    "disney plus hotstar": "JioHotstar",
    "jiohotstar": "JioHotstar",
    "jiocinema": "JioHotstar",
    "sonyliv": "SonyLIV",
    "sony liv": "SonyLIV",
    "zee5": "ZEE5",
    "aha": "Aha",
    "sun nxt": "Sun NXT",
    "etv win": "ETV Win",
    "jojo": "JOJO",
    "hoichoi": "Hoichoi",
    "chaupal": "Chaupal",
    "stage": "Stage",
    "kableone": "KableOne",
    "waves ott": "Waves OTT",
    "waves": "Waves OTT",
    "tarangplus": "TarangPlus",
    "tarang plus": "TarangPlus",
    "addatimes": "Addatimes",
    "aao nxt": "AAO NXT",
    "manoramamax": "ManoramaMax",
    "manorama max": "ManoramaMax",
    "tentkotta": "TentKotta",
    "shortflix": "ShortFlix",
    "mubi": "Mubi",
    "rakuten viki": "Viki",
    "viki": "Viki",
    "iqiyi": "iQIYI",
    "wetv": "WeTV",
    "vivamax": "VivaMax",
    "crunchyroll": "Crunchyroll",
    "now tv": "NowTV",
    "nowtv": "NowTV",
    "hungama play": "Hungama",
    "hungama": "Hungama",
    "eros now": "Eros Now",
    "shemaroome": "Shemaroo",
    "shemaroo": "Shemaroo",
    "ultra play": "Ultra Play",
    "ultrajhakaas": "UltraJhakaas",
    "playflix": "PlayFlix",
    "plex": "Plex",
    "klikk": "Klikk",
    "sainaplay": "SainaPlay",
    "atrangii": "Atrangii",
    "bongobd": "BongoBD",
    "bongo": "BongoBD",
    "chorki": "Chorki",
    "utshob": "Utshob",
    "bookmyshow": "BookMyShow",
    "bookmyshow stream": "BookMyShow",
    "ticketnew": "Ticketnew",
    "district": "District",
    "airtel xstream": "Airtel Xstream",
    "tataplay binge": "TataPlay Binge",
    "tata play binge": "TataPlay Binge",
    "youtube": "YouTube",
    "youtube movies": "YouTube",
}

_YT_NOISE_WORDS = (
    "reaction",
    "review",
    "roast",
    "explained",
    "breakdown",
    "status",
    "whatsapp",
    "reels",
    "shorts",
    "making",
    "interview",
    "public talk",
    "box office",
    "collection",
)

_YT_GOOD_WORDS = (
    "official trailer",
    "trailer",
    "teaser",
    "official teaser",
    "full movie",
    "official",
    "first look",
    "glimpse",
    "promo",
)

_YT_SUFFIX_STRIP_RE = re.compile(
    r"\b(?:official\s+(?:trailer|teaser|promo|glimpse|video)|"
    r"trailer|teaser|full\s+movie|hindi|tamil|telugu|malayalam|kannada|"
    r"dubbed|hd|4k|1080p|720p|in\s+cinemas|now\s+streaming|on\s+\w+)\b",
    re.IGNORECASE,
)

_JUSTWATCH_SEARCH_QUERY = """
query GetSuggestedTitles($country: Country!, $language: Language!, $first: Int!, $filter: TitleFilter) {
  popularTitles(country: $country, first: $first, filter: $filter) {
    edges {
      node {
        id
        objectType
        objectId
        content(country: $country, language: $language) {
          title
          originalTitle
          fullPath
          originalReleaseYear
          backdrops {
            backdropUrl
          }
          posterUrl
        }
        offers(country: $country, platform: WEB) {
          package {
            clearName
            shortName
          }
        }
      }
    }
  }
}
"""


def _normalize_platform_name(raw_name: str | None) -> str:
    if not raw_name:
        return ""
    cleaned = re.sub(r"\s+", " ", raw_name).strip()
    return _PLATFORM_ALIASES.get(cleaned.lower(), cleaned)


def _get_proxy_url() -> str | None:
    proxy = (os.getenv("PROXY_URL") or "").strip()
    return proxy or None


def _http_get_bytes(url: str, timeout: int = 18) -> tuple[int, bytes]:
    proxy_url = _get_proxy_url()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    if _cffi_requests is not None:
        resp = _cffi_requests.get(
            url,
            headers=headers,
            proxies=proxies,
            impersonate="chrome124",
            timeout=timeout,
            allow_redirects=True,
        )
        return resp.status_code, resp.content

    resp = _stdlib_requests.get(
        url,
        headers=headers,
        proxies=proxies,
        timeout=timeout,
        allow_redirects=True,
    )
    return resp.status_code, resp.content


def _http_post_json(url: str, payload: dict, timeout: int = 18) -> tuple[int, dict | None]:
    proxy_url = _get_proxy_url()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://www.justwatch.com",
        "Referer": "https://www.justwatch.com/",
    }
    if _cffi_requests is not None:
        resp = _cffi_requests.post(
            url,
            json=payload,
            headers=headers,
            proxies=proxies,
            impersonate="chrome124",
            timeout=timeout,
        )
    else:
        resp = _stdlib_requests.post(
            url,
            json=payload,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
        )
    if resp.status_code != 200:
        return resp.status_code, None
    try:
        return resp.status_code, resp.json()
    except Exception:
        return resp.status_code, None


def _http_get_text(url: str, timeout: int = 18) -> tuple[int, str]:
    proxy_url = _get_proxy_url()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    if _cffi_requests is not None:
        resp = _cffi_requests.get(
            url,
            headers=headers,
            proxies=proxies,
            impersonate="chrome124",
            timeout=timeout,
            allow_redirects=True,
        )
    else:
        resp = _stdlib_requests.get(
            url,
            headers=headers,
            proxies=proxies,
            timeout=timeout,
            allow_redirects=True,
        )
    return resp.status_code, resp.text


def verify_landscape_image(url: str, min_width: int = 400, min_ratio: float = 1.2) -> dict | None:
    """Download image URL and verify it is a valid landscape image (`width > height`)."""
    try:
        status, data = _http_get_bytes(url, timeout=18)
        if status != 200 or not data or len(data) < 2048:
            return None
        with Image.open(BytesIO(data)) as img:
            width, height = img.size
            if width <= height or width < min_width:
                return None
            if (width / float(height)) < min_ratio:
                return None
            return {
                "url": url,
                "width": width,
                "height": height,
                "bytes": data,
            }
    except Exception:
        return None


def _resolve_justwatch_backdrop(backdrop_path: str) -> list[str]:
    if not backdrop_path:
        return []
    if backdrop_path.startswith("http"):
        base_url = backdrop_path
    else:
        base_url = f"{JUSTWATCH_IMAGE_BASE}{backdrop_path}"

    candidates = []
    for profile in ("s1440", "s1280", "s1920", "s718"):
        u = base_url.replace("{profile}", profile).replace("{format}", "jpg")
        if u not in candidates:
            candidates.append(u)
    return candidates


def search_justwatch_landscape(query: str, country: str = "IN", min_score: float = 45.0) -> dict | None:
    """Search JustWatch India GraphQL for matching movies/shows with official OTT landscape backdrops."""
    payload = {
        "operationName": "GetSuggestedTitles",
        "variables": {
            "country": country,
            "language": "en",
            "first": 10,
            "filter": {"searchQuery": query},
        },
        "query": _JUSTWATCH_SEARCH_QUERY,
    }
    status, data = _http_post_json(JUSTWATCH_GRAPHQL_URL, payload)
    if status != 200 or not isinstance(data, dict):
        return None

    edges = (((data.get("data") or {}).get("popularTitles") or {}).get("edges")) or []
    ranked: list[tuple[float, dict]] = []

    for edge in edges:
        node = (edge or {}).get("node") or {}
        content = node.get("content") or {}
        title = (content.get("title") or "").strip()
        orig_title = (content.get("originalTitle") or "").strip()
        if not title and not orig_title:
            continue

        backdrops = content.get("backdrops") or []
        if not backdrops:
            continue

        best_title = title or orig_title
        score = max(
            score_title_match(query, title) if title else 0.0,
            score_title_match(query, orig_title) if orig_title else 0.0,
        )
        if has_unrequested_sequel(query, best_title):
            score -= 25.0
        if score < min_score:
            continue

        platforms: list[str] = []
        for offer in (node.get("offers") or []):
            pkg = (offer or {}).get("package") or {}
            norm = _normalize_platform_name(pkg.get("clearName") or pkg.get("shortName"))
            if norm and norm not in platforms:
                platforms.append(norm)

        # Slightly boost results that already have OTT offers listed in India
        effective_score = score + (3.0 if platforms else 0.0)
        ranked.append(
            (
                effective_score,
                {
                    "title": best_title,
                    "original_title": orig_title or None,
                    "year": content.get("originalReleaseYear"),
                    "object_type": node.get("objectType"),
                    "url": f"https://www.justwatch.com{content.get('fullPath')}" if content.get("fullPath") else None,
                    "platforms": platforms or ["OTT Catalog"],
                    "backdrops": [b.get("backdropUrl") for b in backdrops if b.get("backdropUrl")],
                    "score": round(score, 2),
                },
            )
        )

    if not ranked:
        return None

    ranked.sort(key=lambda item: item[0], reverse=True)
    for _, cand in ranked[:3]:
        for raw_backdrop in cand["backdrops"]:
            for img_url in _resolve_justwatch_backdrop(raw_backdrop):
                verified = verify_landscape_image(img_url)
                if verified:
                    return {
                        "status": "success",
                        "source": f"justwatch ({', '.join(cand['platforms'][:3])})",
                        "provider": "justwatch",
                        "platforms": cand["platforms"],
                        "title": cand["title"],
                        "year": cand["year"],
                        "page_url": cand["url"],
                        "image_url": verified["url"],
                        "width": verified["width"],
                        "height": verified["height"],
                        "score": cand["score"],
                    }
    return None


def _clean_youtube_title_for_match(video_title: str) -> str:
    cleaned = re.sub(r"[\|\-\[\]\(\):]+", " ", video_title or "")
    cleaned = _YT_SUFFIX_STRIP_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def search_youtube_landscape(query: str, min_score: float = 50.0) -> dict | None:
    """Fallback landscape thumbnail search from YouTube official trailer/show videos."""
    search_q = quote_plus(f"{query} official trailer OR full movie OR series")
    try:
        status, html = _http_get_text(f"{YOUTUBE_SEARCH_URL}?search_query={search_q}")
    except Exception:
        return None
    if status != 200 or not html:
        return None

    match = re.search(r"var\s+ytInitialData\s*=\s*(\{.+?\})\s*;\s*</script>", html, re.DOTALL)
    if not match:
        return None

    try:
        yt_data = json.loads(match.group(1))
    except Exception:
        return None

    candidates: list[tuple[float, dict]] = []
    # Walk JSON recursively for videoRenderer nodes without fragile fixed paths
    stack: list = [yt_data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            vr = cur.get("videoRenderer")
            if isinstance(vr, dict):
                vid = vr.get("videoId")
                runs = ((vr.get("title") or {}).get("runs")) or []
                raw_title = "".join(r.get("text", "") for r in runs if isinstance(r, dict)).strip()
                channel_runs = ((vr.get("ownerText") or {}).get("runs")) or []
                channel = "".join(r.get("text", "") for r in channel_runs if isinstance(r, dict)).strip()
                if vid and raw_title:
                    lower_raw = raw_title.lower()
                    query_lower = query.lower()
                    if any(bad in lower_raw and bad not in query_lower for bad in _YT_NOISE_WORDS):
                        continue
                    score_raw = score_title_match(query, raw_title)
                    score_clean = score_title_match(query, _clean_youtube_title_for_match(raw_title))
                    score = max(score_raw, score_clean)
                    if has_unrequested_sequel(query, raw_title):
                        score -= 25.0
                    if score >= min_score:
                        if any(good in lower_raw for good in _YT_GOOD_WORDS):
                            score += 6.0
                        candidates.append(
                            (
                                score,
                                {
                                    "video_id": vid,
                                    "title": raw_title,
                                    "channel": channel,
                                    "score": round(score, 2),
                                },
                            )
                        )
            else:
                for val in cur.values():
                    if isinstance(val, (dict, list)):
                        stack.append(val)
        elif isinstance(cur, list):
            for item in cur:
                if isinstance(item, (dict, list)):
                    stack.append(item)

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, cand in candidates[:3]:
        vid = cand["video_id"]
        for thumb_name in ("maxresdefault.jpg", "sddefault.jpg", "hqdefault.jpg"):
            img_url = f"https://i.ytimg.com/vi/{vid}/{thumb_name}"
            verified = verify_landscape_image(img_url)
            if verified:
                return {
                    "status": "success",
                    "source": "youtube",
                    "provider": "youtube",
                    "platforms": ["YouTube"],
                    "title": cand["title"],
                    "year": None,
                    "page_url": f"https://www.youtube.com/watch?v={vid}",
                    "image_url": verified["url"],
                    "width": verified["width"],
                    "height": verified["height"],
                    "score": cand["score"],
                }
    return None


def fetch_ott_landscape_poster(query: str) -> dict:
    """
    Search OTT & media sources for a verified landscape (`width > height`) poster.
    Called after BookMyShow Priority #1 either has no match or no landscape image.
    """
    clean_q = (query or "").strip()
    if not clean_q:
        return {
            "status": "not_found",
            "source": "ott",
            "message": "Empty query.",
        }

    jw_res = search_justwatch_landscape(clean_q, country="IN")
    if jw_res:
        return jw_res

    yt_res = search_youtube_landscape(clean_q)
    if yt_res:
        return yt_res

    return {
        "status": "not_found",
        "source": "ott",
        "query": clean_q,
        "message": "No landscape OTT poster found for query.",
    }
