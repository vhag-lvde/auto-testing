"""
VegaMovies & NexDrive Bypasser API
===================================
Deployable on Vercel and Heroku.

Endpoints:
    GET /movie?url=<vegamovies_url>
    GET /bypass?url=<nexdrive_or_vcloud_or_hubcloud_url>
"""

import sys
import os
import re
import html
import base64
from bms_extractor import DEFAULT_CITY, fetch_bookmyshow
from ott_poster_extractor import SUPPORTED_OTT_PLATFORMS, fetch_ott_landscape_poster, verify_landscape_image
from cinevood_extractor import (
    bypass_cinevood_url,
    extract_cinevood_links,
    fetch_cinevood,
    search_cinevood,
)
from hdhub4u_extractor import (
    bypass_hdhub4u_url,
    extract_hdhub4u_candidate_urls,
    extract_hdhub4u_links,
    fetch_hdhub4u,
    search_hdhub4u,
)
from nexdrive_bypasser import (
    extract_from_vcloud_fast,
    extract_nexdrive_page,
    fast_head_location,
    resolve_episode_block,
    resolve_fastdl_embed,
    resolve_hubcloud_direct,
)
from tamilmv_extractor import fetch_1tamilmv
from vegamovie import extract_download_links, fetch_vegamovies, search_vegamovies
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(
    title="VegaMovies & NexDrive Bypasser API",
    description="Extracts download links from VegaMovies, NexDrive, V-Cloud, and HubCloud directly to raw Google Video CDN links.",
    version="1.0.0"
)

# Enable CORS for all origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def detect_quality(text):
    t = text.lower()
    if "2160p" in t or "4k" in t:
        return "2160p 4K"
    elif "1080p" in t:
        return "1080p"
    elif "720p" in t:
        return "720p"
    elif "480p" in t:
        return "480p"
    return "Other"


def extract_vegamovies_page(url):
    """
    Extract download links grouped by quality from a VegaMovies page.
    Delegates to vegamovie.extract_download_links (uses curl_cffi with fallback).
    """
    try:
        return extract_download_links(url)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch VegaMovies page: {str(e)}")


# ================= ROUTES =================

@app.get("/", response_class=HTMLResponse)
def home():
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <title>VegaMovies & NexDrive API</title>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
            body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 800px; margin: 40px auto; padding: 0 20px; line-height: 1.6; background: #0f172a; color: #e2e8f0; }
            h1 { color: #38bdf8; border-bottom: 2px solid #334155; padding-bottom: 12px; }
            h2 { color: #818cf8; margin-top: 30px; }
            code { background: #1e293b; color: #38bdf8; padding: 3px 8px; border-radius: 4px; font-size: 14px; }
            pre { background: #1e293b; padding: 15px; border-radius: 8px; overflow-x: auto; border: 1px solid #334155; }
            .endpoint { background: #1e293b; padding: 15px 20px; border-radius: 8px; margin-bottom: 15px; border-left: 4px solid #38bdf8; }
            a { color: #38bdf8; text-decoration: none; }
            a:hover { text-decoration: underline; }
        </style>
    </head>
    <body>
        <h1>⚡ VegaMovies & NexDrive Bypasser API</h1>
        <p>Ultra-fast serverless API for extracting direct video download links from VegaMovies, NexDrive, V-Cloud, and HubCloud.</p>
        
        <h2>Available Endpoints:</h2>

        <div class="endpoint">
            <h3>1. VegaMovies Search &amp; Post Extractor</h3>
            <code>GET /vegamovies/search?q=&lt;query&gt;</code> &nbsp;|&nbsp; <code>GET /movie?url=&lt;vegamovies_url&gt;</code>
            <p>Searches VegaMovies for movies/series and extracts download links grouped by quality.</p>
            <p><b>Example Search:</b> <a href="/vegamovies/search?q=john+wick" target="_blank">Test /vegamovies/search endpoint</a></p>
        </div>

        <div class="endpoint">
            <h3>2. 1TamilMV Search &amp; Magnet Extractor</h3>
            <code>GET /1tamilmv?q=&lt;query&gt;</code>
            <p>Searches 1TamilMV and extracts quality-wise magnet links.</p>
        </div>

        <div class="endpoint">
            <h3>3. BookMyShow Info &amp; Poster</h3>
            <code>GET /bms?q=&lt;movie_name&gt;</code>
            <p>Fetches movie metadata and xxlarge/xlarge poster URLs from BookMyShow.</p>
        </div>

        <div class="endpoint">
            <h3>4. HDHub4u Search, Extractor &amp; Bypasser</h3>
            <code>GET /hdhub4u/search?q=&lt;query&gt;</code> &nbsp;|&nbsp; <code>GET /hdhub4u?q=&lt;query&gt;</code> &nbsp;|&nbsp; <code>GET /hdhub4u/bypass?url=&lt;url&gt;</code>
            <p>Searches HDHub4u, extracts post links, and bypasses HubCDN, HubDrive, HubCloud, GreenMotors, and HBLinks.</p>
            <p><b>Example Search:</b> <a href="/hdhub4u/search?q=john+wick" target="_blank">Test /hdhub4u/search endpoint</a></p>
        </div>

        <div class="endpoint">
            <h3>5. CineVood Search, Extractor &amp; Bypasser</h3>
            <code>GET /cinevood/search?q=&lt;query&gt;</code> &nbsp;|&nbsp; <code>GET /cinevood?q=&lt;query&gt;</code> &nbsp;|&nbsp; <code>GET /cinevood/bypass?url=&lt;url&gt;</code>
            <p>Searches CineVood, extracts quality-wise links, and bypasses MobileJSR / FastDL / V-Cloud / HubCloud links.</p>
            <p><b>Example Search:</b> <a href="/cinevood/search?q=john+wick" target="_blank">Test /cinevood/search endpoint</a></p>
        </div>

        <div class="endpoint">
            <h3>5. NexDrive / V-Cloud / HubCloud / HDHub4u Bypasser</h3>
            <code>GET /bypass?url=&lt;url&gt;</code>
            <p>Bypasses NexDrive, V-Cloud, FastDL, HubCloud, HubDrive, HubCDN, GreenMotors, and HBLinks to direct download URLs.</p>
        </div>
    </body>
    </html>
    """


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/vegamovies/search")
def search_vegamovies_endpoint(
    q: str = Query(..., description="Movie or series search query on VegaMovies"),
    page: int = Query(default=1, ge=1, description="Search page number"),
    extract_top: bool = Query(default=False, description="Also extract download links for top match"),
):
    """
    Searches VegaMovies for `q` and returns matching posts (and optionally top match download links).
    """
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Missing 'q' query parameter.")

    try:
        if extract_top:
            data = fetch_vegamovies(query=query, page=page, extract_top=True)
            if not data["found"]:
                raise HTTPException(status_code=404, detail="No matching VegaMovies posts found.")
            return {
                "status": "success",
                "source": "vegamovies",
                "query": query,
                "page": page,
                "total_found": data["total_found"],
                "base_url": data["base_url"],
                "title": data["title"],
                "top_match": data["top_match"],
                "qualities_available": data["qualities_available"],
                "total_links": data["total_links"],
                "links": data["links"],
                "results": data["matches"],
            }

        data = search_vegamovies(query=query, page=page)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"VegaMovies search failed: {str(e)}")

    if not data["results"]:
        raise HTTPException(status_code=404, detail="No matching VegaMovies posts found.")

    return {
        "status": "success",
        "source": "vegamovies",
        "query": query,
        "page": data["page"],
        "total_found": data["found"],
        "base_url": data["base_url"],
        "top_match": data["results"][0],
        "results": data["results"],
    }


@app.get("/hdhub4u/search")
def search_hdhub4u_endpoint(
    q: str = Query(..., description="Movie or series search query on HDHub4u"),
    page: int = Query(default=1, ge=1, description="Search page number"),
    extract_top: bool = Query(default=False, description="Also extract download links for top match"),
):
    """
    Searches HDHub4u for `q` and returns matching posts (and optionally top match download links).
    """
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Missing 'q' query parameter.")

    try:
        if extract_top:
            data = fetch_hdhub4u(query=query, page=page, extract_top=True)
            if not data["found"]:
                raise HTTPException(status_code=404, detail="No matching HDHub4u posts found.")
            return {
                "status": "success",
                "source": "hdhub4u",
                "query": query,
                "page": page,
                "total_found": data["total_found"],
                "base_url": data["base_url"],
                "title": data["title"],
                "top_match": data["top_match"],
                "qualities_available": data["qualities_available"],
                "total_links": data["total_links"],
                "links": data["links"],
                "results": data["matches"],
            }

        data = search_hdhub4u(query=query, page=page)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"HDHub4u search failed: {str(e)}")

    if not data["results"]:
        raise HTTPException(status_code=404, detail="No matching HDHub4u posts found.")

    return {
        "status": "success",
        "source": "hdhub4u",
        "query": query,
        "page": data["page"],
        "total_found": data["found"],
        "base_url": data["base_url"],
        "top_match": data["results"][0],
        "results": data["results"],
    }


@app.get("/hdhub4u")
def get_hdhub4u(
    url: str | None = Query(default=None, description="HDHub4u post URL"),
    q: str | None = Query(default=None, description="Optional search query on HDHub4u"),
):
    """
    Extract quality-grouped download links from an HDHub4u post URL,
    or search HDHub4u by `q` and extract the top match's links.
    """
    if not url and not q:
        raise HTTPException(status_code=400, detail="Provide either 'url' or 'q' query parameter.")

    if q and not url:
        data = fetch_hdhub4u(query=q.strip(), extract_top=True)
        if not data["found"]:
            raise HTTPException(status_code=404, detail="No matching HDHub4u posts found.")
        top = data["top_match"] or {}
        return {
            "status": "success",
            "source": "hdhub4u",
            "query": q.strip(),
            "title": data["title"],
            "url": top.get("url"),
            "total_found": data["total_found"],
            "total_links": data["total_links"],
            "qualities_available": data["qualities_available"],
            "results": data["links"],
            "matches": data["matches"],
        }

    try:
        page_title, results = extract_hdhub4u_links(url.strip())
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch HDHub4u page: {str(e)}")

    qualities_seen = []
    batch_zip = []
    for r in results:
        qual = r["quality"]
        if qual not in qualities_seen and qual != "Other":
            qualities_seen.append(qual)
        if r["type"] == "batch_zip":
            batch_zip.append(r)

    return {
        "status": "success",
        "source": "hdhub4u",
        "title": page_title,
        "url": url,
        "total_links": len(results),
        "qualities_available": qualities_seen,
        "results": results,
        "batch_zip_links": batch_zip,
    }


@app.get("/hdhub4u/bypass")
def bypass_hdhub4u_endpoint(
    url: str = Query(..., description="HubCDN, HubDrive, HubCloud, GreenMotors, GadgetsWeb, or HBLinks URL"),
):
    """
    Bypasses HDHub4u redirectors and hosters to extract direct download links.
    """
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="Missing 'url' query parameter.")

    res = bypass_hdhub4u_url(url.strip())
    res["candidate_urls"] = extract_hdhub4u_candidate_urls(res)
    return res


@app.get("/cinevood/search")
def search_cinevood_endpoint(
    q: str = Query(..., description="Movie or series search query on CineVood"),
    page: int = Query(default=1, ge=1, description="Search page number"),
    extract_top: bool = Query(default=False, description="Also extract download links for top match"),
):
    """
    Searches CineVood for `q` and returns matching posts (and optionally top match download links).
    """
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Missing 'q' query parameter.")

    try:
        if extract_top:
            data = fetch_cinevood(query=query, page=page, extract_top=True)
            if not data["found"]:
                raise HTTPException(status_code=404, detail="No matching CineVood posts found.")
            return {
                "status": "success",
                "source": "cinevood",
                "query": query,
                "page": page,
                "total_found": data["total_found"],
                "base_url": data["base_url"],
                "title": data["title"],
                "top_match": data["top_match"],
                "qualities_available": data["qualities_available"],
                "total_links": data["total_links"],
                "links": data["links"],
                "results": data["matches"],
            }

        data = search_cinevood(query=query, page=page)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"CineVood search failed: {str(e)}")

    if not data["results"]:
        raise HTTPException(status_code=404, detail="No matching CineVood posts found.")

    return {
        "status": "success",
        "source": "cinevood",
        "query": query,
        "page": data["page"],
        "total_found": data["found"],
        "base_url": data["base_url"],
        "top_match": data["results"][0],
        "results": data["results"],
    }


@app.get("/cinevood")
def get_cinevood(
    url: str | None = Query(default=None, description="CineVood post URL"),
    q: str | None = Query(default=None, description="Optional search query on CineVood"),
):
    """
    Extract quality-grouped download links from a CineVood post URL,
    or search CineVood by `q` and extract the top match's links.
    """
    if not url and not q:
        raise HTTPException(status_code=400, detail="Provide either 'url' or 'q' query parameter.")

    if q and not url:
        data = fetch_cinevood(query=q.strip(), extract_top=True)
        if not data["found"]:
            raise HTTPException(status_code=404, detail="No matching CineVood posts found.")
        top = data["top_match"] or {}
        return {
            "status": "success",
            "source": "cinevood",
            "query": q.strip(),
            "title": data["title"],
            "url": top.get("url"),
            "total_found": data["total_found"],
            "total_links": data["total_links"],
            "qualities_available": data["qualities_available"],
            "results": data["links"],
            "matches": data["matches"],
        }

    try:
        page_title, results = extract_cinevood_links(url.strip())
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch CineVood page: {str(e)}")

    qualities_seen = []
    batch_zip = []
    for r in results:
        qual = r["quality"]
        if qual not in qualities_seen and qual != "Other":
            qualities_seen.append(qual)
        if r["type"] == "batch_zip":
            batch_zip.append(r)

    return {
        "status": "success",
        "source": "cinevood",
        "title": page_title,
        "url": url,
        "total_links": len(results),
        "qualities_available": qualities_seen,
        "results": results,
        "batch_zip_links": batch_zip,
    }


@app.get("/cinevood/bypass")
def bypass_cinevood_endpoint(
    url: str = Query(..., description="CineVood post URL or MobileJSR, MCloud, NexDrive, FastDL, V-Cloud, HubCloud URL"),
    quality: str | None = Query(default=None, description="Optional quality filter (e.g. 480p, 720p, 1080p) when passing a CineVood post URL"),
):
    """
    Bypasses CineVood post URLs or hoster/redirector links to extract direct download URLs.
    """
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="Missing 'url' query parameter.")

    return bypass_cinevood_url(url.strip(), quality=quality)


@app.get("/1tamilmv")
def get_1tamilmv(
    q: str = Query(..., description="Search query for 1TamilMV (e.g., scene)"),
    tag: str | None = Query(default=None, description="Optional tag filter on search results")
):
    """
    Searches 1TamilMV for `q` (optionally filtered by `tag`), picks the top matching topic,
    and returns quality-wise skyblue-button magnet links.
    """
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Missing 'q' query parameter.")

    try:
        data = fetch_1tamilmv(query=query, tag=tag)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"1TamilMV fetch failed: {str(e)}")

    if not data["found"] or not data["qualities"]:
        raise HTTPException(status_code=404, detail="No matching topic or skyblue magnet links found.")

    return {
        "status": "success",
        "source": "1tamilmv",
        "query": query,
        "tag": tag,
        "title": data["title"],
        "top_match": data["top_match"],
        "total_qualities": len(data["qualities"]),
        "qualities": data["qualities"],
        "other_matches": data["matches"][1:],
    }
    
@app.get("/movie")
def get_movie(
    url: str | None = Query(default=None, description="VegaMovies page URL"),
    q: str | None = Query(default=None, description="Optional movie search query on VegaMovies"),
):
    """
    Extract all qualities and download links from a VegaMovies page URL,
    or search VegaMovies by `q` and extract the top match's links.
    """
    if not url and not q:
        raise HTTPException(status_code=400, detail="Provide either 'url' or 'q' query parameter.")

    if q and not url:
        data = fetch_vegamovies(query=q.strip(), extract_top=True)
        if not data["found"]:
            raise HTTPException(status_code=404, detail="No matching VegaMovies posts found.")
        top = data["top_match"] or {}
        return {
            "status": "success",
            "query": q.strip(),
            "title": data["title"],
            "url": top.get("url"),
            "total_found": data["total_found"],
            "total_links": data["total_links"],
            "qualities_available": data["qualities_available"],
            "results": data["links"],
            "matches": data["matches"],
        }

    page_title, results = extract_vegamovies_page(url)

    batch_zip = []
    qualities_seen = []

    for r in results:
        q = r["quality"]
        if q not in qualities_seen and q != "Other":
            qualities_seen.append(q)

        if r["type"] == "batch_zip":
            batch_zip.append(r)

    return {
        "status": "success",
        "title": page_title,
        "url": url,
        "total_links": len(results),
        "qualities_available": qualities_seen,
        "results": results,
        "batch_zip_links": batch_zip
    }

@app.get("/bypass")
def bypass_link(url: str = Query(..., description="NexDrive, V-Cloud, FastDL, or HubCloud URL")):
    """
    Bypasses download protections to extract direct Google Video CDN links.
    Supports single movies as well as entire series with all episodes.
    """
    if not url:
        raise HTTPException(status_code=400, detail="Missing 'url' query parameter.")

    target = url.strip()

    # Case 0: HDHub4u intermediate / drive / hubcdn / gamerxyt URLs
    low_target = target.lower()
    if any(dom in low_target for dom in ("hubcdn.", "hubdrive.", "greenmotors.", "gadgetsweb.", "hblinks.", "cryptoinsights.", "gamerxyt.")) or (
        "hubcloud." in low_target and ("/drive/" in low_target or "hubcloud.php" in low_target)
    ):
        res = bypass_hdhub4u_url(target)
        res["candidate_urls"] = extract_hdhub4u_candidate_urls(res)
        return res

    # Case 1: Direct HubCloud URL
    if "hubcloud." in low_target:
        direct = resolve_hubcloud_direct(target)
        return {
            "status": "success",
            "type": "hubcloud",
            "title": "HubCloud 10Gbps Direct Link",
            "url": target,
            "direct_download_url": direct
        }

    # Case 2: Direct FastDL Embed
    elif "fastdl." in low_target and "embed" in low_target:
        direct = resolve_fastdl_embed(target)
        return {
            "status": "success",
            "type": "fastdl_embed",
            "url": target,
            "direct_download_url": direct
        }

    # Case 3: Direct V-Cloud / M-Cloud URL
    elif "vcloud." in low_target or "mcloud." in low_target:
        item = extract_from_vcloud_fast(target)
        return {
            "status": "success" if (item.get("google_direct_url") or item.get("fsl_url") or item.get("pixeldrain_url") or item.get("hubcloud_url")) else "not_found",
            "type": "mcloud" if "mcloud." in low_target else "vcloud",
            "title": item.get("file_title"),
            "size": item.get("file_size"),
            "vcloud_url": target,
            "direct_download_url": item.get("google_direct_url"),
            "mirrors": {
                "fsl_r2": item.get("fsl_url"),
                "pixeldrain": item.get("pixeldrain_url"),
                "hubcloud": item.get("hubcloud_url")
            }
        }

    # Case 4: NexDrive / MobileJSR page (Movie or Series)
    elif "nexdrive." in low_target or "mobilejsr." in low_target:
        page_title, is_series, blocks = extract_nexdrive_page(target)
        if not blocks:
            raise HTTPException(status_code=404, detail="No supported download links found on this Nexdrive page.")

        # Resolve all blocks in parallel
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
            "episodes": resolved
        }

    else:
        # Fallback generic scrape
        page_title, is_series, blocks = extract_nexdrive_page(target)
        if blocks:
            with ThreadPoolExecutor(max_workers=min(8, len(blocks))) as executor:
                resolved = list(executor.map(lambda b: resolve_episode_block(b, target), blocks))
            return {
                "status": "success",
                "title": page_title,
                "url": target,
                "total_items": len(resolved),
                "episodes": resolved
            }
        raise HTTPException(status_code=400, detail="Unsupported domain or format.")

@app.get("/bms")
def bms_endpoint(
    url: str | None = Query(default=None, description="Direct BookMyShow movie URL"),
    q: str | None = Query(default=None, description="Movie name to search on BookMyShow"),
    city: str = Query(default=DEFAULT_CITY, description="City slug, e.g. bengaluru, mumbai"),
    only_movies: bool = Query(default=True, description="Return only movie results"),
):
    return fetch_bookmyshow(url=url, query=q, city=city, only_movies=only_movies)


@app.get("/poster")
def poster_endpoint(
    q: str = Query(..., description="Movie or series title"),
    city: str = Query(default=DEFAULT_CITY, description="BookMyShow city slug"),
):
    """
    Checks BookMyShow AND all supported OTT platforms in parallel.
    Priority #1: BookMyShow verified landscape image -> otherwise best OTT landscape image.
    Returns all verified landscape posters found across platforms in `available_posters`.
    """
    with ThreadPoolExecutor(max_workers=2) as pool:
        bms_fut = pool.submit(fetch_bookmyshow, query=q, city=city, only_movies=True)
        ott_fut = pool.submit(fetch_ott_landscape_poster, q)
        bms = bms_fut.result()
        ott = ott_fut.result()

    all_posters: list[dict] = []

    if bms.get("status") == "success":
        bms_data = bms.get("data") or {}
        bms_banner = bms_data.get("banner_xxlarge")
        if bms_banner:
            verified_bms = verify_landscape_image(bms_banner)
            if verified_bms:
                all_posters.append(
                    {
                        "status": "success",
                        "source": "bookmyshow",
                        "provider": "BookMyShow",
                        "platforms": ["BookMyShow"],
                        "title": bms_data.get("title") or q,
                        "year": None,
                        "page_url": bms_data.get("url"),
                        "image_url": verified_bms["url"],
                        "image_type": "banner_xxlarge",
                        "width": verified_bms["width"],
                        "height": verified_bms["height"],
                        "priority": 1,
                    }
                )

    for ott_item in (ott.get("available_posters") or []):
        if not any(p.get("image_url") == ott_item.get("image_url") for p in all_posters):
            all_posters.append(ott_item)

    if not all_posters:
        return {
            "status": "not_found",
            "query": q,
            "bms_status": bms.get("status"),
            "bms_fallback_reason": bms.get("message") or bms.get("status"),
            "available_posters": [],
            "supported_platforms": SUPPORTED_OTT_PLATFORMS,
        }

    primary = all_posters[0]
    all_platforms: list[str] = []
    for item in all_posters:
        for plat in (item.get("platforms") or []):
            if plat and plat not in all_platforms:
                all_platforms.append(plat)

    return {
        "status": "success",
        "query": q,
        "source": primary.get("source"),
        "provider": primary.get("provider"),
        "platforms": all_platforms,
        "title": primary.get("title") or q,
        "year": primary.get("year"),
        "page_url": primary.get("page_url"),
        "image_url": primary.get("image_url"),
        "width": primary.get("width"),
        "height": primary.get("height"),
        "total_posters_found": len(all_posters),
        "available_posters": all_posters,
        "bms_fallback_reason": None if primary.get("source") == "bookmyshow" else (bms.get("message") or bms.get("status")),
        "supported_platforms": SUPPORTED_OTT_PLATFORMS,
    }
