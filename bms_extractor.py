import json
import os
import re
from urllib.parse import quote_plus
from bs4 import BeautifulSoup
from curl_cffi import CurlOpt, requests


DEFAULT_CITY = "bengaluru"
SEARCH_API_URL = "https://in.bookmyshow.com/api/v1/search/dynamic"
MOVIE_CODE_RE = re.compile(r"/(ET\d+|[a-z0-9]+)$", re.IGNORECASE)
XXLARGE_RE = re.compile(
    r"https?://assets-in\.bmscdn\.com/iedb/movies/images/mobile/listing/xxlarge/[^\s\"')]+",
    re.IGNORECASE,
)
XLARGE_RE = re.compile(
    r"https?://assets-in\.bmscdn\.com/iedb/movies/images/mobile/thumbnail/xlarge/[^\s\"')]+",
    re.IGNORECASE,
)


BANNER_IMAGE_URL_RE = re.compile(
    r'"bannerImageUrl"\s*:\s*"([^"]+)"',
    re.IGNORECASE,
)


def _get_proxy_url() -> str | None:
    return (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None


def _create_session(use_proxy: bool = True) -> requests.Session:
    session = requests.Session(impersonate="chrome")
    try:
        session.curl.setopt(CurlOpt.IPRESOLVE, 1)
        session.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
    except Exception:
        pass
    proxy_url = _get_proxy_url() if use_proxy else None
    if proxy_url:
        session.proxies = {"http": proxy_url, "https": proxy_url}
    session.headers.update(
        {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
            "Referer": "https://in.bookmyshow.com/",
        }
    )
    return session


def _clean_text(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = re.sub(r"\s+", " ", value).strip()
    return cleaned or None


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "movie"


def search_bookmyshow_api(
    session: requests.Session,
    query: str,
    city: str = DEFAULT_CITY,
    only_movies: bool = True,
) -> list[dict]:
    params = {
        "q": query.strip(),
        "instant": "false",
        "firstLoad": "false",
    }
    resp = session.get(SEARCH_API_URL, params=params, timeout=20)
    resp.raise_for_status()
    payload = resp.json()

    widgets = (payload.get("data") or {}).get("widgets") or {}
    results_widget = widgets.get("search-vi-v2-results") or {}
    cards = (
        (((results_widget.get("data") or {}).get("cards") or {}).get("data"))
        or []
    )

    city_slug = city.strip().lower().replace(" ", "-") or DEFAULT_CITY
    parsed_items = []

# --- NEW CODE START (strictly movies only when only_movies=True) ---
    for card in cards:
        if card.get("layoutId") != "search-vi-v2-card":
            continue
        item = card.get("data") or {}
        cta = item.get("cta") or {}
        analytics = cta.get("analytics") or item.get("analytics") or {}

        item_type = (analytics.get("type") or "").lower()
        item_product = (analytics.get("product") or "").lower()
        raw_url = (cta.get("url") or "").strip()
        icon_url = (item.get("result-icon-recent") or "").lower()

        is_movie = (
            item_type == "movies"
            or item_product == "movies"
            or "/movies/" in raw_url.lower()
            or "search-movies-icon" in icon_url
        )

        if only_movies and not is_movie:
            continue

        title = _clean_text(item.get("result-title") or analytics.get("title"))
        raw_url = cta.get("url")
        code = item.get("identifier") or analytics.get("entity_code")

        if not raw_url and code:
            raw_url = f"https://in.bookmyshow.com/movies/{_slugify(title or '')}/{code}"

        # Construct city-specific movie URL if possible, keep raw_url as fallback
        city_url = None
        if raw_url and "/movies/" in raw_url:
            code_match = MOVIE_CODE_RE.search(raw_url.rstrip("/"))
            code_part = code_match.group(1) if code_match else code
            if code_part:
                slug_part = _slugify(title or "")
                city_url = f"https://in.bookmyshow.com/movies/{city_slug}/{slug_part}/{code_part}"

        parsed_items.append(
            {
                "id": code,
                "title": title,
                "type": item_type or "unknown",
                "status": analytics.get("metadata", {}).get("content_status")
                or ("unavailable" if item.get("result-tag") else "available"),
                "language": _clean_text(item.get("result-language")),
                "context": _clean_text(item.get("result-context")),
                "search_poster": item.get("result-poster-url"),
                "url": raw_url,
                "city_url": city_url,
                "position": analytics.get("display_position"),
            }
        )

    return parsed_items


def _extract_from_html(html: str, page_url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    banner_url = None
    banner_json_match = BANNER_IMAGE_URL_RE.search(html)
    if banner_json_match:
        candidate_banner = banner_json_match.group(1).replace("\\/", "/").strip()
        if candidate_banner.startswith("http"):
            banner_url = candidate_banner
    if not banner_url:
        banner_match = XXLARGE_RE.search(html)
        if banner_match:
            banner_url = banner_match.group(0).rstrip(")")

    poster_url = None
    poster_match = XLARGE_RE.search(html)
    if poster_match:
        poster_url = poster_match.group(0).rstrip(")")

    if not poster_url:
        for img in soup.find_all("img"):
            src = img.get("src") or img.get("data-src") or ""
            if "assets-in.bmscdn.com/iedb/movies/images/" in src:
                poster_url = src
                break

    title = None
    h1 = soup.find("h1")
    if h1:
        title = _clean_text(h1.get_text(" ", strip=True))
    if not title and soup.title:
        title = _clean_text(soup.title.get_text(" ", strip=True))

    full_text = soup.get_text(" ", strip=True)

    rating = None
    rating_match = re.search(r"\b(\d+(?:\.\d+)?/10)\b", full_text)
    if rating_match:
        rating = rating_match.group(1)

    votes = None
    votes_match = re.search(
        r"\((\d+(?:\.\d+)?[KMB]?\+?\s*Votes?)\)", full_text, re.IGNORECASE
    )
    if votes_match:
        votes = _clean_text(votes_match.group(1))

    duration = None
    dur_match = re.search(r"\b\d+h\s*\d+m\b", full_text)
    if dur_match:
        duration = _clean_text(dur_match.group(0))

# --- NEW CODE START (Clean genres, formats, languages & certificate from hero section only) ---
    # Scope metadata extraction to the top hero <section> containing <h1>
    hero_section = h1.find_parent("section") if h1 else None
    hero_text = hero_section.get_text(" ", strip=True) if hero_section else full_text

    certificate = None
    cert_match = re.search(r"\b(UA\s*\d+\+|UA|U|A|S)\b", hero_text)
    if cert_match:
        certificate = _clean_text(cert_match.group(0))

    release_date = None
    date_match = re.search(
        r"\b\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*,?\s+\d{4}\b",
        hero_text,
        re.IGNORECASE,
    )
    if date_match:
        release_date = _clean_text(date_match.group(0))

    genres = []
    formats = []
    languages = []

    search_scope = hero_section if hero_section else soup
    for a in search_scope.find_all("a", href=True):
        href = a["href"]
        label = _clean_text(a.get_text(" ", strip=True))
        if not label or "movies in " in label.lower() or label.lower().endswith(" movies"):
            continue
        if "/explore/" in href and "-movies-" in href:
            lower_href = href.lower()
            if any(
                k in lower_href
                for k in ["2d-", "3d-", "imax", "4dx", "epiq", "dolby", "hdr"]
            ):
                if label not in formats:
                    formats.append(label)
            elif any(
                lang in lower_href
                for lang in [
                    "tamil-",
                    "telugu-",
                    "hindi-",
                    "malayalam-",
                    "kannada-",
                    "english-",
                    "marathi-",
                    "punjabi-",
                    "bengali-",
                ]
            ):
                if label not in languages:
                    languages.append(label)
            else:
                if label not in genres:
                    genres.append(label)

    json_ld_description = None
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text() or ""
        try:
            data = json.loads(raw)
        except Exception:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict):
                if not title and item.get("name"):
                    title = _clean_text(str(item["name"]))
                if not poster_url and item.get("image"):
                    img_val = item["image"]
                    if isinstance(img_val, list) and img_val:
                        poster_url = img_val[0]
                    elif isinstance(img_val, str):
                        poster_url = img_val
                if item.get("description"):
                    json_ld_description = _clean_text(str(item["description"]))

    return {
        "url": page_url,
        "title": title,
        "banner_xxlarge": banner_url,
        "poster_xlarge": poster_url,
        "rating": rating,
        "votes": votes,
        "duration": duration,
        "certificate": certificate,
        "release_date": release_date,
        "genres": genres,
        "formats": formats,
        "languages": languages,
        "description": json_ld_description,
    }


def _fetch_html_with_headers(session: requests.Session, url: str) -> tuple[int, str, str]:
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
        "Referer": "https://in.bookmyshow.com/",
    }
    resp = session.get(url, headers=headers, timeout=20, allow_redirects=True)
    return resp.status_code, resp.text, str(resp.url)


def _fetch_bookmyshow_with_session(
    session: requests.Session,
    url: str | None = None,
    query: str | None = None,
    city: str = DEFAULT_CITY,
    only_movies: bool = True,
) -> dict:
    matches = []
    urls_to_try = []
    selected_match = None

    if url:
        urls_to_try.append(url.strip())
    elif query:
        from search_utils import has_unrequested_sequel, score_title_match

        matches = search_bookmyshow_api(
            session=session,
            query=query,
            city=city,
            only_movies=only_movies,
        )
        if not matches:
            return {
                "status": "not_found",
                "source": "bookmyshow",
                "query": query,
                "city": city,
                "message": "No matching results found in BookMyShow search API.",
            }

        scored_matches: list[tuple[float, int, dict]] = []
        for idx, match in enumerate(matches):
            cand_title = (match.get("title") or "").strip()
            score = score_title_match(query, cand_title)
            if has_unrequested_sequel(query, cand_title):
                score -= 25.0
            if score >= 45.0:
                scored_matches.append((score, -idx, match))

        if not scored_matches:
            return {
                "status": "not_found",
                "source": "bookmyshow",
                "query": query,
                "city": city,
                "message": "No BookMyShow result passed strict title matching.",
                "matches": matches[:5],
            }

        scored_matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
        selected_match = scored_matches[0][2]
        for _, _, cand in scored_matches[:2]:
            if cand.get("city_url") and cand["city_url"] not in urls_to_try:
                urls_to_try.append(cand["city_url"])
            if cand.get("url") and cand["url"] not in urls_to_try:
                urls_to_try.append(cand["url"])

    last_status = None
    last_url = None
    details = None

    for candidate in urls_to_try:
        status_code, html_text, final_url = _fetch_html_with_headers(session, candidate)
        last_status = status_code
        last_url = final_url
        if status_code == 200:
            details = _extract_from_html(html_text, final_url)
            if details.get("banner_xxlarge") or details.get("poster_xlarge") or details.get("title"):
                break

    if details is None:
        return {
            "status": "error",
            "source": "bookmyshow",
            "url": last_url,
            "http_status": last_status,
            "matches": matches,
            "message": f"Failed to fetch movie page (HTTP {last_status}).",
        }

    if not details.get("poster_xlarge") and selected_match and selected_match.get("search_poster"):
        details["poster_fallback"] = selected_match["search_poster"]

    return {
        "status": "success",
        "source": "bookmyshow",
        "query": query,
        "city": city if query else None,
        "data": details,
        "matches": matches,
    }


def fetch_bookmyshow(
    url: str | None = None,
    query: str | None = None,
    city: str = DEFAULT_CITY,
    only_movies: bool = True,
) -> dict:
    if not url and not query:
        return {
            "status": "error",
            "source": "bookmyshow",
            "message": "Provide either 'url' or 'q' (movie name).",
        }

    proxy_configured = bool(_get_proxy_url())
    attempts = [True, False] if proxy_configured else [False]
    last_error = None

    for idx, use_proxy in enumerate(attempts):
        session = _create_session(use_proxy=use_proxy)
        try:
            res = _fetch_bookmyshow_with_session(
                session=session,
                url=url,
                query=query,
                city=city,
                only_movies=only_movies,
            )
            # If proxy attempt hit 403/503/HTTP error, allow direct attempt as fallback
            if (
                idx == 0
                and len(attempts) > 1
                and res.get("status") == "error"
                and res.get("http_status") in (403, 502, 503, None)
            ):
                last_error = res
                continue
            return res
        except Exception as exc:
            last_error = {
                "status": "error",
                "source": "bookmyshow",
                "url": url,
                "query": query,
                "message": str(exc),
            }
            if idx + 1 < len(attempts):
                continue
            return last_error
        finally:
            try:
                session.close()
            except Exception:
                pass

    return last_error or {
        "status": "error",
        "source": "bookmyshow",
        "url": url,
        "query": query,
        "message": "Unknown BookMyShow fetch error.",
    }
