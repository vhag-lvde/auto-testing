"""
Optional MongoDB Persistence & 1-Hour TTL Request Cache (`MONGODB_URI`)
========================================================================
Persists:
- `seen_feed`: announced `NEW_POSTS_CHANNEL_ID` URLs across Koyeb restarts/redeploys.
- `review_jobs`: pending `REQUEST_REVIEW_CHANNEL_ID` cards + custom thumbnails.
- `feed_posts`: announced feed post cards (for Instant Download / Set Thumbnail buttons).
- `recent_requests`: 1-hour (`expireAfterSeconds=0`) TTL cache preventing duplicate
  re-downloads within 1 hour without filling Koyeb disk.

Gracefully degrades to in-memory/local fallback when `MONGODB_URI` is unset or unreachable.
"""

from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any

logger = logging.getLogger("vegamovies.db")

try:
    from pymongo import MongoClient
except ImportError:
    MongoClient = None


class BotMongoStore:
    def __init__(self, uri: str | None = None, db_name: str = "vegamovies_bot", ttl_seconds: int = 3600):
        self.uri = (uri or "").strip() or None
        self.db_name = db_name or "vegamovies_bot"
        self.ttl_seconds = max(60, int(ttl_seconds or 3600))
        self._client = None
        self._db = None
        self._mem_recent: dict[str, tuple[float, dict]] = {}
        self._mem_feed: dict[str, dict] = {}
        self._mem_review: dict[str, dict] = {}
        if self.uri and MongoClient is not None:
            self._connect()

    def _connect(self) -> None:
        try:
            self._client = MongoClient(self.uri, serverSelectionTimeoutMS=6000, connectTimeoutMS=6000)
            self._client.admin.command("ping")
            self._db = self._client[self.db_name]
            # Auto-expire recent request cache entries after `expires_at` (1 hour default)
            self._db["recent_requests"].create_index("expires_at", expireAfterSeconds=0)
            self._db["feed_posts"].create_index("expires_at", expireAfterSeconds=0)
            self._db["review_jobs"].create_index("expires_at", expireAfterSeconds=0)
            logger.info("MongoDB connected (%s) with %ds TTL cache.", self.db_name, self.ttl_seconds)
        except Exception as exc:
            logger.warning("MongoDB unavailable (%s); falling back to local state.", exc)
            self._client = None
            self._db = None

    @property
    def enabled(self) -> bool:
        return self._db is not None

    # ---- Seen Feed URLs ----

    def is_seen_initialized(self) -> bool:
        if self._db is not None:
            try:
                return self._db["seen_feed"].count_documents({}, limit=1) > 0
            except Exception:
                pass
        return False

    def has_seen_feed(self, key: str) -> bool:
        if self._db is not None:
            try:
                return self._db["seen_feed"].find_one({"_id": key}, {"_id": 1}) is not None
            except Exception:
                pass
        return False

    def mark_seen_feed_bulk(self, keys: list[str]) -> None:
        if self._db is None or not keys:
            return
        now = datetime.now(timezone.utc)
        for k in keys:
            if not k:
                continue
            try:
                self._db["seen_feed"].update_one(
                    {"_id": k},
                    {"$setOnInsert": {"_id": k, "created_at": now}},
                    upsert=True,
                )
            except Exception:
                pass

    # ---- 1-Hour TTL Recent Request Cache ----

    def get_recent_request(self, norm_key: str) -> dict | None:
        now_ts = time.time()
        if self._db is not None:
            try:
                doc = self._db["recent_requests"].find_one({"_id": norm_key})
                if doc:
                    exp = doc.get("expires_at")
                    if isinstance(exp, datetime) and exp.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc):
                        return doc
                    return None
            except Exception:
                pass

        cached = self._mem_recent.get(norm_key)
        if cached:
            exp_ts, doc = cached
            if exp_ts > now_ts:
                return doc
            self._mem_recent.pop(norm_key, None)
        return None

    def set_recent_request(self, norm_key: str, title: str, requested_by: str | None = None, status: str = "processed") -> None:
        now = datetime.now(timezone.utc)
        exp = now + timedelta(seconds=self.ttl_seconds)
        doc = {
            "_id": norm_key,
            "title": title,
            "requested_by": requested_by,
            "status": status,
            "created_at": now.isoformat(),
            "expires_at": exp,
        }
        self._mem_recent[norm_key] = (time.time() + self.ttl_seconds, doc)
        # Prune expired local entries lazily
        if len(self._mem_recent) > 500:
            now_ts = time.time()
            for k, (et, _) in list(self._mem_recent.items()):
                if et <= now_ts:
                    self._mem_recent.pop(k, None)

        if self._db is not None:
            try:
                self._db["recent_requests"].replace_one({"_id": norm_key}, doc, upsert=True)
            except Exception as exc:
                logger.debug("Mongo set_recent_request error: %s", exc)

    # ---- Feed Post Cards (for Instant Download / Set Thumbnail callbacks across restarts) ----

    def save_feed_post(self, feed_id: str, data: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)
        payload = {
            **data,
            "_id": feed_id,
            "expires_at": now + timedelta(days=14),
        }
        self._mem_feed[feed_id] = dict(payload)
        if self._db is not None:
            try:
                self._db["feed_posts"].replace_one({"_id": feed_id}, payload, upsert=True)
            except Exception as exc:
                logger.debug("Mongo save_feed_post error: %s", exc)

    def get_feed_post(self, feed_id: str) -> dict | None:
        if feed_id in self._mem_feed:
            return self._mem_feed[feed_id]
        if self._db is not None:
            try:
                doc = self._db["feed_posts"].find_one({"_id": feed_id})
                if doc:
                    self._mem_feed[feed_id] = doc
                    return doc
            except Exception:
                pass
        return None

    # ---- Review Jobs (survive Koyeb redeploy/restart) ----

    def save_review_job(self, short_id: str, data: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)
        payload = {
            **data,
            "_id": short_id,
            "expires_at": now + timedelta(days=7),
        }
        self._mem_review[short_id] = dict(payload)
        if self._db is not None:
            try:
                self._db["review_jobs"].replace_one({"_id": short_id}, payload, upsert=True)
            except Exception as exc:
                logger.debug("Mongo save_review_job error: %s", exc)

    def get_review_job(self, short_id: str) -> dict | None:
        if short_id in self._mem_review:
            return self._mem_review[short_id]
        if self._db is not None:
            try:
                doc = self._db["review_jobs"].find_one({"_id": short_id})
                if doc:
                    self._mem_review[short_id] = doc
                    return doc
            except Exception:
                pass
        return None

    def delete_review_job(self, short_id: str) -> None:
        self._mem_review.pop(short_id, None)
        if self._db is not None:
            try:
                self._db["review_jobs"].delete_one({"_id": short_id})
            except Exception:
                pass
