"""
Cross-platform NexDrive, V-Cloud, FastDL, and HubCloud Bypasser
=============================================================
Shared by both the FastAPI server (`api/index.py`) and the Telegram bot.
Uses `curl_cffi` (with DNS 1.1.1.1/8.8.8.8) and `requests` fallback so it
works identically on Linux (Koyeb/Render/Heroku/VPS) and Windows.
"""

from concurrent.futures import ThreadPoolExecutor
import html
import re
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup
import requests as _stdlib_requests
from requests.adapters import HTTPAdapter

try:
    from curl_cffi import CurlOpt
    from curl_cffi import requests as _cffi_requests
except ImportError:
    CurlOpt = None
    _cffi_requests = None

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_STD_SESSION = _stdlib_requests.Session()
_ADAPTER = HTTPAdapter(pool_connections=30, pool_maxsize=50, max_retries=1)
_STD_SESSION.mount("https://", _ADAPTER)
_STD_SESSION.mount("http://", _ADAPTER)
_STD_SESSION.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
})


def _get_cffi_session(custom_dns: bool = False):
    if _cffi_requests is None:
        return None
    sess = _cffi_requests.Session(impersonate="chrome")
    if custom_dns and CurlOpt is not None:
        try:
            sess.curl.setopt(CurlOpt.IPRESOLVE, 1)
            sess.curl.setopt(CurlOpt.DNS_SERVERS, "1.1.1.1,8.8.8.8")
        except Exception:
            pass
    sess.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return sess


def _http_get_text(url: str, referer: str | None = None, timeout: int = 10) -> str:
    headers = {"Referer": referer} if referer else {}
    last_err = None
    try:
        resp = _STD_SESSION.get(url, headers=headers, timeout=timeout, allow_redirects=True)
        if resp.status_code < 400:
            return resp.text
        last_err = RuntimeError(f"HTTP {resp.status_code} at {url}")
    except Exception as exc:
        last_err = exc

    for custom_dns in (False, True):
        cffi = _get_cffi_session(custom_dns=custom_dns)
        if cffi is not None:
            try:
                resp = cffi.get(url, headers=headers, timeout=timeout, allow_redirects=True)
                resp.raise_for_status()
                return resp.text
            except Exception as exc:
                last_err = exc
            finally:
                cffi.close()

    raise last_err or RuntimeError(f"Failed to fetch {url}")


def fast_head_location(url: str, referer: str | None = None, timeout: int = 6) -> str | None:
    headers = {"Referer": referer} if referer else {}

    try:
        r = _STD_SESSION.head(url, headers=headers, allow_redirects=False, timeout=timeout)
        loc = r.headers.get("Location")
        if loc:
            return loc
    except Exception:
        pass

    cffi = _get_cffi_session(custom_dns=False)
    if cffi is not None:
        try:
            r = cffi.head(url, headers=headers, allow_redirects=False, timeout=timeout)
            loc = r.headers.get("Location") or r.headers.get("location")
            if loc:
                return loc
        except Exception:
            pass
        finally:
            cffi.close()
    return None


def _unwrap_dl_link(url: str | None) -> str | None:
    if not url:
        return None
    val = url.strip()
    if "dl.php" in val and "link=" in val:
        qs = parse_qs(urlparse(val).query)
        inner = qs.get("link", [None])[0]
        if inner and inner.startswith("http"):
            return inner
        cleaned = re.sub(r"^https?://[^/]+/dl\.php\?link=", "", val)
        if cleaned.startswith("http"):
            return cleaned
    return val


def resolve_hubcloud_direct(hubcloud_url: str, referer: str = "https://vcloud.beer/") -> str | None:
    loc1 = fast_head_location(hubcloud_url, referer=referer, timeout=6)
    if loc1:
        unwrapped1 = _unwrap_dl_link(loc1)
        if unwrapped1 and unwrapped1 != loc1:
            return unwrapped1
        loc2 = fast_head_location(loc1, referer=hubcloud_url, timeout=6)
        if loc2:
            return _unwrap_dl_link(loc2)
    return None


def resolve_fastdl_embed(embed_url: str, referer: str = "https://nexdrive.beer/") -> str | None:
    try:
        html_text = _http_get_text(embed_url, referer=referer, timeout=5)
        m = re.search(r'var\s+reurl\s*=\s*["\']([^"\']+)["\']', html_text)
        if m:
            reurl = m.group(1)
            direct = _unwrap_dl_link(reurl)
            if direct and direct != reurl:
                return direct
            m2 = re.search(r'https?://video-downloads\.googleusercontent\.com/[^\s"\'<>]+', reurl)
            if m2:
                return m2.group(0)

        # Direct googleusercontent link or /dl.php?link= redirect (e.g. fastdl.rest)
        m_g = re.search(r'https?://video-downloads\.googleusercontent\.com/[^\s"\'<>]+', html_text)
        if m_g:
            return m_g.group(0)
        m_dl = re.search(r'(?:https?://[^"\'\s<>]+)?/dl\.php\?link=([^"\'\s<>]+)', html_text)
        if m_dl:
            inner = _unwrap_dl_link(m_dl.group(0))
            return inner or m_dl.group(1)
    except Exception:
        pass
    return None


def resolve_vegadrive_url(url: str, referer: str = "https://mobilejsr.click/") -> dict:
    """Resolve `m-drive.lol` / `vegadrive.me` pages to direct / mirror links."""
    out = {"direct": None, "mirrors": {}}
    try:
        html_text = _http_get_text(url, referer=referer, timeout=10)
        soup = BeautifulSoup(html_text, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            low = href.lower()
            if "/d/" in low and "skydrop" in low:
                try:
                    sky_html = _http_get_text(href, referer=url, timeout=10)
                    m_abs = re.search(r'https?://[^"\'\s<>]*abscloud\.org/[^"\'\s<>]+', sky_html)
                    if m_abs:
                        out["direct"] = m_abs.group(0)
                except Exception:
                    pass
            elif "/d/" in low and "gofile" in low:
                loc = fast_head_location(href, referer=url, timeout=6)
                out["mirrors"]["gofile"] = loc or href
            elif "/d/" in low and "buzzheavier" in low:
                loc = fast_head_location(href, referer=url, timeout=6)
                out["mirrors"]["buzz"] = loc or href
    except Exception:
        pass
    return out


def extract_from_vcloud_fast(vcloud_url: str, referer: str = "https://nexdrive.beer/") -> dict:
    data = {
        "vcloud_url": vcloud_url,
        "file_title": None,
        "token_url": None,
        "google_direct_url": None,
        "fsl_url": None,
        "workers_url": None,
        "pixeldrain_url": None,
        "hubcloud_url": None,
        "file_size": None,
    }

    html_vc = None
    html_tok = None
    std_sess = _stdlib_requests.Session()
    std_sess.headers.update(_STD_SESSION.headers)
    try:
        r_vc = std_sess.get(vcloud_url, headers={"Referer": referer}, timeout=10, allow_redirects=True)
        if r_vc.status_code < 400:
            html_vc = r_vc.text
    except Exception:
        html_vc = None

    cffi_sess = None
    try:
        if not html_vc:
            cffi_sess = _get_cffi_session(custom_dns=False)
            if cffi_sess is None:
                std_sess.close()
                return data
            try:
                r_vc = cffi_sess.get(vcloud_url, headers={"Referer": referer}, timeout=10, allow_redirects=True)
                r_vc.raise_for_status()
                html_vc = r_vc.text
            except Exception:
                return data

        m_title = re.search(r"<title>([^<]+)</title>", html_vc)
        if m_title:
            data["file_title"] = html.unescape(m_title.group(1).strip())

        m_atob = re.search(r"atob\(atob\(['\"]([A-Za-z0-9+/=]+)['\"]\)\)", html_vc)
        if m_atob:
            try:
                decoded_1 = base64.b64decode(m_atob.group(1)).decode("utf-8")
                data["token_url"] = base64.b64decode(decoded_1).decode("utf-8")
            except Exception:
                return data
        else:
            # mcloud.best / similar mirrors use window.location.assign("/id?token=...")
            m_assign = re.search(r'window\.location\.assign\(["\']([^"\']+\?token=[^"\']+)["\']\)', html_vc)
            if not m_assign:
                return data
            data["token_url"] = urljoin(vcloud_url, m_assign.group(1).strip())

        active_sess = cffi_sess if cffi_sess is not None else std_sess
        try:
            r_tok = active_sess.get(data["token_url"], headers={"Referer": vcloud_url}, timeout=10, allow_redirects=True)
            r_tok.raise_for_status()
            html_tok = r_tok.text
        except Exception:
            return data
    finally:
        std_sess.close()
        if cffi_sess is not None:
            cffi_sess.close()

    m_sz = re.search(r'id=["\']size["\']>([^<]+)<', html_tok)
    if m_sz:
        data["file_size"] = m_sz.group(1).strip()

    m_fsl = re.search(r'href=["\'](https?://[^"\']*\.(?:r2\.dev|r2\.cloudflarestorage\.com)/[^"\']+)["\']', html_tok)
    if m_fsl:
        data["fsl_url"] = m_fsl.group(1).strip()

    m_wrk = re.search(r'href=["\'](https?://[^"\']*\.workers\.dev/[^"\']+)["\']', html_tok)
    if m_wrk:
        data["workers_url"] = m_wrk.group(1).strip()

    m_pxl = re.search(r'var\s+pxl\s*=\s*["\'](https?://[^"\']+)["\']', html_tok)
    if m_pxl:
        data["pixeldrain_url"] = m_pxl.group(1).strip()
    else:
        pxl_matches = re.findall(r'href=["\'](https?://pixeldrain\.(?:dev|com)/u/[^"\']+)["\']', html_tok)
        if pxl_matches:
            real_px = [p for p in pxl_matches if "negn6f" not in p]
            data["pixeldrain_url"] = (real_px or pxl_matches)[-1].strip()

    m_hub = re.search(r'href=["\'](https?://[^"\']*hubcloud[^"\']+)["\']', html_tok)
    if m_hub:
        data["hubcloud_url"] = m_hub.group(1).strip()
        if "dl.php" in data["hubcloud_url"]:
            data["google_direct_url"] = _unwrap_dl_link(data["hubcloud_url"])
        elif not data["fsl_url"]:
            direct = resolve_hubcloud_direct(data["hubcloud_url"], referer=vcloud_url)
            if direct:
                data["google_direct_url"] = _unwrap_dl_link(direct)
        if not data["google_direct_url"] and "gpdl" in data["hubcloud_url"]:
            data["google_direct_url"] = data["hubcloud_url"]

    if not data["google_direct_url"] and data["fsl_url"]:
        data["google_direct_url"] = data["fsl_url"]

    return data


def extract_nexdrive_page(nexdrive_url: str) -> tuple[str, bool, list[dict]]:
    try:
        html_text = _http_get_text(nexdrive_url, timeout=12)
    except Exception:
        return "NexDrive Download", False, []

    soup = BeautifulSoup(html_text, "html.parser")
    m_title = soup.title.string.strip() if soup.title and soup.title.string else "NexDrive File"
    page_title = html.unescape(m_title)

    content = soup.find("div", class_="entry-content") or soup
    is_series = False
    blocks = []
    current_heading = "Download Links"
    supported_domains = ("vcloud", "mcloud", "fastdl", "filebee", "filepress", "vegadrive", "m-drive", "hubcloud", "pixeldrain", "gdflix", "hubdrive", "gdtot")

    for el in content.find_all(["h3", "h4", "h5", "p"]):
        txt = el.get_text(strip=True)
        if any(k in txt.lower() for k in ["episode", "ep -", "ep-", "ep :", "episodes", "part"]):
            current_heading = txt
            is_series = True

        links = el.find_all("a", href=True)
        if links:
            found = []
            for a in links:
                href = a["href"].strip()
                label = a.get_text(strip=True)
                if any(dom in href.lower() for dom in supported_domains):
                    found.append({"label": label, "url": href})
            if found:
                blocks.append({"heading": current_heading, "links": found})

    if not blocks:
        all_links = []
        for a in content.find_all("a", href=True):
            href = a["href"].strip()
            if any(dom in href.lower() for dom in supported_domains):
                all_links.append({"label": a.get_text(strip=True), "url": href})
        if all_links:
            blocks.append({"heading": current_heading, "links": all_links})

    return page_title, is_series, blocks


def resolve_episode_block(block: dict, referer: str) -> dict:
    heading = block["heading"]
    links = block["links"]
    res = {
        "heading": heading,
        "file_title": None,
        "file_size": None,
        "direct_download_url": None,
        "vcloud_url": None,
        "fastdl_url": None,
        "mirrors": {},
    }

    for link_item in links:
        url = link_item["url"]
        low = url.lower()
        if "vcloud." in low or "mcloud." in low:
            res["vcloud_url"] = url
            vdata = extract_from_vcloud_fast(url, referer=referer)
            if vdata.get("file_title"):
                res["file_title"] = vdata["file_title"]
            if vdata.get("file_size"):
                res["file_size"] = vdata["file_size"]
            if vdata.get("google_direct_url"):
                res["direct_download_url"] = vdata["google_direct_url"]
            if vdata.get("fsl_url"):
                res["mirrors"]["fsl_r2"] = vdata["fsl_url"]
            if vdata.get("workers_url"):
                res["mirrors"]["workers"] = vdata["workers_url"]
            if vdata.get("pixeldrain_url"):
                res["mirrors"]["pixeldrain"] = vdata["pixeldrain_url"]
            if vdata.get("hubcloud_url"):
                res["mirrors"]["hubcloud"] = vdata["hubcloud_url"]

        elif "fastdl." in low and "embed" in low:
            res["fastdl_url"] = url
            direct = resolve_fastdl_embed(url, referer=referer)
            if direct and not res["direct_download_url"]:
                res["direct_download_url"] = direct

        elif "m-drive" in low or "vegadrive" in low:
            vd = resolve_vegadrive_url(url, referer=referer)
            if vd.get("direct") and not res["direct_download_url"]:
                res["direct_download_url"] = vd["direct"]
            for mk, mv in (vd.get("mirrors") or {}).items():
                res["mirrors"].setdefault(mk, mv)

        elif "filebee" in low or "filepress" in low:
            res["mirrors"]["filepress"] = url

        elif "gdtot" in low:
            res["mirrors"]["gdtot"] = url

        elif "pixeldrain" in low:
            res["mirrors"]["pixeldrain"] = url

        elif "gdflix" in low or "hubdrive" in low:
            res["mirrors"]["sharer"] = url

        elif "hubcloud" in low:
            res["mirrors"]["hubcloud"] = url
            direct = resolve_hubcloud_direct(url, referer=referer)
            if direct and not res["direct_download_url"]:
                res["direct_download_url"] = direct

    return res


def bypass_nexdrive_url(url: str) -> dict:
    """
    Bypass NexDrive, V-Cloud, FastDL, or HubCloud URL and return normalized structure.
    """
    target = (url or "").strip()
    if not target:
        return {"status": "error", "error": "Empty URL"}

    if "hubcloud." in target.lower():
        direct = resolve_hubcloud_direct(target)
        return {
            "status": "success" if direct else "not_found",
            "type": "hubcloud",
            "title": "HubCloud 10Gbps Direct Link",
            "url": target,
            "direct_download_url": direct,
        }

    if "fastdl." in target.lower() and "embed" in target.lower():
        direct = resolve_fastdl_embed(target)
        return {
            "status": "success" if direct else "not_found",
            "type": "fastdl_embed",
            "url": target,
            "direct_download_url": direct,
        }

    if "vcloud." in target.lower() or "mcloud." in target.lower():
        item = extract_from_vcloud_fast(target)
        return {
            "status": "success" if (item.get("google_direct_url") or item.get("fsl_url") or item.get("pixeldrain_url") or item.get("hubcloud_url")) else "not_found",
            "type": "mcloud" if "mcloud." in target.lower() else "vcloud",
            "title": item.get("file_title"),
            "size": item.get("file_size"),
            "vcloud_url": target,
            "direct_download_url": item.get("google_direct_url"),
            "mirrors": {
                "fsl_r2": item.get("fsl_url"),
                "pixeldrain": item.get("pixeldrain_url"),
                "hubcloud": item.get("hubcloud_url"),
            },
        }

    page_title, is_series, blocks = extract_nexdrive_page(target)
    if not blocks:
        return {
            "status": "not_found",
            "type": "nexdrive",
            "title": page_title,
            "url": target,
            "is_series": is_series,
            "total_items": 0,
            "episodes": [],
        }

    max_workers = min(12, len(blocks)) if len(blocks) > 1 else 1
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        resolved = list(executor.map(lambda b: resolve_episode_block(b, target), blocks))

    return {
        "status": "success",
        "type": "series" if is_series else "movie",
        "title": page_title,
        "url": target,
        "is_series": is_series,
        "total_items": len(resolved),
        "episodes": resolved,
    }


def extract_candidate_download_urls(bypass_result: dict) -> list[str]:
    """
    Collect candidate download URLs in priority order from a bypass_nexdrive_url() result.
    Priority: direct_download_url -> fsl_r2 -> pixeldrain -> hubcloud -> filepress -> sharer.
    """
    urls: list[str] = []

    def _add(u: str | None):
        if u and u not in urls:
            urls.append(u)

    _add(bypass_result.get("direct_download_url"))
    mirrors = bypass_result.get("mirrors") or {}
    for key in ("fsl_r2", "workers", "pixeldrain", "hubcloud", "gofile", "buzz", "filepress", "gdtot", "sharer"):
        _add(mirrors.get(key))

    for ep in bypass_result.get("episodes") or []:
        _add(ep.get("direct_download_url"))
        ep_mirrors = ep.get("mirrors") or {}
        for key in ("fsl_r2", "workers", "pixeldrain", "hubcloud", "gofile", "buzz", "filepress", "gdtot", "sharer"):
            _add(ep_mirrors.get(key))

    return urls
