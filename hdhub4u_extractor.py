"""
HDHub4u Search, Post Extractor & Bypasser
==========================================
Supports:
- Search via Pingora/Typesense API (`search.pingora.fyi`) + HTML fallback
- Movie & Series post scraping (`new18.hdhub4u.cl` / configurable `HDHUB4U_BASE_URL`)
- Bypassing:
  * `hubcdn.club` / `hubcdn.wiki` -> `r2.dev` / direct link
  * `hubdrive.blog` -> `hubcloud.mov` -> `gamerxyt.com/hubcloud.php` -> FSL/R2, 10Gbps, Pixeldrain, Buzz
  * `greenmotors.club` / `greenmotors.cc` / `gadgetsweb` (`s('o', ...)`) -> `hblinks.lol` -> HubCloud / HubDrive / HubCDN
"""

import base64
import codecs
import html
import json
import logging
import os
import re
from urllib.parse import parse_qs, unquote, urljoin, urlparse

logger = logging.getLogger("vegamovies.hdhub4u")

from bs4 import BeautifulSoup
import requests as _stdlib_requests

from search_utils import collect_multi_match_links, rank_search_results, score_title_match

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as _cffi_requests
except ImportError:
    CurlOpt = None
    _cffi_requests = None

try:
    import cloudscraper
except ImportError:
    cloudscraper = None

from nexdrive_bypasser import fast_head_location, resolve_hubcloud_direct

DEFAULT_HDHUB4U_URL = os.getenv("HDHUB4U_BASE_URL", "https://new18.hdhub4u.cl").rstrip("/")
PINGORA_SEARCH_URL = os.getenv(
    "HDHUB4U_SEARCH_API_URL",
    "https://search.pingora.fyi/collections/post/documents/search",
)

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
    "hubcdn",
    "hubdrive",
    "hubcloud",
    "greenmotors",
    "gadgetsweb",
    "hblinks",
    "cryptoinsights",
    "gamerxyt",
    "gdflix",
    "filepress",
    "filebee",
    "pixeldrain",
    "fuckingfast",
    "vcloud",
    "fastdl",
    "nexdrive",
    "gdtot",
)

_IGNORE_DOMAINS = (
    "whatsapp.com",
    "t.me",
    "telegram.",
    "imdb.com",
    "catimages.org",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "twitter.com",
    "instagram.com",
)


def _create_session(custom_dns: bool = False, impersonate: str = "chrome", use_proxy: bool = True):
    proxy_url = (
        (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None
        if use_proxy
        else None
    )
    if _cffi_requests is not None:
        sess = _cffi_requests.Session(impersonate=impersonate)
        if proxy_url:
            sess.proxies = {"http": proxy_url, "https": proxy_url}
        if custom_dns and CurlOpt is not None:
            try:
                sess.curl.setopt(CurlOpt.IPRESOLVE, 1)
                sess.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
            except Exception:
                pass
        # Keep curl_cffi's matching impersonated User-Agent & sec-ch-ua intact
        sess.headers.update({"Accept-Language": "en-US,en;q=0.9,hi;q=0.8"})
        return sess

    sess = _stdlib_requests.Session()
    if proxy_url:
        sess.proxies = {"http": proxy_url, "https": proxy_url}
    sess.headers.update(DEFAULT_HEADERS)
    return sess


def _query_pingora_api(search_url: str, params: dict, origin: str) -> dict | None:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": origin,
        "Referer": f"{origin}/search.html",
    }
    has_proxy = bool((os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip())
    attempts = [
        ("cffi_direct", lambda: _create_session(custom_dns=False, use_proxy=False)),
        ("cffi_direct_dns", lambda: _create_session(custom_dns=True, use_proxy=False)),
    ]
    if has_proxy:
        attempts.insert(0, ("cffi_proxy", lambda: _create_session(custom_dns=False, use_proxy=True)))

    for label, make_sess in attempts:
        sess = None
        try:
            sess = make_sess()
            resp = sess.get(search_url, params=params, headers=headers, timeout=15)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            logger.debug("HDHub4u Pingora attempt (%s) failed for %s: %s", label, search_url, exc)
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
    return None


def _discover_search_proxy_url(origin: str) -> str | None:
    for custom_dns in (False, True):
        try:
            sess = _create_session(custom_dns=custom_dns)
            r = sess.get(f"{origin}/search.html", timeout=12)
            m = re.search(r'proxyUrl\s*:\s*["\']([^"\']+)["\']', r.text)
            if m:
                return m.group(1).strip()
        except Exception:
            continue
    return None


def _score_title_match(query: str, title: str) -> float:
    return score_title_match(query, title)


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


def search_hdhub4u(
    query: str,
    page: int = 1,
    limit: int = 15,
    base_url: str | None = None,
) -> dict:
    """
    Search HDHub4u via `search.pingora.fyi` (Typesense proxy) with dynamic proxy discovery & clean HTML fallback.
    """
    q = (query or "").strip()
    origin = (base_url or os.getenv("HDHUB4U_BASE_URL") or DEFAULT_HDHUB4U_URL).strip().rstrip("/")
    if not q:
        return {"found": 0, "page": page, "base_url": origin, "results": []}

    params = {
        "q": q,
        "query_by": "post_title,category,stars,director,imdb_id",
        "query_by_weights": "4,2,2,2,4",
        "sort_by": "sort_by_date:desc",
        "limit": limit,
        "highlight_fields": "none",
        "use_cache": "true",
        "page": page,
    }

    payload = _query_pingora_api(PINGORA_SEARCH_URL, params=params, origin=origin)
    if payload is None:
        discovered_url = _discover_search_proxy_url(origin)
        if discovered_url and discovered_url != PINGORA_SEARCH_URL:
            payload = _query_pingora_api(discovered_url, params=params, origin=origin)

    results = []
    total_found = 0

    if payload is not None:
        total_found = int(payload.get("found") or 0)
        for hit in payload.get("hits") or []:
            doc = hit.get("document") or {}
            permalink = (doc.get("permalink") or "").strip()
            permalink_path = urlparse(permalink).path if permalink.startswith("http") else permalink
            post_url = urljoin(f"{origin}/", permalink_path.lstrip("/")) if permalink_path else None
            results.append(
                {
                    "id": str(doc.get("id") or ""),
                    "title": (doc.get("post_title") or "").strip(),
                    "url": post_url,
                    "permalink": permalink_path,
                    "imdb_id": doc.get("imdb_id"),
                    "poster": doc.get("post_thumbnail"),
                    "post_date": doc.get("post_date"),
                    "categories": doc.get("category") or [],
                    "stars": doc.get("stars") or [],
                    "director": doc.get("director") or [],
                }
            )
        ranked = rank_search_results(q, results)
        return {
            "found": total_found,
            "page": page,
            "base_url": origin,
            "results": ranked,
        }

    # Fallback: scrape homepage recent cards ONLY with strict title relevance scoring
    resp = None
    for sess in (_create_session(custom_dns=False), _stdlib_requests.Session(), _create_session(custom_dns=True)):
        try:
            r = sess.get(f"{origin}/", timeout=15, allow_redirects=True)
            r.raise_for_status()
            resp = r
            break
        except Exception:
            continue

    if resp is None:
        return {"found": 0, "page": page, "base_url": origin, "results": []}

    soup = BeautifulSoup(resp.text, "html.parser")
    seen_urls = set()
    scored_results = []
    for card in soup.select(".recent-movies li, article"):
        a = card.select_one("figcaption a[href], h2 a[href], h3 a[href], a[href]")
        if not a:
            continue
        title_el = card.select_one("figcaption, h2, h3, .movie-title, p")
        title = (title_el.get_text(" ", strip=True) if title_el else a.get_text(" ", strip=True)).strip()
        if not title:
            continue
        score = _score_title_match(q, title)
        if score <= 0:
            continue
        href = urljoin(f"{origin}/", a["href"].strip().lstrip("/"))
        if href in seen_urls:
            continue
        seen_urls.add(href)
        img = card.select_one("img")
        scored_results.append(
            (
                score,
                {
                    "id": None,
                    "title": title,
                    "url": href,
                    "permalink": urlparse(href).path,
                    "imdb_id": None,
                    "poster": (img.get("data-src") or img.get("src")) if img else None,
                    "post_date": None,
                    "categories": [],
                    "stars": [],
                    "director": [],
                },
            )
        )

    scored_results.sort(key=lambda pair: pair[0], reverse=True)
    results = [item for _, item in scored_results]
    return {
        "found": len(results),
        "page": page,
        "base_url": origin,
        "results": results,
    }


def extract_hdhub4u_links(url: str) -> tuple[str, list[dict]]:
    """
    Scrape an HDHub4u post page and return `(page_title, links_list)`.
    Uses `_safe_bypass_get` (`requests` -> `cloudscraper` -> `curl_cffi` + direct/proxy fallback)
    so BoringSSL/CDN resets on cloud IPs recover automatically.
    """
    origin = (os.getenv("HDHUB4U_BASE_URL") or DEFAULT_HDHUB4U_URL).strip().rstrip("/")
    target_url = (url or "").strip()
    try:
        resp = _safe_bypass_get(target_url, referer=f"{origin}/", timeout=20)
    except Exception:
        parsed = urlparse(target_url)
        fallback_url = urljoin(f"{origin}/", parsed.path.lstrip("/"))
        if fallback_url != target_url:
            resp = _safe_bypass_get(fallback_url, referer=f"{origin}/", timeout=20)
        else:
            raise

    soup = BeautifulSoup(resp.text, "html.parser")
    h1 = soup.find("h1")
    page_title = re.sub(r"^\W+", "", h1.get_text(" ", strip=True)) if h1 else "HDHub4u Post"

    container = soup.select_one("main, .page-body, .entry-content, article") or soup
    results = []
    seen = set()
    current_heading = None

    for el in container.find_all(["h3", "h4", "h5", "p", "a"]):
        text = el.get_text(" ", strip=True)
        if el.name in ["h3", "h4", "h5"]:
            if any(k in text.lower() for k in ["480p", "720p", "1080p", "2160p", "4k", "episode", "season", "ep"]):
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
            host_display = ".".join(p.capitalize() for p in host.split("."))
            label = text or current_heading or host_display
            q = detect_quality(f"{current_heading or ''} {label}")
            is_batch = any(b in label.lower() for b in ("zip", "pack", "batch", "complete"))
            heading_txt = current_heading or label
            is_series = any(k in heading_txt.lower() for k in ("episode", "season", "ep "))
            ltype = "batch_zip" if is_batch else ("episode" if is_series else "movie")

            results.append(
                {
                    "quality": q,
                    "server": label,
                    "type": ltype,
                    "heading": heading_txt,
                    "url": href,
                    "host": host_display,
                }
            )

    return page_title, results


def _decode_s_o_payload(encoded: str) -> str | None:
    """
    Decode GadgetsWeb / GreenMotors `s('o', '<encoded>')` payload:
    base64 -> base64 -> ROT13 -> base64 -> JSON({"o": "<base64 url>"})
    """
    try:
        step1 = base64.b64decode(encoded).decode("utf-8")
        step2 = base64.b64decode(step1).decode("utf-8")
        rot = codecs.decode(step2, "rot_13")
        raw_json = base64.b64decode(rot).decode("utf-8")
        data = json.loads(raw_json)
        target_b64 = data.get("o")
        if target_b64:
            return base64.b64decode(target_b64).decode("utf-8")
    except Exception:
        pass
    return None


def _safe_bypass_get(url: str, referer: str | None = None, timeout: int = 12):
    """
    Fetch bypasser/hoster pages safely across local and cloud (Koyeb/Render/Heroku) IPs:
    1. Standard `requests` (fast, pure Python, thread-safe)
    2. `cloudscraper` (handles Cloudflare JS challenges without breaking TLS headers)
    3. `curl_cffi` with matching native impersonation profiles (no UA mismatch)
    Supports optional `PROXY_URL` env var if datacenter IPs are blocked by WAF.
    """
    proxy_url = (os.getenv("PROXY_URL") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY") or "").strip() or None
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    std_headers = dict(DEFAULT_HEADERS)
    if referer:
        std_headers["Referer"] = referer

    last_err = None

    try:
        r = _stdlib_requests.get(url, headers=std_headers, proxies=proxies, timeout=timeout, allow_redirects=True)
        if r.status_code < 400:
            return r
        last_err = f"HTTP {r.status_code} at {url}"
    except Exception as exc:
        last_err = f"{type(exc).__name__} at {url}: {exc}"

    if cloudscraper is not None:
        try:
            scraper = cloudscraper.create_scraper()
            if proxies:
                scraper.proxies.update(proxies)
            cs_headers = {"Referer": referer} if referer else {}
            r = scraper.get(url, headers=cs_headers, timeout=timeout, allow_redirects=True)
            if r.status_code < 400:
                return r
            last_err = f"Cloudscraper HTTP {r.status_code} at {url}"
        except Exception as exc:
            last_err = f"Cloudscraper {type(exc).__name__} at {url}: {exc}"

    cffi_headers = {"Referer": referer} if referer else {}
    use_proxy_opts = [True, False] if proxy_url else [False]
    for use_proxy in use_proxy_opts:
        for imp, custom_dns in (("chrome", False), ("chrome124", False), ("safari17_0", False), ("chrome", True)):
            sess = _create_session(custom_dns=custom_dns, impersonate=imp, use_proxy=use_proxy)
            try:
                r = sess.get(url, headers=cffi_headers, timeout=timeout, allow_redirects=True)
                if r.status_code < 400:
                    return r
                last_err = f"HTTP {r.status_code} ({imp}) at {url}"
            except Exception as exc:
                last_err = f"{type(exc).__name__} ({imp}) at {url}: {exc}"
            finally:
                sess.close()

    raise RuntimeError(last_err or f"Failed to fetch {url}")


def _resolve_hubcdn(url: str, referer: str | None = None) -> dict:
    res = {
        "status": "not_found",
        "type": "hubcdn",
        "url": url,
        "direct_download_url": None,
        "mirrors": {},
    }
    try:
        r = _safe_bypass_get(url, referer=referer, timeout=12)
        m_reurl = re.search(r'var\s+reurl\s*=\s*["\']([^"\']+)["\']', r.text)
        if m_reurl:
            reurl = m_reurl.group(1)
            qs = parse_qs(urlparse(reurl).query)
            r_b64 = qs.get("r", [None])[0]
            if r_b64:
                decoded_dl = base64.b64decode(r_b64).decode("utf-8", errors="ignore")
                res["mirrors"]["hubcdn_dl"] = decoded_dl
                dl_qs = parse_qs(urlparse(decoded_dl).query)
                direct_link = dl_qs.get("link", [None])[0]
                if direct_link:
                    res["direct_download_url"] = unquote(direct_link)
                    res["status"] = "success"
                    return res

        # Direct HTML fallback if R2/CDN link appears on page
        m_r2 = re.search(r'https?://[^"\'\s<>]+\.(?:r2\.dev|r2\.cloudflarestorage\.com)/[^"\'\s<>]+', r.text)
        if m_r2:
            res["direct_download_url"] = m_r2.group(0)
            res["status"] = "success"
    except Exception as exc:
        res["status"] = "error"
        res["error"] = str(exc)
    return res


def _resolve_hubcloud_gamerxyt(url: str, referer: str | None = None) -> dict:
    res = {
        "status": "not_found",
        "type": "hubcloud",
        "title": None,
        "url": url,
        "direct_download_url": None,
        "mirrors": {},
    }

    try:
        r = _safe_bypass_get(url, referer=referer, timeout=12)
        soup = BeautifulSoup(r.text, "html.parser")
        if soup.title and soup.title.string:
            res["title"] = html.unescape(soup.title.string.strip())

        # If this is the /drive/... page, follow "Generate Direct Download Link" (gamerxyt.com/hubcloud.php)
        gen_url = None
        if "hubcloud.php" not in str(r.url):
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if "hubcloud.php" in href or "generate direct download" in a.get_text(" ", strip=True).lower():
                    gen_url = href
                    break
        else:
            gen_url = str(r.url)

        if not gen_url:
            return res

        r2 = _safe_bypass_get(gen_url, referer=str(r.url), timeout=12)
        s2 = BeautifulSoup(r2.text, "html.parser")

        fsl_urls = []
        pixel_urls = []
        gpdl_url = None
        buzz_url = None

        for a in s2.find_all("a", href=True):
            href = a["href"].strip()
            low = href.lower()
            txt = a.get_text(" ", strip=True).lower()
            if "r2.cloudflarestorage.com" in low or "r2.dev" in low:
                fsl_urls.append(href)
            elif "gpdl" in low or "10gbps" in txt:
                gpdl_url = href
            elif "pixeldrain" in low:
                pixel_urls.append(href)
            elif "fuckingfast" in low or "buzzheavier" in low or "buzz server" in txt:
                buzz_url = href
            elif "t3dl.php" in low:
                res["mirrors"]["t3_server"] = href

        if fsl_urls:
            res["direct_download_url"] = fsl_urls[0]
            res["mirrors"]["fsl_v2"] = fsl_urls[0]
            if len(fsl_urls) > 1:
                res["mirrors"]["fsl"] = fsl_urls[1]

        if gpdl_url:
            if not res["direct_download_url"]:
                resolved_gpdl = resolve_hubcloud_direct(gpdl_url, referer=gen_url) or gpdl_url
                res["mirrors"]["hubcloud_10gbps"] = resolved_gpdl
                res["direct_download_url"] = resolved_gpdl
            else:
                res["mirrors"]["hubcloud_10gbps"] = gpdl_url

        if pixel_urls:
            # Skip known placeholder negn6f if a real link is present
            real_px = [p for p in pixel_urls if "negn6f" not in p]
            res["mirrors"]["pixeldrain"] = (real_px or pixel_urls)[0]

        if buzz_url:
            res["mirrors"]["buzz"] = buzz_url

        if res["direct_download_url"] or res["mirrors"]:
            res["status"] = "success"
    except Exception as exc:
        res["status"] = "error"
        res["error"] = str(exc)

    return res


def _resolve_hubdrive(url: str, referer: str | None = None) -> dict:
    res = {
        "status": "not_found",
        "type": "hubdrive",
        "title": None,
        "url": url,
        "direct_download_url": None,
        "mirrors": {},
    }
    try:
        r = _safe_bypass_get(url, referer=referer, timeout=12)
        soup = BeautifulSoup(r.text, "html.parser")
        if soup.title and soup.title.string:
            res["title"] = html.unescape(soup.title.string.strip())

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            low = href.lower()
            if "hubcloud" in low and ("/drive/" in low or "hubcloud.php" in low):
                hc = _resolve_hubcloud_gamerxyt(href, referer=str(r.url))
                res["direct_download_url"] = hc.get("direct_download_url")
                res["mirrors"].update(hc.get("mirrors") or {})
                res["mirrors"]["hubcloud"] = href
                if res["direct_download_url"] or res["mirrors"]:
                    res["status"] = "success"
                return res
            elif "gdflix" in low:
                res["mirrors"]["gdflix"] = href
            elif "pixeldrain" in low:
                res["mirrors"]["pixeldrain"] = href
    except Exception as exc:
        res["status"] = "error"
        res["error"] = str(exc)
    return res


def _resolve_hblinks(url: str, referer: str | None = None) -> dict:
    res = {
        "status": "not_found",
        "type": "hblinks",
        "url": url,
        "direct_download_url": None,
        "mirrors": {},
        "sub_links": [],
    }
    try:
        r = _safe_bypass_get(url, referer=referer, timeout=12)
        soup = BeautifulSoup(r.text, "html.parser")
        sub_links = []
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            low = href.lower()
            if any(dom in low for dom in ("hubcloud", "hubdrive", "hubcdn", "gdflix", "pixeldrain", "filepress")):
                if href not in sub_links:
                    sub_links.append(href)
        res["sub_links"] = sub_links

        # Resolve priority: hubcloud -> hubcdn -> hubdrive
        ordered = (
            [u for u in sub_links if "hubcloud" in u.lower()]
            + [u for u in sub_links if "hubcdn" in u.lower()]
            + [u for u in sub_links if "hubdrive" in u.lower()]
        )
        for sub_u in ordered:
            sub_res = bypass_hdhub4u_url(sub_u, referer=str(r.url))
            if sub_res.get("direct_download_url") and not res["direct_download_url"]:
                res["direct_download_url"] = sub_res["direct_download_url"]
            for k, v in (sub_res.get("mirrors") or {}).items():
                res["mirrors"].setdefault(k, v)
            if res["direct_download_url"]:
                res["status"] = "success"
                break
        if not res["status"] == "success" and (res["mirrors"] or res["sub_links"]):
            res["status"] = "success"
    except Exception as exc:
        res["status"] = "error"
        res["error"] = str(exc)
    return res


def bypass_hdhub4u_url(url: str, referer: str | None = None) -> dict:
    """
    Bypass any HDHub4u intermediate/hoster link:
    - `greenmotors.*` / `gadgetsweb.*` / `cryptoinsights.*`
    - `hblinks.*`
    - `hubcdn.*`
    - `hubdrive.*`
    - `hubcloud.*` / `gamerxyt.*`
    """
    target = (url or "").strip()
    low = target.lower()

    if any(dom in low for dom in ("greenmotors.", "gadgetsweb.", "cryptoinsights.")):
        try:
            r = _safe_bypass_get(target, referer=referer or DEFAULT_HDHUB4U_URL, timeout=12)
            m_s = re.search(r"s\(\s*['\"]o['\"]\s*,\s*['\"]([A-Za-z0-9+/=]+)['\"]", r.text)
            if m_s:
                decoded_url = _decode_s_o_payload(m_s.group(1))
                if decoded_url:
                    nested = bypass_hdhub4u_url(decoded_url, referer=str(r.url))
                    nested["redirector_url"] = target
                    nested["decoded_url"] = decoded_url
                    return nested
            return {"status": "not_found", "type": "redirector", "url": target}
        except Exception as exc:
            return {"status": "error", "type": "redirector", "url": target, "error": str(exc)}

    if "hblinks." in low:
        return _resolve_hblinks(target, referer=referer)

    if "hubcdn." in low:
        return _resolve_hubcdn(target, referer=referer)

    if "hubdrive." in low:
        return _resolve_hubdrive(target, referer=referer)

    if "hubcloud." in low or "gamerxyt." in low:
        if "gpdl" in low:
            direct = resolve_hubcloud_direct(target, referer=referer or "https://hubcloud.mov/")
            return {
                "status": "success" if direct else "not_found",
                "type": "hubcloud_gpdl",
                "url": target,
                "direct_download_url": direct or target,
            }
        return _resolve_hubcloud_gamerxyt(target, referer=referer)

    # Generic fallback check for redirect Location
    loc = fast_head_location(target, referer=referer)
    if loc and loc != target:
        return bypass_hdhub4u_url(loc, referer=target)

    return {"status": "not_found", "type": "unknown", "url": target}


def extract_hdhub4u_candidate_urls(bypass_result: dict) -> list[str]:
    """Return ordered direct/mirror URLs from a `bypass_hdhub4u_url()` result."""
    urls: list[str] = []

    def _add(u: str | None):
        if u and u.startswith("http") and u not in urls:
            urls.append(u)

    _add(bypass_result.get("direct_download_url"))
    mirrors = bypass_result.get("mirrors") or {}
    for key in ("fsl_v2", "fsl", "hubcloud_10gbps", "hubcdn_dl", "pixeldrain", "buzz", "gdflix", "t3_server", "hubcloud"):
        _add(mirrors.get(key))
    for sub_u in bypass_result.get("sub_links") or []:
        _add(sub_u)
    return urls


def fetch_hdhub4u(
    query: str | None = None,
    url: str | None = None,
    page: int = 1,
    extract_top: bool = True,
    max_matches: int = 1,
) -> dict:
    """
    Unified search + extraction helper for HDHub4u.
    """
    if url:
        page_title, links = extract_hdhub4u_links(url.strip())
        qualities_seen = []
        for item in links:
            q = item["quality"]
            if q not in qualities_seen and q != "Other":
                qualities_seen.append(q)
        return {
            "found": bool(links),
            "source": "hdhub4u",
            "title": page_title,
            "url": url.strip(),
            "qualities_available": qualities_seen,
            "total_links": len(links),
            "links": links,
        }

    search_data = search_hdhub4u(query=query or "", page=page)
    matches = search_data["results"]
    if not matches:
        return {
            "found": False,
            "source": "hdhub4u",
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
        extracted_title, links = collect_multi_match_links(query or "", matches, extract_hdhub4u_links, max_matches=max_matches)
        if extracted_title:
            page_title = extracted_title
        for item in links:
            q = item["quality"]
            if q not in qualities_seen and q != "Other":
                qualities_seen.append(q)

    return {
        "found": True,
        "source": "hdhub4u",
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
