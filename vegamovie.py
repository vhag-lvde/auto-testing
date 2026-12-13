"""
VegaMovies Search & Download Link Extractor
===========================================
Usage: python vegamovie.py <vegamovies-url>

Searches VegaMovies via its search endpoint and scrapes movie/series pages
to extract download links grouped by quality and server (G-Direct, V-Cloud, Batch/Zip).
"""

import os
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import requests as _stdlib_requests
from bs4 import BeautifulSoup

from search_utils import build_fallback_queries, collect_multi_match_links, rank_search_results

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as _cffi_requests
except ImportError:
    CurlOpt = None
    _cffi_requests = None


DEFAULT_VEGAMOVIES_URL = os.getenv("VEGAMOVIES_BASE_URL", "https://vegamovies.lease").rstrip("/")
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
}

_ORIGIN_CACHE: dict[str, tuple[str, float]] = {}
_ORIGIN_TTL_SECONDS = 900


def _create_session(custom_dns: bool = False):
    if _cffi_requests is not None:
        session = _cffi_requests.Session(impersonate="chrome")
        if custom_dns and CurlOpt is not None:
            try:
                session.curl.setopt(CurlOpt.IPRESOLVE, 1)
                session.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
            except Exception:
                pass
        session.headers.update(DEFAULT_HEADERS)
        return session

    session = _stdlib_requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    return session


def _resolve_origin(base_url: str | None = None) -> str:
    target = (base_url or os.getenv("VEGAMOVIES_BASE_URL") or DEFAULT_VEGAMOVIES_URL).strip().rstrip("/")
    now = time.time()
    cached = _ORIGIN_CACHE.get(target)
    if cached and (now - cached[1]) < _ORIGIN_TTL_SECONDS:
        return cached[0]

    for sess in (_create_session(custom_dns=False), _stdlib_requests.Session(), _create_session(custom_dns=True)):
        try:
            resp = sess.get(f"{target}/?s=test", timeout=15, allow_redirects=True)
            parsed = urlparse(str(resp.url))
            if parsed.scheme and parsed.netloc:
                origin = f"{parsed.scheme}://{parsed.netloc}"
                _ORIGIN_CACHE[target] = (origin, now)
                return origin
        except Exception:
            continue
    return target


def detect_quality(text: str) -> str:
    t = (text or "").lower()
    if "2160p" in t or "4k" in t:
        return "2160p 4K"
    if "1080p" in t:
        return "1080p"
    if "720p" in t:
        return "720p"
    if "480p" in t:
        return "480p"
    return "Other"


def _run_vegamovies_single_search(session, origin: str, search_term: str, page: int) -> tuple[int, list[dict]]:
    results = []
    total_found = 0
    try:
        resp = session.get(
            f"{origin}/ts-search.php",
            params={"q": search_term, "page": page},
            headers={"Accept": "application/json, text/plain, */*", "Referer": f"{origin}/search.html"},
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
        total_found = int(payload.get("found") or 0)
        for hit in payload.get("hits") or []:
            doc = hit.get("document") or {}
            permalink = (doc.get("permalink") or "").strip()
            post_url = urljoin(f"{origin}/", permalink.lstrip("/")) if permalink else None
            results.append(
                {
                    "id": str(doc.get("id") or ""),
                    "title": (doc.get("post_title") or "").strip(),
                    "url": post_url,
                    "permalink": permalink,
                    "imdb_id": doc.get("imdb_id"),
                    "poster": doc.get("post_thumbnail"),
                    "post_date": doc.get("post_date"),
                    "categories": doc.get("category") or [],
                }
            )
    except Exception:
        resp = session.get(f"{origin}/", params={"s": search_term}, timeout=15, allow_redirects=True)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        seen_urls = set()
        for article in soup.select("article, .post-cards .post-card"):
            a = article.select_one("h2 a, h3 a, .entry-title a, a[href]")
            if not a or not a.get("href"):
                continue
            href = urljoin(f"{origin}/", a["href"].strip())
            if href in seen_urls:
                continue
            seen_urls.add(href)
            title_el = article.select_one("h2, h3, .entry-title")
            title = (title_el.get_text(" ", strip=True) if title_el else a.get_text(" ", strip=True)).strip()
            img = article.select_one("img")
            poster = (img.get("data-src") or img.get("src")) if img else None
            results.append(
                {
                    "id": None,
                    "title": title,
                    "url": href,
                    "permalink": urlparse(href).path,
                    "imdb_id": None,
                    "poster": poster,
                    "post_date": None,
                    "categories": [],
                }
            )
        total_found = len(results)
    return total_found, results


def search_vegamovies(query: str, page: int = 1, base_url: str | None = None) -> dict:
    """
    Search VegaMovies via ts-search.php (with HTML + fuzzy fallback) and return ranked matching posts.
    """
    q = (query or "").strip()
    if not q:
        return {"found": 0, "page": page, "base_url": base_url or DEFAULT_VEGAMOVIES_URL, "results": []}

    origin = _resolve_origin(base_url)
    session = _create_session()

    total_found, raw_results = _run_vegamovies_single_search(session, origin, q, page)
    results = rank_search_results(q, raw_results)

    if not results and page == 1:
        for fb_q in build_fallback_queries(q):
            try:
                _, fb_raw = _run_vegamovies_single_search(session, origin, fb_q, 1)
                fb_ranked = rank_search_results(q, fb_raw, min_score=30.0)
                if fb_ranked:
                    results = fb_ranked
                    total_found = len(results)
                    break
            except Exception:
                continue

    return {
        "found": total_found if results else 0,
        "page": page,
        "base_url": origin,
        "results": results,
    }


def extract_download_links(url: str) -> tuple[str, list[dict]]:
    """
    Scrape a VegaMovies page and extract download links with quality and server info.
    Returns: page_title, results_list
    """
    session = _create_session()
    response = session.get(url, timeout=20, allow_redirects=True)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    entry = soup.select_one("div.entry-content, main.page-body, article.post-content") or soup

    page_title_tag = soup.find("h1", class_="post-title") or soup.find("h1")
    page_title = page_title_tag.get_text(strip=True) if page_title_tag else "VegaMovies Post"

    results = []
    current_heading = None
    download_domains = [
        "nexdrive", "howblogs", "vcloud", "hubdrive", "gdtot",
        "filepress", "gdflix", "kolop", "fastdl", "filecrypt",
        "ouo", "shrinkme",
    ]

    for el in entry.find_all(["h3", "h4", "h5", "a"]):
        text = el.get_text(strip=True)

        if el.name in ["h3", "h4", "h5"]:
            if any(q in text.lower() for q in ["480p", "720p", "1080p", "2160p", "4k", "season", "episode"]):
                if any(q in text for q in ["WEB-DL", "WEB", "HDRip", "BluRay", "BRRip", "WEBRip", "MB]", "GB]", "x264", "x265", "HEVC", "Season", "Episode"]):
                    current_heading = text

        if el.name == "a" and el.get("href"):
            href = el["href"].strip()
            if any(domain in href.lower() for domain in download_domains):
                host = urlparse(href).netloc
                host_display = ".".join(part.capitalize() for part in host.split("."))

                btn_label = re.sub(r"^[^\w\[]+", "", text).strip()
                if not btn_label or btn_label.lower() in ["link", "click here"]:
                    btn_label = host_display

                q = detect_quality(current_heading or text)
                is_batch = any(b in btn_label.lower() for b in ["batch", "zip"])
                heading_text = current_heading or "Download"
                is_series = "season" in heading_text.lower() or "episode" in heading_text.lower()
                link_type = "batch_zip" if is_batch else ("episode" if is_series else "movie")

                results.append({
                    "quality": q,
                    "server": btn_label,
                    "type": link_type,
                    "heading": heading_text,
                    "url": href,
                    "host": host_display,
                })

    return page_title, results


def fetch_vegamovies(
    query: str | None = None,
    url: str | None = None,
    page: int = 1,
    extract_top: bool = True,
    max_matches: int = 1,
) -> dict:
    """
    Unified search + extraction helper for VegaMovies.
    """
    if url:
        page_title, links = extract_download_links(url.strip())
        qualities_seen = []
        batch_zip = []
        for item in links:
            q = item["quality"]
            if q not in qualities_seen and q != "Other":
                qualities_seen.append(q)
            if item["type"] == "batch_zip":
                batch_zip.append(item)
        return {
            "found": bool(links),
            "source": "vegamovies",
            "title": page_title,
            "url": url.strip(),
            "qualities_available": qualities_seen,
            "total_links": len(links),
            "results": links,
            "batch_zip_links": batch_zip,
        }

    search_data = search_vegamovies(query=query or "", page=page)
    matches = search_data["results"]
    if not matches:
        return {
            "found": False,
            "source": "vegamovies",
            "query": query,
            "page": page,
            "total_found": 0,
            "base_url": search_data["base_url"],
            "top_match": None,
            "matches": [],
            "links": [],
            "qualities_available": [],
        }

    top = matches[0]
    links = []
    page_title = top.get("title")
    qualities_seen = []
    if extract_top:
        extracted_title, links = collect_multi_match_links(query or "", matches, extract_download_links, max_matches=max_matches)
        if extracted_title:
            page_title = extracted_title
        for item in links:
            q = item["quality"]
            if q not in qualities_seen and q != "Other":
                qualities_seen.append(q)

    return {
        "found": True,
        "source": "vegamovies",
        "query": query,
        "page": page,
        "total_found": search_data["found"],
        "base_url": search_data["base_url"],
        "title": page_title,
        "top_match": top,
        "matches": matches,
        "qualities_available": qualities_seen,
        "total_links": len(links),
        "links": links,
    }


def format_output(page_title, results):
    """Format results grouped by quality and server."""
    if not results:
        print("No download links found on this page.")
        return

    print(f"\n{'=' * 80}")
    print(f" {page_title}")
    print(f"{'=' * 80}\n")

    current_q = None
    for item in results:
        q = item["quality"]
        heading = item["heading"]
        server = item["server"]
        url = item["url"]
        ltype = item["type"]

        if q != current_q:
            current_q = q
            print(f"\n--- Quality: {current_q} ---")

        type_badge = " [BATCH/ZIP]" if ltype == "batch_zip" else ""
        print(f"  [{heading} | {server}{type_badge}]({url})")


def main():
    if len(sys.argv) < 2:
        print("Usage: python vegamovie.py <vegamovies-url>")
        print("Example: python vegamovie.py https://vegamovies.lease/download-helluva-boss-season-1-3-hindi-dubbed-series-480p-720p-1080p-web-dl/")
        sys.exit(1)

    url = sys.argv[1]

    try:
        page_title, results = extract_download_links(url)
        format_output(page_title, results)
    except Exception as e:
        print(f"Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
