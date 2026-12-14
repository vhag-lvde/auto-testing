"""
CineVood Search, Post Extractor & Bypasser
==========================================
Supports:
- WordPress Search (`https://cinevood.college/?s=<query>`)
- Movie & Series post scraping (`mobilejsr.click/genxfm...`, `nexdrive`, `vcloud`, `fastdl`, `filebee`, etc.)
- Bypassing `mobilejsr.click` / `fastdl.rest` / `vcloud` / `hubcloud` / `hubdrive` / `hubcdn`
"""

import logging
import os
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import requests as _stdlib_requests

try:
    import cloudscraper
except ImportError:
    cloudscraper = None

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as _cffi_requests
except ImportError:
    CurlOpt = None
    _cffi_requests = None

from hdhub4u_extractor import bypass_hdhub4u_url, extract_hdhub4u_candidate_urls
from search_utils import build_fallback_queries, collect_multi_match_links, rank_search_results
from nexdrive_bypasser import bypass_nexdrive_url, extract_candidate_download_urls

logger = logging.getLogger("vegamovies.cinevood")

DEFAULT_CINEVOOD_URL = os.getenv("CINEVOOD_BASE_URL", "https://cinevood.college").rstrip("/")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
}

_DOWNLOAD_DOMAINS = (
    "mobilejsr",
    "nexdrive",
    "howblogs",
    "vcloud",
    "hubdrive",
    "hubcloud",
    "hubcdn",
    "gdtot",
    "filepress",
    "filebee",
    "gdflix",
    "kolop",
    "fastdl",
    "filecrypt",
    "pixeldrain",
    "dropgalaxy",
)

_IGNORE_DOMAINS = (
    "whatsapp.com",
    "t.me",
    "telegram.",
    "imdb.com",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "twitter.com",
    "instagram.com",
)


def _fetch_html(url: str, params: dict | None = None, referer: str | None = None, timeout: int = 15) -> tuple[str, str]:
    proxy_url = (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None
    proxy_list = [{"http": proxy_url, "https": proxy_url}, None] if proxy_url else [None]
    headers = dict(DEFAULT_HEADERS)
    if referer:
        headers["Referer"] = referer

    last_err = None

    for proxies in proxy_list:
        if _cffi_requests is not None:
            for custom_dns in (False, True):
                sess = _cffi_requests.Session(impersonate="chrome")
                try:
                    if proxies:
                        sess.proxies = proxies
                    if custom_dns and CurlOpt is not None:
                        try:
                            sess.curl.setopt(CurlOpt.IPRESOLVE, 1)
                            sess.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
                        except Exception:
                            pass
                    r = sess.get(url, params=params, headers={"Referer": referer} if referer else {}, timeout=timeout, allow_redirects=True)
                    if r.status_code < 400 and r.text:
                        return str(r.url), r.text
                    last_err = f"HTTP {r.status_code} at {url}"
                except Exception as exc:
                    last_err = exc
                finally:
                    sess.close()

        try:
            r = _stdlib_requests.get(url, params=params, headers=headers, proxies=proxies, timeout=timeout, allow_redirects=True)
            if r.status_code < 400 and r.text:
                return str(r.url), r.text
            last_err = f"HTTP {r.status_code} at {url}"
        except Exception as exc:
            last_err = exc

        if cloudscraper is not None:
            try:
                scraper = cloudscraper.create_scraper()
                if proxies:
                    scraper.proxies.update(proxies)
                r = scraper.get(url, params=params, headers={"Referer": referer} if referer else {}, timeout=timeout, allow_redirects=True)
                if r.status_code < 400 and r.text:
                    return str(r.url), r.text
                last_err = f"Cloudscraper HTTP {r.status_code} at {url}"
            except Exception as exc:
                last_err = exc

    raise RuntimeError(str(last_err or f"Failed to fetch {url}"))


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


def _parse_cinevood_articles(html_text: str, origin: str) -> list[dict]:
    soup = BeautifulSoup(html_text, "html.parser")
    results = []
    seen_urls = set()

    for art in soup.select("article"):
        a_main = art.select_one("a#featured-thumbnail[href], h2 a[href], h3 a[href], .title a[href], a[href]")
        if not a_main:
            continue

        href = urljoin(f"{origin}/", a_main["href"].strip())
        if href in seen_urls:
            continue
        if "/category/" in href or "/tag/" in href:
            continue
        seen_urls.add(href)

        title = (a_main.get("title") or "").strip()
        if not title:
            title_el = art.select_one("h2, h3, .title a, header a")
            title = title_el.get_text(" ", strip=True) if title_el else ""
        if not title:
            img_el = art.select_one("img")
            if img_el:
                title = (img_el.get("title") or img_el.get("alt") or "").strip()

        img = art.select_one("img")
        poster = (img.get("data-src") or img.get("src")) if img else None
        date_el = art.select_one(".thetime, time, .date")
        post_date = date_el.get_text(" ", strip=True) if date_el else None

        classes = art.get("class") or []
        categories = [c.replace("category-", "").replace("-", " ").title() for c in classes if c.startswith("category-")]
        post_id = None
        for c in classes:
            if c.startswith("post-") and c[5:].isdigit():
                post_id = c[5:]
                break

        results.append(
            {
                "id": post_id,
                "title": title or "CineVood Post",
                "url": href,
                "permalink": urlparse(href).path,
                "poster": poster,
                "post_date": post_date,
                "categories": categories,
            }
        )

    return results


def search_cinevood(query: str, page: int = 1, base_url: str | None = None) -> dict:
    """
    Search CineVood (`https://cinevood.college/?s=<query>`) with fuzzy fallback and relevance ranking.
    """
    q = (query or "").strip()
    origin = (base_url or os.getenv("CINEVOOD_BASE_URL") or DEFAULT_CINEVOOD_URL).strip().rstrip("/")
    if not q:
        return {"found": 0, "page": page, "base_url": origin, "results": []}

    search_url = f"{origin}/page/{page}/" if page > 1 else f"{origin}/"
    final_url, html_text = _fetch_html(search_url, params={"s": q}, referer=f"{origin}/", timeout=15)

    parsed_final = urlparse(final_url)
    if parsed_final.scheme and parsed_final.netloc:
        origin = f"{parsed_final.scheme}://{parsed_final.netloc}"

    results = rank_search_results(q, _parse_cinevood_articles(html_text, origin))

    if not results and page == 1:
        for fb_q in build_fallback_queries(q):
            try:
                _, fb_html = _fetch_html(f"{origin}/", params={"s": fb_q}, referer=f"{origin}/", timeout=12)
                fb_items = rank_search_results(q, _parse_cinevood_articles(fb_html, origin), min_score=30.0)
                if fb_items:
                    results = fb_items
                    break
            except Exception:
                continue

    if not results and page == 1:
        try:
            _, home_html = _fetch_html(f"{origin}/", referer=f"{origin}/", timeout=12)
            results = rank_search_results(q, _parse_cinevood_articles(home_html, origin), min_score=32.0)
        except Exception:
            pass

    return {
        "found": len(results),
        "page": page,
        "base_url": origin,
        "results": results,
    }


def extract_cinevood_links(url: str) -> tuple[str, list[dict]]:
    """
    Scrape a CineVood movie/series post page and return `(page_title, links_list)`.
    """
    _, html_text = _fetch_html(url.strip(), timeout=20)
    soup = BeautifulSoup(html_text, "html.parser")

    entry = soup.select_one("div.entry-content, div.thecontent, article, main") or soup
    page_title_tag = soup.find("h1", class_="title") or soup.find("h1")
    page_title = page_title_tag.get_text(" ", strip=True) if page_title_tag else "CineVood Post"

    results = []
    seen = set()
    current_heading = None

    for el in entry.find_all(["h3", "h4", "h5", "p", "a"]):
        text = el.get_text(" ", strip=True)

        if el.name in ["h3", "h4", "h5"]:
            if any(q in text.lower() for q in ["480p", "720p", "1080p", "2160p", "4k", "season", "episode"]):
                current_heading = text

        elif el.name == "a" and el.get("href"):
            href = el["href"].strip()
            low = href.lower()
            if not low.startswith("http"):
                continue
            if any(ign in low for ign in _IGNORE_DOMAINS):
                continue
            if not any(dom in low for dom in _DOWNLOAD_DOMAINS):
                continue
            if href in seen:
                continue
            seen.add(href)

            host = urlparse(href).netloc
            host_display = ".".join(part.capitalize() for part in host.split("."))
            btn_label = re.sub(r"^[^\w\[]+", "", text).strip()
            if not btn_label or btn_label.lower() in {"link", "click here"}:
                btn_label = host_display

            heading_text = current_heading or btn_label
            q = detect_quality(f"{heading_text} {btn_label}")
            is_batch = any(b in btn_label.lower() for b in ("batch", "zip", "pack"))
            is_series = "season" in heading_text.lower() or "episode" in heading_text.lower()
            link_type = "batch_zip" if is_batch else ("episode" if is_series else "movie")

            results.append(
                {
                    "quality": q,
                    "server": btn_label,
                    "type": link_type,
                    "heading": heading_text,
                    "url": href,
                    "host": host_display,
                }
            )

    return page_title, results


def bypass_cinevood_url(url: str, quality: str | None = None) -> dict:
    """
    Bypass CineVood post URLs (auto-extracting links first) OR CineVood hosters
    (`mobilejsr`, `nexdrive`, `mcloud`, `vcloud`, `fastdl`, `hubcloud`, `hubdrive`, `hubcdn`).
    """
    target = (url or "").strip()
    low = target.lower()

    # If caller passed a CineVood post page URL directly, extract & bypass the best/matching link
    if "cinevood" in low:
        page_title, links = extract_cinevood_links(target)
        if not links:
            return {
                "status": "not_found",
                "type": "cinevood_post",
                "title": page_title,
                "url": target,
                "available_links": [],
                "candidate_urls": [],
            }

        chosen = links[0]
        if quality:
            q_low = quality.strip().lower()
            matched = [item for item in links if q_low in (item.get("quality") or "").lower() or q_low in (item.get("heading") or "").lower()]
            if matched:
                chosen = matched[0]

        nested = bypass_cinevood_url(chosen["url"])
        return {
            "status": nested.get("status") or "not_found",
            "type": "cinevood_post",
            "post_title": page_title,
            "post_url": target,
            "selected_link": chosen,
            "available_links": links,
            "bypassed": nested,
            "candidate_urls": nested.get("candidate_urls") or [],
        }

    if any(dom in low for dom in ("hubcdn.", "hubdrive.", "greenmotors.", "gadgetsweb.", "hblinks.", "cryptoinsights.", "gamerxyt.")) or (
        "hubcloud." in low and ("/drive/" in low or "hubcloud.php" in low)
    ):
        res = bypass_hdhub4u_url(target)
        res["candidate_urls"] = extract_hdhub4u_candidate_urls(res)
        return res

    res = bypass_nexdrive_url(target)
    res["candidate_urls"] = extract_candidate_download_urls(res)
    return res


def fetch_cinevood(
    query: str | None = None,
    url: str | None = None,
    page: int = 1,
    extract_top: bool = True,
    max_matches: int = 1,
) -> dict:
    """
    Unified search + extraction helper for CineVood.
    """
    if url:
        page_title, links = extract_cinevood_links(url.strip())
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
            "source": "cinevood",
            "title": page_title,
            "url": url.strip(),
            "qualities_available": qualities_seen,
            "total_links": len(links),
            "results": links,
            "batch_zip_links": batch_zip,
        }

    search_data = search_cinevood(query=query or "", page=page)
    matches = search_data["results"]
    if not matches:
        return {
            "found": False,
            "source": "cinevood",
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
        extracted_title, links = collect_multi_match_links(query or "", matches, extract_cinevood_links, max_matches=max_matches)
        if extracted_title:
            page_title = extracted_title
        for item in links:
            q = item["quality"]
            if q not in qualities_seen and q != "Other":
                qualities_seen.append(q)

    return {
        "found": True,
        "source": "cinevood",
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
