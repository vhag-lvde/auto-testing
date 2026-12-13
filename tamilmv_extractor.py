import re
import time
from urllib.parse import quote_plus, urljoin
from bs4 import BeautifulSoup
import requests

from search_utils import build_fallback_queries, collect_multi_match_links, score_title_match

BASE_URL = "https://www.1tamilmv.fr"
SEARCH_API_URL = f"{BASE_URL}/search/api/search.php"

try:
    from curl_cffi import requests as _cffi_requests
except ImportError:
    _cffi_requests = None

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 16; Pixel 10) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/158.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "application/json,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    "Referer": f"{BASE_URL}/",
    "Upgrade-Insecure-Requests": "1",
}

_session = requests.Session()
_session.headers.update(DEFAULT_HEADERS)


def _fetch_response(url: str, params: dict | None = None, referer: str | None = None, timeout: int = 15, retries: int = 2):
    headers = dict(DEFAULT_HEADERS)
    if referer:
        headers["Referer"] = referer

    last_err = None
    for attempt in range(retries + 1):
        try:
            if _cffi_requests is not None:
                resp = _cffi_requests.get(
                    url,
                    params=params,
                    headers=headers,
                    impersonate="chrome124",
                    allow_redirects=True,
                    timeout=timeout,
                )
                return resp.status_code, str(resp.url), resp.text
            else:
                resp = _session.get(
                    url,
                    params=params,
                    headers=headers,
                    allow_redirects=True,
                    timeout=timeout,
                )
                resp.raise_for_status()
                return resp.status_code, str(resp.url), resp.text
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(0.7 * (attempt + 1))
    raise last_err


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _slugify_title(title: str) -> str:
    s = (title or "").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def build_topic_url(tid: int | str, title: str = "") -> str:
    slug = _slugify_title(title)
    if slug:
        return f"{BASE_URL}/index.php?/topic/{tid}-{slug}/"
    return f"{BASE_URL}/index.php?/topic/{tid}/"


def _score_item(query: str, item: dict) -> float:
    title = item.get("title") or ""
    base = score_title_match(query, title)
    if base <= 0:
        return 0.0
    if item.get("priority"):
        base += 3.0
    if item.get("is_direct"):
        base += 2.0
    return round(base, 2)


def _matches_tag(tag: str | None, item: dict) -> bool:
    if not tag:
        return True
    t = tag.strip().lower()
    if t in {"priority", "prio", "official", "official tmv post", "mod", "moderator"}:
        return bool(item.get("priority"))
    if t in {"direct", "direct link", "is_direct"}:
        return bool(item.get("is_direct"))
    if t in {"new", "is_new"}:
        return bool(item.get("is_new"))

    blob = " ".join([
        str(item.get("title") or ""),
        str(item.get("author") or ""),
        str(item.get("starter_role") or ""),
    ]).lower()
    return t in blob


def search_1tamilmv_api(
    query: str,
    tag: str | None = None,
    priority: int = 1,
    sort: str = "title_asc",
    page: int = 1,
    per_page: int = 25,
) -> dict:
    """
    Search JSON API (`search/api/search.php`) se results nikalta hai aur `tag` ke hisab se filter karta hai.
    """
    params = {
        "q": query.strip(),
        "priority": priority,
        "sort": sort,
        "page": page,
        "per_page": per_page,
    }
    _, _, raw_text = _fetch_response(
        SEARCH_API_URL,
        params=params,
        referer=f"{BASE_URL}/search/?q={quote_plus(query.strip())}",
    )

    import json
    payload = json.loads(raw_text)
    raw_results = payload.get("results") or []

    filtered = []
    for row in raw_results:
        if not _matches_tag(tag, row):
            continue
        tid = row.get("tid")
        title = _clean(row.get("title") or "")
        sc = _score_item(query, row)
        if sc < 25.0:
            continue
        filtered.append({
            "tid": tid,
            "title": title,
            "url": build_topic_url(tid, title),
            "author": row.get("author"),
            "replies": row.get("replies"),
            "views": row.get("views"),
            "priority": bool(row.get("priority")),
            "is_new": bool(row.get("is_new")),
            "is_direct": bool(row.get("is_direct")),
            "score": sc,
        })

    filtered.sort(key=lambda x: x["score"], reverse=True)
    return {
        "total": payload.get("total", len(raw_results)),
        "page": payload.get("page", page),
        "per_page": payload.get("per_page", per_page),
        "results": filtered,
    }


def extract_quality_magnets_from_html(html_text: str, final_url: str) -> dict:
    """
    Redirected topic page ke HTML se quality-wise `a.skyblue-button` magnet links nikalta hai.
    """
    soup = BeautifulSoup(html_text, "html.parser")
    h1 = soup.find("h1")
    page_title = _clean(h1.get_text(" ", strip=True)) if h1 else "1TamilMV Topic"

    post_body = (
        soup.select_one("div[data-role='commentContent'], article.ipsComment, .ipsType_richText, .cPost_contentWrap")
        or soup
    )

    entries = []
    current_quality = "General"

    for el in post_body.find_all(["strong", "a"]):
        if el.name == "strong":
            txt = _clean(el.get_text(" ", strip=True))
            if len(txt) > 10 and (
                txt.endswith(":")
                or ":" in txt
                or re.search(r"(4k|2160p|1080p|720p|480p|web-?dl|hdrip|hevc|x264|x265|gb|mb)", txt, re.I)
            ):
                current_quality = txt.rstrip(":").strip()

        elif el.name == "a":
            href = (el.get("href") or "").strip()
            classes = el.get("class") or []
            fileext = (el.get("data-fileext") or "").lower()

            if "skyblue-button" in classes or href.startswith("magnet:"):
                if entries and entries[-1]["quality"] == current_quality and not entries[-1]["magnet"]:
                    target = entries[-1]
                else:
                    target = {
                        "quality": current_quality,
                        "magnet": None,
                        "torrent_url": None,
                        "direct_link": None,
                    }
                    entries.append(target)

                if href.startswith("magnet:") and not target["magnet"]:
                    target["magnet"] = href

            elif fileext == "torrent" or ".torrent" in href.lower():
                if entries and entries[-1]["quality"] == current_quality and not entries[-1]["torrent_url"]:
                    entries[-1]["torrent_url"] = urljoin(BASE_URL, href)

            elif "download-button" in classes:
                if entries and entries[-1]["quality"] == current_quality and not entries[-1]["direct_link"]:
                    entries[-1]["direct_link"] = href

    skyblue_qualities = [e for e in entries if e["magnet"]]
    return {
        "page_title": page_title,
        "final_url": final_url,
        "qualities": skyblue_qualities,
    }


def extract_topic_magnets(topic_url: str, referer: str | None = None) -> dict:
    _, final_url, html_text = _fetch_response(
        topic_url,
        referer=referer or f"{BASE_URL}/search/",
    )
    return extract_quality_magnets_from_html(html_text, final_url=final_url)


def fetch_1tamilmv(query: str, tag: str | None = None, max_matches: int = 1) -> dict:
    search_data = search_1tamilmv_api(query=query, tag=tag)
    matches = search_data["results"]
    if not matches:
        for fb_q in build_fallback_queries(query):
            try:
                fb_data = search_1tamilmv_api(query=fb_q, tag=tag)
                re_ranked = [
                    {**m, "score": _score_item(query, m)}
                    for m in (fb_data.get("results") or [])
                ]
                re_ranked = [m for m in re_ranked if m["score"] >= 25.0]
                re_ranked.sort(key=lambda x: x["score"], reverse=True)
                if re_ranked:
                    matches = re_ranked
                    break
            except Exception:
                continue

    if not matches:
        return {
            "found": False,
            "query": query,
            "tag": tag,
            "top_match": None,
            "matches": [],
            "qualities": [],
        }

    top_match = matches[0]
    ref = f"{BASE_URL}/search/?q={quote_plus(query.strip())}"

    def _extract_tmv(topic_url: str):
        info = extract_topic_magnets(topic_url, referer=ref)
        return info.get("page_title"), info.get("qualities") or []

    page_title, all_qualities = collect_multi_match_links(query, matches, _extract_tmv, max_matches=max_matches)
    return {
        "found": True,
        "query": query,
        "tag": tag,
        "title": page_title or top_match["title"],
        "topic_url": top_match["url"],
        "resolved_url": top_match["url"],
        "top_match": top_match,
        "matches": matches[:5],
        "qualities": all_qualities,
    }
