import html as _html
import os
import re
from concurrent.futures import ThreadPoolExecutor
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
PLEX_DISCOVER_SEARCH_URL = "https://discover.provider.plex.tv/library/search"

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
    ],
}

_PLATFORM_ALIASES: dict[str, str] = {
    "netflix": "Netflix",
    "amazon prime video": "Prime Video",
    "amazon prime video with ads": "Prime Video",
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
    "sonyliv amazon channel": "SonyLIV",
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
}

_SEASON_LABEL_RE = re.compile(
    r"\b(?:season\s*\d+|s\d{1,2}(?:\s*e(?:p|pisode)?\s*\d+)?|ep(?:isode)?\s*\d+)\b",
    re.IGNORECASE,
)

_TRAILER_TITLE_RE = re.compile(r"\b(?:trailer|teaser|promo|glimpse)\b", re.IGNORECASE)

_META_IMAGE_PATTERNS = (
    re.compile(r'<meta[^>]+property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image(?::secure_url)?["\']', re.I),
    re.compile(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']twitter:image["\']', re.I),
)

_BAD_OG_IMAGE_SUBSTR = ("favicon", "logo", "sprite", "default_avatar", "placeholder")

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
          monetizationType
          standardWebURL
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


def _strip_season_tokens(query: str) -> str:
    stripped = _SEASON_LABEL_RE.sub(" ", query or "")
    stripped = re.sub(r"[-:|]+", " ", stripped)
    return re.sub(r"\s+", " ", stripped).strip()


def _score_ott_title(query: str, candidate_title: str) -> float:
    """
    Score an OTT catalog title against user query.
    Handles series season queries like 'Panchayat Season 5' matching series entry 'Panchayat'.
    Rejects trailers/teasers unless user explicitly searched for them.
    """
    cand = (candidate_title or "").strip()
    if not cand:
        return 0.0
    if _TRAILER_TITLE_RE.search(cand) and not _TRAILER_TITLE_RE.search(query or ""):
        return 0.0

    q_variants = [query.strip()]
    base_q = _strip_season_tokens(query)
    if base_q and base_q.lower() != query.strip().lower():
        q_variants.append(base_q)

    best = 0.0
    for qv in q_variants:
        s = score_title_match(qv, cand)
        if has_unrequested_sequel(qv, cand):
            s -= 25.0
        if s > best:
            best = s
    return best


def _normalize_platform_name(raw_name: str | None) -> str:
    if not raw_name:
        return ""
    cleaned = re.sub(r"\s+", " ", raw_name).strip()
    return _PLATFORM_ALIASES.get(cleaned.lower(), cleaned)


def _get_proxy_url() -> str | None:
    proxy = (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip()
    return proxy or None


def _proxy_candidates(prefer_direct: bool = True) -> list[dict[str, str] | None]:
    proxy_url = _get_proxy_url()
    if not proxy_url:
        return [None]
    proxy_dict = {"http": proxy_url, "https": proxy_url}
    return [None, proxy_dict] if prefer_direct else [proxy_dict, None]


def _http_get_bytes(url: str, timeout: int = 16) -> tuple[int, bytes]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    for proxies in _proxy_candidates(prefer_direct=True):
        try:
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
            if resp.status_code == 200 and resp.content:
                return resp.status_code, resp.content
        except Exception:
            continue
    return 0, b""


def _http_post_json(url: str, payload: dict, timeout: int = 16) -> tuple[int, dict | None]:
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
    for proxies in _proxy_candidates(prefer_direct=True):
        try:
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
            if resp.status_code == 200:
                try:
                    return resp.status_code, resp.json()
                except Exception:
                    continue
        except Exception:
            continue
    return 0, None


def _http_get_text(
    url: str,
    timeout: int = 14,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }
    if extra_headers:
        headers.update(extra_headers)
    for proxies in _proxy_candidates(prefer_direct=True):
        try:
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
            if resp.status_code == 200 and resp.text:
                return resp.status_code, resp.text
        except Exception:
            continue
    return 0, ""


def verify_landscape_image(url: str, min_width: int = 400, min_ratio: float = 1.15) -> dict | None:
    """Download image URL and verify it is a valid landscape image (`width > height`)."""
    if not url or any(bad in url.lower() for bad in _BAD_OG_IMAGE_SUBSTR):
        return None
    try:
        status, data = _http_get_bytes(url, timeout=16)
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


def _extract_og_image_from_html(html_text: str) -> str | None:
    for pat in _META_IMAGE_PATTERNS:
        m = pat.search(html_text or "")
        if m:
            url = _html.unescape(m.group(1)).strip()
            if url.startswith("http") and not any(b in url.lower() for b in _BAD_OG_IMAGE_SUBSTR):
                return url
    return None


def _fetch_platform_offer_poster(platform_name: str, offer_url: str, title: str, year: int | None, score: float) -> dict | None:
    """Visit an official OTT offer URL (e.g. Prime Video, Netflix, SonyLIV, ZEE5, JioHotstar) and verify landscape OG image."""
    try:
        status, page_html = _http_get_text(offer_url, timeout=12)
        if status != 200 or not page_html:
            return None
        og_img = _extract_og_image_from_html(page_html)
        if not og_img:
            return None
        verified = verify_landscape_image(og_img, min_width=400, min_ratio=1.15)
        if not verified:
            return None
        return {
            "status": "success",
            "source": platform_name.lower().replace(" ", "_"),
            "provider": platform_name,
            "platforms": [platform_name],
            "title": title,
            "year": year,
            "page_url": offer_url,
            "image_url": verified["url"],
            "width": verified["width"],
            "height": verified["height"],
            "score": round(score, 2),
        }
    except Exception:
        return None


def search_justwatch_all(query: str, country: str = "IN", min_score: float = 45.0) -> list[dict]:
    """
    Search JustWatch India GraphQL for matching movies/series.
    Collects BOTH official JustWatch landscape backdrops AND live OG landscape posters
    from linked OTT platform pages (Prime Video, Netflix, SonyLIV, JioHotstar, ZEE5, etc.).
    """
    search_terms = [query.strip()]
    base_q = _strip_season_tokens(query)
    if base_q and base_q.lower() != search_terms[0].lower():
        search_terms.append(base_q)

    best_node = None
    best_score = -1.0

    for term in search_terms:
        payload = {
            "operationName": "GetSuggestedTitles",
            "variables": {
                "country": country,
                "language": "en",
                "first": 10,
                "filter": {"searchQuery": term},
            },
            "query": _JUSTWATCH_SEARCH_QUERY,
        }
        status, data = _http_post_json(JUSTWATCH_GRAPHQL_URL, payload)
        if status != 200 or not isinstance(data, dict):
            continue

        edges = (((data.get("data") or {}).get("popularTitles") or {}).get("edges")) or []
        for edge in edges:
            node = (edge or {}).get("node") or {}
            content = node.get("content") or {}
            title = (content.get("title") or "").strip()
            orig_title = (content.get("originalTitle") or "").strip()
            best_title = title or orig_title
            if not best_title:
                continue

            score = max(
                _score_ott_title(query, title) if title else 0.0,
                _score_ott_title(query, orig_title) if orig_title else 0.0,
            )
            if score < min_score:
                continue

            backdrops = [b.get("backdropUrl") for b in (content.get("backdrops") or []) if b.get("backdropUrl")]
            offer_map: dict[str, str] = {}
            platforms: list[str] = []
            for offer in (node.get("offers") or []):
                pkg = (offer or {}).get("package") or {}
                norm = _normalize_platform_name(pkg.get("clearName") or pkg.get("shortName"))
                if not norm:
                    continue
                if norm not in platforms:
                    platforms.append(norm)
                web_url = (offer or {}).get("standardWebURL") or ""
                if web_url.startswith("http") and norm not in offer_map:
                    offer_map[norm] = web_url

            if not backdrops and not offer_map:
                continue

            rank_score = score + (5.0 if backdrops else 0.0) + (3.0 if platforms else 0.0)
            if rank_score > best_score:
                best_score = rank_score
                best_node = {
                    "title": best_title,
                    "year": content.get("originalReleaseYear"),
                    "page_url": f"https://www.justwatch.com{content.get('fullPath')}" if content.get("fullPath") else None,
                    "platforms": platforms or ["OTT Catalog"],
                    "backdrops": backdrops,
                    "offer_map": offer_map,
                    "score": round(score, 2),
                }
        if best_node is not None and best_score >= 150.0:
            break

    if best_node is None:
        return []

    results: list[dict] = []

    def _check_jw_backdrop() -> dict | None:
        for raw_bd in best_node["backdrops"][:3]:
            for img_url in _resolve_justwatch_backdrop(raw_bd):
                verified = verify_landscape_image(img_url)
                if verified:
                    return {
                        "status": "success",
                        "source": f"justwatch ({', '.join(best_node['platforms'][:4])})",
                        "provider": "JustWatch",
                        "platforms": best_node["platforms"],
                        "title": best_node["title"],
                        "year": best_node["year"],
                        "page_url": best_node["page_url"],
                        "image_url": verified["url"],
                        "width": verified["width"],
                        "height": verified["height"],
                        "score": best_node["score"],
                    }
        return None

    # Fetch JustWatch backdrop + direct official OTT pages in parallel
    with ThreadPoolExecutor(max_workers=6) as pool:
        jw_future = pool.submit(_check_jw_backdrop) if best_node["backdrops"] else None
        offer_futures = [
            pool.submit(
                _fetch_platform_offer_poster,
                plat_name,
                offer_url,
                best_node["title"],
                best_node["year"],
                best_node["score"],
            )
            for plat_name, offer_url in list(best_node["offer_map"].items())[:5]
        ]

        # Put direct official OTT platform images first, plus JustWatch backdrop
        for fut in offer_futures:
            try:
                res = fut.result()
                if res:
                    results.append(res)
            except Exception:
                pass
        if jw_future is not None:
            try:
                jw_res = jw_future.result()
                if jw_res:
                    results.append(jw_res)
            except Exception:
                pass

    return results


def search_plex_landscape(query: str, min_score: float = 45.0) -> list[dict]:
    """Search Plex Discover API (no API key) for high-res official landscape `art` backdrops."""
    search_terms = [query.strip()]
    base_q = _strip_season_tokens(query)
    if base_q and base_q.lower() != search_terms[0].lower():
        search_terms.append(base_q)

    candidates: list[tuple[float, dict]] = []
    seen_art: set[str] = set()

    for term in search_terms:
        url = f"{PLEX_DISCOVER_SEARCH_URL}?searchTypes=movies%2Ctv&searchProviders=discover&limit=6&query={quote_plus(term)}"
        status, txt = _http_get_text(url, timeout=12, extra_headers={"Accept": "application/json"})
        if status != 200 or not txt:
            continue
        try:
            payload = _stdlib_requests.compat.json.loads(txt)
        except Exception:
            continue

        containers = ((payload.get("MediaContainer") or {}).get("SearchResults")) or []
        for group in containers:
            for item in (group.get("SearchResult") or []):
                md = item.get("Metadata") or {}
                title = (md.get("title") or "").strip()
                orig_title = (md.get("originalTitle") or "").strip()
                art = (md.get("art") or "").strip()
                if not title or not art or not art.startswith("http") or art in seen_art:
                    continue
                score = max(
                    _score_ott_title(query, title),
                    _score_ott_title(query, orig_title) if orig_title else 0.0,
                )
                if score < min_score:
                    continue
                seen_art.add(art)
                candidates.append(
                    (
                        score,
                        {
                            "title": title,
                            "year": md.get("year"),
                            "art": art,
                            "score": round(score, 2),
                        },
                    )
                )
        if candidates:
            break

    if not candidates:
        return []

    candidates.sort(key=lambda item: item[0], reverse=True)
    out: list[dict] = []
    for _, cand in candidates[:2]:
        verified = verify_landscape_image(cand["art"])
        if verified:
            out.append(
                {
                    "status": "success",
                    "source": "plex",
                    "provider": "Plex",
                    "platforms": ["Plex"],
                    "title": cand["title"],
                    "year": cand["year"],
                    "page_url": None,
                    "image_url": verified["url"],
                    "width": verified["width"],
                    "height": verified["height"],
                    "score": cand["score"],
                }
            )
    return out


def fetch_all_ott_landscape_posters(query: str) -> list[dict]:
    """
    Fetch verified landscape (`width > height`) non-trailer posters across all
    available OTT sources (Direct OTT pages via JustWatch + JustWatch backdrops + Plex).
    Returns a deduplicated list ordered by match score & image resolution.
    """
    clean_q = (query or "").strip()
    if not clean_q:
        return []

    all_items: list[dict] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        jw_fut = pool.submit(search_justwatch_all, clean_q, "IN", 45.0)
        plex_fut = pool.submit(search_plex_landscape, clean_q, 45.0)
        for fut in (jw_fut, plex_fut):
            try:
                items = fut.result() or []
                all_items.extend(items)
            except Exception:
                pass

    # Deduplicate identical image_url while keeping distinct platform sources
    deduped: list[dict] = []
    seen_urls: set[str] = set()
    for item in all_items:
        img_u = item.get("image_url")
        if img_u and img_u not in seen_urls:
            seen_urls.add(img_u)
            deduped.append(item)

    deduped.sort(
        key=lambda d: (
            d.get("score") or 0.0,
            1 if d.get("provider") not in ("JustWatch", "Plex") else 0,
            d.get("width") or 0,
        ),
        reverse=True,
    )
    return deduped


def fetch_ott_landscape_poster(query: str) -> dict:
    """
    Return the best verified landscape non-trailer poster across OTT platforms,
    including `available_posters` with all other platforms where it was found.
    """
    clean_q = (query or "").strip()
    if not clean_q:
        return {
            "status": "not_found",
            "source": "ott",
            "available_posters": [],
            "message": "Empty query.",
        }

    posters = fetch_all_ott_landscape_posters(clean_q)
    if not posters:
        return {
            "status": "not_found",
            "source": "ott",
            "query": clean_q,
            "available_posters": [],
            "message": "No landscape OTT poster found for query.",
        }

    best = posters[0]
    combined_platforms: list[str] = []
    for p in posters:
        for plat in (p.get("platforms") or []):
            if plat and plat not in combined_platforms:
                combined_platforms.append(plat)

    return {
        **best,
        "platforms": combined_platforms or best.get("platforms") or [],
        "available_posters": posters,
    }
