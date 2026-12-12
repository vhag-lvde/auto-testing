"""
NexDrive & VCloud Fast Link Extractor (High Speed / Turbo)
===========================================================
Supports:
- Single Movies & Web Series (All episodes: Ep 1, Ep 2, ... Ep N)
- NexDrive pages with V-Cloud links
- NexDrive pages with FastDL (G-Direct [Instant]) links
- NexDrive pages with Filepress / Filebee mirrors
- Direct V-Cloud links
- Direct HubCloud links
- Fast parallel extraction across all episodes

Usage:
    python nexdrive_extractor.py <url>
    python nexdrive_extractor.py
"""

import sys
import os
import re
import html
import time
import base64
import subprocess
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor
import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

session = requests.Session()
adapter = HTTPAdapter(pool_connections=30, pool_maxsize=50, max_retries=1)
session.mount("https://", adapter)
session.mount("http://", adapter)
session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
})


def fast_head_location(url, referer=None, timeout=5):
    """Get redirect location header using HEAD without downloading body."""
    headers = {}
    if referer:
        headers["Referer"] = referer

    try:
        r = session.head(url, headers=headers, allow_redirects=False, timeout=timeout)
        loc = r.headers.get("Location")
        if loc:
            return loc
    except Exception:
        pass

    # Fallback with curl -I
    cmd = ["curl.exe", "-s", "-I", "-A", USER_AGENT]
    if referer:
        cmd.extend(["-H", f"Referer: {referer}"])
    cmd.append(url)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=6, encoding="utf-8", errors="ignore")
        m = re.search(r"^location:\s*(.+)$", res.stdout, re.IGNORECASE | re.MULTILINE)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return None


def resolve_hubcloud_direct(hubcloud_url, referer="https://vcloud.beer/"):
    """Resolve HubCloud link through worker redirects to extract Google Direct link."""
    loc1 = fast_head_location(hubcloud_url, referer=referer, timeout=5)
    if loc1:
        loc2 = fast_head_location(loc1, referer=hubcloud_url, timeout=5)
        if loc2:
            qs = parse_qs(urlparse(loc2).query)
            direct = qs.get("link", [None])[0]
            if not direct:
                direct = re.sub(r"^https?://[^/]+/dl\.php\?link=", "", loc2)
            return direct
    return None


def resolve_fastdl_embed(embed_url, referer="https://nexdrive.beer/"):
    """Resolve fastdl.beer/embed.php?download=... to Google direct link."""
    try:
        r = session.get(embed_url, headers={"Referer": referer}, timeout=6)
        m = re.search(r'var\s+reurl\s*=\s*["\']([^"\']+)["\']', r.text)
        if m:
            reurl = m.group(1)
            qs = parse_qs(urlparse(reurl).query)
            direct = qs.get("link", [None])[0]
            if not direct:
                m2 = re.search(r'https?://video-downloads\.googleusercontent\.com/[^\s"\'<>]+', reurl)
                if m2:
                    direct = m2.group(0)
            return direct
    except Exception:
        pass

    # Fallback to curl
    cmd = ["curl.exe", "-s", "-L", "-A", USER_AGENT, "-H", f"Referer: {referer}", embed_url]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8, encoding="utf-8", errors="ignore")
        m = re.search(r'var\s+reurl\s*=\s*["\']([^"\']+)["\']', res.stdout)
        if m:
            qs = parse_qs(urlparse(m.group(1)).query)
            return qs.get("link", [None])[0]
    except Exception:
        pass
    return None


def extract_from_vcloud_fast(vcloud_url, referer="https://nexdrive.beer/"):
    """
    Given a V-Cloud link:
    1. Extract double-base64 token from vcloud initial page
    2. Fetch token page to extract FSL, PixelDrain, HubCloud
    3. Resolve HubCloud to Google Direct link
    """
    data = {
        "vcloud_url": vcloud_url,
        "file_title": None,
        "token_url": None,
        "fastdl_url": None,
        "google_direct_url": None,
        "fsl_url": None,
        "pixeldrain_url": None,
        "hubcloud_url": None,
        "hubcloud_direct_url": None,
        "file_size": None
    }

    try:
        r_vc = session.get(vcloud_url, headers={"Referer": referer}, timeout=7)
        html_vc = r_vc.text
    except Exception:
        cmd = ["curl.exe", "-s", "-L", "-A", USER_AGENT, "-H", f"Referer: {referer}", vcloud_url]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, encoding="utf-8", errors="ignore")
            html_vc = res.stdout
        except Exception:
            return data

    m_title = re.search(r"<title>([^<]+)</title>", html_vc)
    if m_title:
        data["file_title"] = html.unescape(m_title.group(1).strip())

    m_atob = re.search(r"atob\(atob\(['\"]([A-Za-z0-9+/=]+)['\"]\)\)", html_vc)
    if not m_atob:
        return data

    try:
        decoded_1 = base64.b64decode(m_atob.group(1)).decode("utf-8")
        data["token_url"] = base64.b64decode(decoded_1).decode("utf-8")
    except Exception:
        return data

    # Fetch token page
    try:
        r_tok = session.get(data["token_url"], headers={"Referer": vcloud_url}, timeout=7)
        html_tok = r_tok.text
    except Exception:
        cmd = ["curl.exe", "-s", "-L", "-A", USER_AGENT, "-H", f"Referer: {vcloud_url}", data["token_url"]]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, encoding="utf-8", errors="ignore")
            html_tok = res.stdout
        except Exception:
            return data

    # File size
    m_sz = re.search(r'id=["\']size["\']>([^<]+)<', html_tok)
    if m_sz:
        data["file_size"] = m_sz.group(1).strip()

    # FSL Server (R2)
    m_fsl = re.search(r'href=["\'](https?://[^"\']*\.r2\.dev/[^"\']+)["\']', html_tok)
    if m_fsl:
        data["fsl_url"] = m_fsl.group(1).strip()

    # PixelDrain
    m_pxl = re.search(r'var\s+pxl\s*=\s*["\'](https?://[^"\']+)["\']', html_tok)
    if m_pxl:
        data["pixeldrain_url"] = m_pxl.group(1).strip()
    else:
        m_pxl2 = re.search(r'href=["\'](https?://pixeldrain\.dev/u/[^"\']+)["\']', html_tok)
        if m_pxl2:
            data["pixeldrain_url"] = m_pxl2.group(1).strip()

    # HubCloud
    m_hub = re.search(r'href=["\'](https?://[^"\']*hubcloud[^"\']+)["\']', html_tok)
    if m_hub:
        data["hubcloud_url"] = m_hub.group(1).strip()
        direct = resolve_hubcloud_direct(data["hubcloud_url"], referer=vcloud_url)
        if direct:
            data["google_direct_url"] = direct
            data["fastdl_url"] = direct
            data["hubcloud_direct_url"] = direct

    return data


def extract_nexdrive_page(nexdrive_url):
    """
    Parse a Nexdrive movie or series page and extract all episodes and links.
    Returns: page_title, is_series, items_list
    """
    try:
        r = session.get(nexdrive_url, timeout=10)
        html_text = r.text
    except Exception:
        cmd = ["curl.exe", "-s", "-L", "-A", USER_AGENT, nexdrive_url]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=12, encoding="utf-8", errors="ignore")
            html_text = res.stdout
        except Exception:
            return "NexDrive Download", False, []

    soup = BeautifulSoup(html_text, "html.parser")
    m_title = soup.title.string.strip() if soup.title else "NexDrive File"
    page_title = html.unescape(m_title)

    content = soup.find("div", class_="entry-content") or soup

    # Check if page is a series
    is_series = False
    blocks = []
    current_heading = "Download Links"

    for el in content.find_all(["h3", "h4", "h5", "p"]):
        txt = el.get_text(strip=True)
        # Check for episode heading
        if any(k in txt.lower() for k in ["episode", "ep -", "ep-", "ep :", "episodes", "part"]):
            current_heading = txt
            is_series = True

        # Check for download links in this element
        links = el.find_all("a", href=True)
        if links:
            found = []
            for a in links:
                href = a["href"].strip()
                label = a.get_text(strip=True)
                if any(dom in href.lower() for dom in ["vcloud", "fastdl", "filebee", "filepress", "vegadrive", "hubcloud"]):
                    found.append({"label": label, "url": href})
            if found:
                blocks.append({
                    "heading": current_heading,
                    "links": found
                })

    # If no blocks found by paragraph walk, search all anchors
    if not blocks:
        all_links = []
        for a in content.find_all("a", href=True):
            href = a["href"].strip()
            if any(dom in href.lower() for dom in ["vcloud", "fastdl", "filebee", "filepress", "vegadrive", "hubcloud"]):
                all_links.append({"label": a.get_text(strip=True), "url": href})
        if all_links:
            blocks.append({"heading": current_heading, "links": all_links})

    return page_title, is_series, blocks


def resolve_episode_block(block, referer):
    """
    Resolve all download links within an episode block in parallel.
    """
    heading = block["heading"]
    links = block["links"]
    res = {
        "heading": heading,
        "vcloud": None,
        "google_direct_url": None,
        "fastdl_url": None,
        "fsl_url": None,
        "pixeldrain_url": None,
        "filepress_url": None,
        "hubcloud_url": None,
        "file_size": None,
        "file_title": None,
    }

    for l in links:
        url = l["url"]
        label = l["label"]

        if "vcloud." in url:
            res["vcloud"] = url
            vdata = extract_from_vcloud_fast(url, referer=referer)
            if vdata.get("file_title"):
                res["file_title"] = vdata["file_title"]
            if vdata.get("file_size"):
                res["file_size"] = vdata["file_size"]
            if vdata.get("google_direct_url"):
                res["google_direct_url"] = vdata["google_direct_url"]
            if vdata.get("fsl_url"):
                res["fsl_url"] = vdata["fsl_url"]
            if vdata.get("pixeldrain_url"):
                res["pixeldrain_url"] = vdata["pixeldrain_url"]
            if vdata.get("hubcloud_direct_url"):
                res["hubcloud_url"] = vdata["hubcloud_direct_url"]

        elif "fastdl." in url and "embed.php" in url:
            res["fastdl_url"] = url
            direct = resolve_fastdl_embed(url, referer=referer)
            if direct:
                res["google_direct_url"] = direct

        elif "filebee" in url or "filepress" in url:
            res["filepress_url"] = url

        elif "hubcloud" in url:
            direct = resolve_hubcloud_direct(url, referer=referer)
            if direct:
                res["google_direct_url"] = direct
                res["hubcloud_url"] = direct
            else:
                res["hubcloud_url"] = url

    return res


def print_blocks_results(page_title, resolved_blocks, elapsed_sec=None):
    print("\n" + "=" * 80)
    print(f" {page_title}")
    if elapsed_sec:
        print(f" [Completed in {elapsed_sec:.2f}s | {len(resolved_blocks)} Item(s)]")
    print("=" * 80 + "\n")

    for idx, item in enumerate(resolved_blocks, 1):
        heading = item.get("heading")
        size = item.get("file_size")
        vlink = item.get("vcloud")
        title = item.get("file_title") or heading
        size_str = f" ({size})" if size else ""

        print(f"[{idx}] {heading}:")
        if vlink:
            print(f"  * V-Cloud Link:\n    [{title}{size_str}]({vlink})\n")

        glink = item.get("google_direct_url")
        if glink:
            print("  * VgList Direct Download:")
            print(f"    [Visit : Vglist.lol and Explore more platforms...]({glink})\n")

        # Other mirrors
        fsl = item.get("fsl_url")
        pxl = item.get("pixeldrain_url")
        hub = item.get("hubcloud_url")
        fp = item.get("filepress_url")

        if fsl or pxl or hub or fp:
            print("  * Fast Mirrors:")
            if fsl:
                print(f"    - FSL Cloudflare R2:       {fsl}")
            if pxl:
                print(f"    - PixelDrain Server:       {pxl}")
            if hub:
                print(f"    - HubCloud (10Gbps Direct): {hub}")
            if fp:
                print(f"    - Filepress (G-Drive):     {fp}")
            print()

    print("=" * 80)


def main():
    if len(sys.argv) > 1:
        target_url = sys.argv[1].strip()
    else:
        print("=== NexDrive & VCloud Turbo Link Extractor ===")
        print("Supports Movies, Series (All Episodes), VCloud, & HubCloud\n")
        try:
            target_url = input("Enter Nexdrive, Vcloud, or HubCloud URL: ").strip()
        except (KeyboardInterrupt, EOFError):
            sys.exit(0)

    if not target_url:
        print("[-] No URL provided. Exiting.")
        sys.exit(1)

    t_start = time.time()
    print(f"\n[+] Extracting at high speed: {target_url}...")

    # Case 1: Direct HubCloud
    if "hubcloud." in target_url:
        print("[+] Processing HubCloud link directly...")
        direct = resolve_hubcloud_direct(target_url)
        print("\n" + "=" * 80)
        print(" HubCloud 10Gbps - Direct Download Link")
        print(f" [Completed in {time.time() - t_start:.2f}s]")
        print("=" * 80 + "\n")
        if direct:
            print(f"  [Direct Download Link]({direct})\n")
            print(f"  Raw Link:\n  {direct}\n")
        else:
            print("[-] Could not resolve direct link from HubCloud.")
        print("=" * 80)

    # Case 2: Direct V-Cloud
    elif "vcloud." in target_url:
        print("[+] Processing V-Cloud link directly...")
        item = extract_from_vcloud_fast(target_url)
        block = {
            "heading": item.get("file_title") or "Movie File",
            "vcloud": target_url,
            "google_direct_url": item.get("google_direct_url"),
            "fsl_url": item.get("fsl_url"),
            "pixeldrain_url": item.get("pixeldrain_url"),
            "hubcloud_url": item.get("hubcloud_direct_url"),
            "file_size": item.get("file_size"),
            "file_title": item.get("file_title")
        }
        print_blocks_results(item.get("file_title") or "V-Cloud Link", [block], time.time() - t_start)

    # Case 3: Direct FastDL Embed
    elif "fastdl." in target_url and "embed.php" in target_url:
        direct = resolve_fastdl_embed(target_url)
        print("\n" + "=" * 80)
        print(" FastDL Direct Download Link")
        print(f" [Completed in {time.time() - t_start:.2f}s]")
        print("=" * 80 + "\n")
        if direct:
            print(f"  [Direct Download Link]({direct})\n")
        print("=" * 80)

    # Case 4: NexDrive page (Movie or Series)
    elif "nexdrive." in target_url:
        page_title, is_series, blocks = extract_nexdrive_page(target_url)
        if not blocks:
            print("[-] No supported download links found on this Nexdrive page.")
            sys.exit(1)

        type_str = "Series Episodes" if is_series else "Download Link(s)"
        print(f"[+] Found {len(blocks)} {type_str}. Resolving all in parallel...")

        # Resolve all blocks in parallel
        max_workers = min(10, len(blocks)) if len(blocks) > 1 else 1
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            resolved = list(executor.map(lambda b: resolve_episode_block(b, target_url), blocks))

        print_blocks_results(page_title, resolved, time.time() - t_start)

    else:
        # Fallback generic scrape
        page_title, is_series, blocks = extract_nexdrive_page(target_url)
        if blocks:
            with ThreadPoolExecutor(max_workers=min(5, len(blocks))) as executor:
                resolved = list(executor.map(lambda b: resolve_episode_block(b, target_url), blocks))
            print_blocks_results(page_title, resolved, time.time() - t_start)
        else:
            print("[-] Unsupported domain or no links found.")


if __name__ == "__main__":
    main()
