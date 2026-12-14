"""
Latest-Post Feed Watcher & Direct Post-URL Multi-Quality Extractor
=================================================================
- Scrapes newly added posts across 1TamilMV, CineVood, VegaMovies, and HDHub4u.
- Persists seen post URLs/keys in JSON so restarts do not re-spam old posts.
- Resolves any direct site post URL passed via `/dl <post_url>` into full multi-quality
  release slots ready for the bot's download/upload pipeline.
"""

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup

import cinevood_extractor as _cine
import hdhub4u_extractor as _hdhub
import tamilmv_extractor as _tmv
import vegamovie as _vega
from search_utils import build_release_queue, extract_languages_from_text

logger = logging.getLogger("vegamovies.site_feed")


_NON_MOVIE_BLOG_RE = re.compile(
    r"\b(?:top\s+\d+|make\s+sure\s+to\s+watch|movies?\s+before|explained|ending\s+explained|"
    r"box\s+office|collection\s+day|review|upcoming\s+movies|trailer\s+review|teaser\s+review)\b",
    re.IGNORECASE,
)

_MOVIE_RELEASE_HINT_RE = re.compile(
    r"(?:480p|720p|1080p|2160p|\b4k\b|web-?dl|webdl|web-?rip|hdrip|bluray|brrip|bdrip|"
    r"hdtc|hdts|dvdrip|x264|x265|hevc|season\s*\d+|s\d{1,2}|episode|/download-|/forums/topic/)",
    re.IGNORECASE,
)


def is_downloadable_movie_post(post: dict) -> bool:
    """Filter out non-movie editorial/listicle blog articles (e.g., 'Top 10 movies to watch...')."""
    title = (post.get("title") or "").strip()
    url = (post.get("url") or "").strip()
    blob = f"{title} {url}"
    if _NON_MOVIE_BLOG_RE.search(title) and not re.search(
        r"\b(?:480p|720p|1080p|2160p|web-?dl|web-?rip|hdrip|bluray|hdtc|dvdrip)\b", title, re.IGNORECASE
    ):
        return False
    return bool(_MOVIE_RELEASE_HINT_RE.search(blob))


class SeenFeedStore:
    """MongoDB + JSON persistence for already-announced site post URLs."""

    def __init__(self, path: Path, mongo_store=None):
        self.path = path
        self.mongo_store = mongo_store
        self._data: dict[str, list[str]] = {"seen": []}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("seen"), list):
                    self._data["seen"] = [str(x) for x in raw["seen"]]
        except Exception as exc:
            logger.warning("Failed to load feed state %s: %s", self.path, exc)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if len(self._data["seen"]) > 2000:
                self._data["seen"] = self._data["seen"][-2000:]
            self.path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        except Exception as exc:
            logger.warning("Failed to save feed state %s: %s", self.path, exc)

    @property
    def is_initialized(self) -> bool:
        if self.mongo_store and self.mongo_store.is_seen_initialized():
            return True
        return bool(self._data["seen"])

    def contains(self, key: str) -> bool:
        if key in self._data["seen"]:
            return True
        if self.mongo_store and self.mongo_store.has_seen_feed(key):
            self._data["seen"].append(key)
            return True
        return False

    def mark_seen(self, keys: list[str]) -> None:
        changed = False
        existing = set(self._data["seen"])
        new_keys: list[str] = []
        for k in keys:
            if k and k not in existing:
                self._data["seen"].append(k)
                existing.add(k)
                new_keys.append(k)
                changed = True
        if changed:
            self._save()
        if new_keys and self.mongo_store:
            self.mongo_store.mark_seen_feed_bulk(new_keys)


def _normalize_post_key(url: str) -> str:
    parsed = urlparse((url or "").strip())
    path = parsed.path.rstrip("/") or "/"
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.netloc.lower()}{path}{query}"


def _fetch_1tamilmv_latest(limit: int = 10) -> list[dict]:
    posts: list[dict] = []
    try:
        _, final_url, html_text = _tmv._fetch_response(_tmv.BASE_URL, timeout=15)
        soup = BeautifulSoup(html_text, "html.parser")
        seen: set[str] = set()
        for a in soup.select('a[href*="/topic/"], a[href*="forums/topic/"]'):
            href = urljoin(final_url, (a.get("href") or "").strip())
            if not href or "#comment" in href or "do=getNewComment" in href or "do=findComment" in href:
                continue
            href = href.split("#")[0]
            if href in seen:
                continue
            title = _tmv._clean(a.get_text(" ", strip=True))
            if not title or len(title) < 8:
                continue
            seen.add(href)
            posts.append(
                {
                    "site": "1TamilMV",
                    "site_key": "1tamilmv",
                    "title": title,
                    "url": href,
                    "poster": None,
                }
            )
            if len(posts) >= limit:
                break
    except Exception as exc:
        logger.debug("1TamilMV homepage scrape failed: %s", exc)
    return posts


def _fetch_cinevood_latest(limit: int = 10) -> list[dict]:
    posts: list[dict] = []
    try:
        origin = (_cine.os.getenv("CINEVOOD_BASE_URL") or _cine.DEFAULT_CINEVOOD_URL).strip().rstrip("/")
        _, html_text = _cine._fetch_html(f"{origin}/", referer=f"{origin}/", timeout=15)
        for art in _cine._parse_cinevood_articles(html_text, origin)[:limit]:
            if art.get("url") and art.get("title"):
                posts.append(
                    {
                        "site": "CineVood",
                        "site_key": "cinevood",
                        "title": art["title"],
                        "url": art["url"],
                        "poster": art.get("poster"),
                    }
                )
    except Exception as exc:
        logger.debug("CineVood homepage scrape failed: %s", exc)
    return posts


def _fetch_vegamovies_latest(limit: int = 10) -> list[dict]:
    posts: list[dict] = []
    try:
        origin = _vega._resolve_origin(None)
        sess = _vega._create_session()
        seen: set[str] = set()
        try:
            resp = sess.get(f"{origin}/", timeout=15, allow_redirects=True)
            if resp.status_code == 200 and resp.text:
                soup = BeautifulSoup(resp.text, "html.parser")
                for a in soup.select('a[href*="/download-"], article a[href]'):
                    raw_href = (a.get("href") or "").strip()
                    if not raw_href or "/category/" in raw_href or "/tag/" in raw_href:
                        continue
                    href = urljoin(f"{origin}/", raw_href)
                    if href in seen or "/download-" not in href:
                        continue
                    title = a.get("title") or ""
                    if not title or title.lower() in {"download now", "download"}:
                        img = a.find("img") or (a.parent.find("img") if a.parent else None)
                        if img:
                            title = img.get("alt") or img.get("title") or ""
                    if not title or title.lower() in {"download now", "download"}:
                        # Look in closest card container for title text
                        parent = a.find_parent(["article", "li", "div"])
                        if parent:
                            h = parent.select_one("h2, h3, .entry-title, .post-title, figcaption")
                            if h:
                                title = h.get_text(" ", strip=True)
                    if not title or title.lower() in {"download now", "download"}:
                        slug = urlparse(href).path.strip("/").replace("-", " ")
                        title = re.sub(r"^download\s+", "", slug, flags=re.IGNORECASE).title()
                    title = re.sub(r"\s+", " ", title).strip()
                    if len(title) < 4:
                        continue
                    seen.add(href)
                    img_el = a.find("img") or (a.parent.find("img") if a.parent else None)
                    poster = (img_el.get("data-src") or img_el.get("src")) if img_el else None
                    posts.append(
                        {
                            "site": "VegaMovies",
                            "site_key": "vegamovies_nexdrive",
                            "title": title,
                            "url": href,
                            "poster": poster,
                        }
                    )
                    if len(posts) >= limit:
                        break
        finally:
            try:
                sess.close()
            except Exception:
                pass
    except Exception as exc:
        logger.debug("VegaMovies homepage scrape failed: %s", exc)
    return posts


def _fetch_hdhub4u_latest(limit: int = 10) -> list[dict]:
    posts: list[dict] = []
    origin = (_hdhub.os.getenv("HDHUB4U_BASE_URL") or _hdhub.DEFAULT_HDHUB4U_URL).strip().rstrip("/")
    try:
        params = {
            "q": "*",
            "query_by": "post_title",
            "sort_by": "sort_by_date:desc",
            "limit": limit,
            "highlight_fields": "none",
            "page": 1,
        }
        payload = _hdhub._query_pingora_api(_hdhub.PINGORA_SEARCH_URL, params=params, origin=origin)
        if payload and payload.get("hits"):
            for hit in payload["hits"]:
                doc = hit.get("document") or {}
                perm = (doc.get("permalink") or "").strip()
                title = (doc.get("post_title") or "").strip()
                if not perm or not title:
                    continue
                post_url = perm if perm.startswith("http") else urljoin(f"{origin}/", perm.lstrip("/"))
                posts.append(
                    {
                        "site": "HDHub4u",
                        "site_key": "hdhub4u",
                        "title": title,
                        "url": post_url,
                        "poster": doc.get("post_thumbnail"),
                    }
                )
            if posts:
                return posts[:limit]
    except Exception as exc:
        logger.debug("HDHub4u Pingora latest failed: %s", exc)

    try:
        sess = _hdhub._create_session()
        resp = sess.get(f"{origin}/", timeout=15, allow_redirects=True)
        if resp.status_code == 200 and resp.text:
            soup = BeautifulSoup(resp.text, "html.parser")
            seen: set[str] = set()
            for card in soup.select(".recent-movies li, article"):
                a = card.select_one("figcaption a[href], h2 a[href], h3 a[href], a[href]")
                if not a or not a.get("href"):
                    continue
                href = urljoin(f"{origin}/", a["href"].strip())
                if href in seen:
                    continue
                t_el = card.select_one("figcaption, h2, h3, .movie-title, p")
                title = (t_el.get_text(" ", strip=True) if t_el else a.get_text(" ", strip=True)).strip()
                if not title or len(title) < 4:
                    continue
                seen.add(href)
                img = card.select_one("img")
                poster = (img.get("data-src") or img.get("src")) if img else None
                posts.append(
                    {
                        "site": "HDHub4u",
                        "site_key": "hdhub4u",
                        "title": title,
                        "url": href,
                        "poster": poster,
                    }
                )
                if len(posts) >= limit:
                    break
    except Exception as exc:
        logger.debug("HDHub4u homepage HTML fallback failed: %s", exc)
    return posts


def fetch_latest_site_posts(limit_per_site: int = 8) -> list[dict]:
    """Fetch latest downloadable movie/series posts across 1TamilMV, CineVood, VegaMovies, and HDHub4u."""
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(_fetch_1tamilmv_latest, limit_per_site),
            pool.submit(_fetch_cinevood_latest, limit_per_site),
            pool.submit(_fetch_vegamovies_latest, limit_per_site),
            pool.submit(_fetch_hdhub4u_latest, limit_per_site),
        ]
        for fut in futs:
            try:
                for post in (fut.result() or []):
                    if is_downloadable_movie_post(post):
                        results.append(post)
            except Exception as exc:
                logger.debug("Site feed worker error: %s", exc)
    return results


def build_post_link_button_url(bot_username: str, command_prefix: str, post_url: str) -> str:
    """
    Build Telegram deep-link URL with pre-filled command + post URL:
    `https://t.me/<bot_username>?text=/dl%20<post_url>`
    """
    clean_user = (bot_username or "").lstrip("@").strip()
    cmd = (command_prefix or "/dl").strip()
    if not cmd.startswith("/"):
        cmd = f"/{cmd}"
    payload_text = f"{cmd} {post_url.strip()}"
    return f"https://t.me/{clean_user}?text={quote(payload_text, safe='')}"


def identify_site_from_url(url: str) -> str | None:
    """Return site key (`1tamilmv`, `cinevood`, `vegamovies`, `hdhub4u`) if URL is a movie post page."""
    raw = (url or "").strip()
    if not raw.lower().startswith(("http://", "https://")):
        return None
    low = raw.lower()
    host = urlparse(low).netloc

    env_hosts = {
        "cinevood": urlparse((os.getenv("CINEVOOD_BASE_URL") or _cine.DEFAULT_CINEVOOD_URL).lower()).netloc,
        "vegamovies": urlparse((os.getenv("VEGAMOVIES_BASE_URL") or _vega.DEFAULT_VEGAMOVIES_URL).lower()).netloc,
        "hdhub4u": urlparse((os.getenv("HDHUB4U_BASE_URL") or _hdhub.DEFAULT_HDHUB4U_URL).lower()).netloc,
        "1tamilmv": urlparse((os.getenv("TAMILMV_BASE_URL") or _tmv.BASE_URL).lower()).netloc,
    }
    for key, env_host in env_hosts.items():
        if env_host and host == env_host:
            return key

    if "tamilmv" in host or "/forums/topic/" in low:
        return "1tamilmv"
    if "cinevood" in host:
        return "cinevood"
    if "vegamov" in host:
        return "vegamovies"
    if "hdhub4u" in host:
        return "hdhub4u"
    return None


def extract_post_slots_from_url(
    post_url: str,
    max_file_mb: int = 2000,
    max_quality: str = "1080p",
    real_debrid_enabled: bool = False,
) -> dict:
    """
    Resolve a direct movie post URL from 1TamilMV / CineVood / VegaMovies / HDHub4u
    into full quality release slots ready for multi-worker download/upload.
    """
    site = identify_site_from_url(post_url)
    if not site:
        return {"supported": False, "url": post_url}

    tmv_items: list[dict] = []
    site_sources: list[tuple[str, str, list[dict]]] = []
    post_title = post_url
    meta_map: dict[str, dict] = {}
    site_display = site

    if site == "1tamilmv":
        site_display = "1TamilMV"
        data = _tmv.extract_topic_magnets(post_url)
        post_title = data.get("title") or post_url
        for item in (data.get("qualities") or []):
            tmv_items.append({**item, "post_title": post_title})
        meta_map["1tamilmv"] = data
    elif site == "cinevood":
        site_display = "CineVood"
        post_title, links = _cine.extract_cinevood_links(post_url)
        tagged = [{**lk, "post_title": post_title} for lk in (links or [])]
        if tagged:
            site_sources.append(("CineVood", "cinevood", tagged))
        meta_map["cinevood"] = {"title": post_title, "links": tagged}
    elif site == "vegamovies":
        site_display = "VegaMovies"
        post_title, links = _vega.extract_download_links(post_url)
        tagged = [{**lk, "post_title": post_title} for lk in (links or [])]
        if tagged:
            site_sources.append(("VegaMovies", "vegamovies_nexdrive", tagged))
        meta_map["vegamovies_nexdrive"] = {"title": post_title, "links": tagged}
    elif site == "hdhub4u":
        site_display = "HDHub4u"
        post_title, links = _hdhub.extract_hdhub4u_links(post_url)
        tagged = [{**lk, "post_title": post_title} for lk in (links or [])]
        if tagged:
            site_sources.append(("HDHub4u", "hdhub4u", tagged))
        meta_map["hdhub4u"] = {"title": post_title, "links": tagged}

    # Build queue across all languages and qualities available on this post
    slots = build_release_queue(
        query=post_title or post_url,
        tmv_topics=tmv_items,
        site_sources=site_sources,
        max_file_mb=max_file_mb,
        max_quality=max_quality,
        real_debrid_enabled=real_debrid_enabled,
    )

    languages: list[str] = []
    qualities: list[str] = []
    for s in slots:
        lb = s.get("lang_bucket")
        if lb and lb not in languages:
            languages.append(lb)
        rs = s.get("resolution")
        if rs and rs not in qualities:
            qualities.append(rs)

    if not languages:
        languages = extract_languages_from_text(post_title)

    return {
        "supported": True,
        "site": site_display,
        "site_key": site,
        "title": post_title,
        "url": post_url,
        "release_slots": slots,
        "languages": languages,
        "qualities": qualities,
        "meta_map": meta_map,
    }
