"""
Global Multi-Task Live Status Dashboard & Concurrency Pools
===========================================================
Provides:
- Process / Download / Upload worker semaphores (e.g. 2 process, 2 download, 3 upload)
- Round-robin multi-client upload routing (`EXTRA_BOT_TOKENS`, `PREMIUM_SESSION_STRING`)
- Live WZML-X / LOG CHANNEL style dashboard message showing active tasks, queues,
  CPU/RAM/Free disk/Uptime, and aggregate DL/UL speeds without FloodWait spam.
"""

import asyncio
from dataclasses import dataclass, field
import html
import logging
import os
from pathlib import Path
import secrets
import shutil
import time

from cbgram import Client
from cbgram.enums import ParseMode
from cbgram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.config import BotConfig

logger = logging.getLogger("vegamovies.status")


def _format_bytes(num_bytes: float) -> str:
    size = float(max(0.0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024.0
    return f"{int(num_bytes)}B"


def _format_duration(seconds: float) -> str:
    secs = max(0, int(seconds))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m}m{s}s"
    if m > 0:
        return f"{m}m{s}s"
    return f"{s}s"


def _render_circle_bar(percent: float, width: int = 10) -> str:
    pct = max(0.0, min(100.0, float(percent)))
    exact = (pct / 100.0) * width
    full = int(exact)
    frac = exact - full
    if full >= width:
        return "⬤" * width
    partial = "◔" if frac >= 0.25 else "○"
    empty = max(0, width - full - 1)
    return "⬤" * full + partial + "○" * empty


class _SysMetricsReader:
    """Lightweight cross-platform CPU/RAM/Disk metrics without external dependencies."""

    def __init__(self, target_dir: Path, start_ts: float):
        self.target_dir = target_dir
        self.start_ts = start_ts
        self._prev_cpu: tuple[int, int] | None = None

    def _read_cpu_pct(self) -> float | None:
        try:
            import psutil  # type: ignore
            return float(psutil.cpu_percent(interval=None))
        except Exception:
            pass

        stat_path = Path("/proc/stat")
        if stat_path.exists():
            try:
                first = stat_path.read_text().splitlines()[0].split()
                if first and first[0] == "cpu":
                    vals = [int(x) for x in first[1:]]
                    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                    total = sum(vals)
                    if self._prev_cpu is not None:
                        p_idle, p_total = self._prev_cpu
                        d_total = total - p_total
                        d_idle = idle - p_idle
                        self._prev_cpu = (idle, total)
                        if d_total > 0:
                            return max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0))
                    self._prev_cpu = (idle, total)
            except Exception:
                pass

        if hasattr(os, "getloadavg"):
            try:
                cores = os.cpu_count() or 1
                return max(0.0, min(100.0, (os.getloadavg()[0] / cores) * 100.0))
            except Exception:
                pass
        return None

    def _read_ram_pct(self) -> float | None:
        try:
            import psutil  # type: ignore
            return float(psutil.virtual_memory().percent)
        except Exception:
            pass

        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            try:
                kv: dict[str, int] = {}
                for line in meminfo.read_text().splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        kv[parts[0].rstrip(":")] = int(parts[1])
                tot = kv.get("MemTotal") or 0
                avail = kv.get("MemAvailable")
                if avail is None:
                    avail = (kv.get("MemFree") or 0) + (kv.get("Buffers") or 0) + (kv.get("Cached") or 0)
                if tot > 0:
                    return max(0.0, min(100.0, ((tot - avail) / tot) * 100.0))
            except Exception:
                pass
        return None

    def snapshot(self) -> dict:
        free_bytes = 0
        try:
            check_dir = self.target_dir if self.target_dir.exists() else Path(".")
            free_bytes = shutil.disk_usage(check_dir).free
        except Exception:
            pass
        return {
            "cpu_pct": self._read_cpu_pct(),
            "ram_pct": self._read_ram_pct(),
            "free_bytes": free_bytes,
            "uptime_s": time.monotonic() - self.start_ts,
        }


@dataclass
class TaskEntry:
    task_id: str
    title: str
    stage: str = "Searching..."      # "Searching...", "Queued...", "Downloading...", "Uploading..."
    source: str = ""
    mode_tag: str = "#Search » #Queue"
    req_id: str = ""
    cancel_id: str = field(default_factory=lambda: secrets.token_hex(3))
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False
    percent: float = 0.0
    processed_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta: str = ""
    started_at: float = field(default_factory=time.monotonic)


class GlobalStatusManager:
    """
    Shared coordinator across all concurrent `#NoResults` jobs:
    - Holds `process_sem`, `download_sem`, `upload_sem`
    - Routes parallel uploads round-robin across `upload_clients` / `premium_clients`
    - Maintains a single rate-limited, paginated live WZML-X progress message with Cancel IDs
    """

    def __init__(self, main_client: Client, config: BotConfig):
        self.main_client = main_client
        self.config = config
        self.process_sem = asyncio.Semaphore(config.process_workers)
        self.download_sem = asyncio.Semaphore(config.download_workers)
        self.upload_sem = asyncio.Semaphore(config.upload_workers)

        self.start_ts = time.monotonic()
        self.metrics = _SysMetricsReader(config.download_dir, self.start_ts)

        self.queued_requests: list[tuple[str, str]] = []  # [(req_id, query)]
        self.queued_cancels: dict[str, tuple[str, asyncio.Event]] = {}  # req_id -> (cancel_id, event)
        self.active_tasks: dict[str, TaskEntry] = {}
        self.completed_count: int = 0
        self.failed_count: int = 0

        self.page_size: int = max(3, int(os.getenv("STATUS_PAGE_SIZE", "5") or "5"))
        self.current_page: int = 0

        self._bot_rr = 0
        self._prem_rr = 0
        self._lock = asyncio.Lock()

        self._status_msg = None
        self._status_chat_id: int | str | None = config.log_channel_id or config.file_channel_id
        self._last_text = ""
        self._last_markup_sig = ""
        self._last_edit_ts = 0.0
        self._min_interval = 4.5
        self._refresher_task: asyncio.Task | None = None
        self._wake_event = asyncio.Event()

    def pick_upload_client(self, needs_premium: bool = False) -> Client:
        if needs_premium:
            pool = [c for c in (self.config.premium_clients or []) if c is not None]
            if not pool and self.config.premium_client is not None:
                pool = [self.config.premium_client]  # type: ignore[list-item]
            if pool:
                chosen = pool[self._prem_rr % len(pool)]
                self._prem_rr += 1
                return chosen  # type: ignore[return-value]
            return self.main_client

        pool = [c for c in (self.config.upload_clients or []) if c is not None]
        if not pool:
            return self.main_client
        chosen = pool[self._bot_rr % len(pool)]
        self._bot_rr += 1
        return chosen  # type: ignore[return-value]

    def _wake(self) -> None:
        self._wake_event.set()
        if (self._refresher_task is None or self._refresher_task.done()) and self._status_chat_id:
            try:
                loop = asyncio.get_running_loop()
                self._refresher_task = loop.create_task(self._refresh_loop())
            except RuntimeError:
                pass

    def _new_cancel_id(self) -> str:
        existing = {t.cancel_id for t in self.active_tasks.values()} | {cid for cid, _ in self.queued_cancels.values()}
        for _ in range(10):
            cid = secrets.token_hex(3)
            if cid not in existing:
                return cid
        return secrets.token_hex(4)

    def enqueue_request(self, req_id: str, query: str) -> asyncio.Event:
        if not any(rid == req_id for rid, _ in self.queued_requests):
            self.queued_requests.append((req_id, query))
        if req_id not in self.queued_cancels:
            self.queued_cancels[req_id] = (self._new_cancel_id(), asyncio.Event())
        self._wake()
        return self.queued_cancels[req_id][1]

    def is_request_cancelled(self, req_id: str) -> bool:
        pair = self.queued_cancels.get(req_id)
        return bool(pair and pair[1].is_set())

    def start_processing_request(self, req_id: str) -> None:
        self.queued_requests = [(rid, q) for rid, q in self.queued_requests if rid != req_id]
        self._wake()

    def clear_request_tracking(self, req_id: str) -> None:
        self.queued_requests = [(rid, q) for rid, q in self.queued_requests if rid != req_id]
        self.queued_cancels.pop(req_id, None)
        self._wake()

    def register_task(
        self,
        task_id: str,
        title: str,
        stage: str = "Searching...",
        source: str = "",
        mode_tag: str = "#Direct » #Upload",
        req_id: str = "",
        cancel_event: asyncio.Event | None = None,
    ) -> TaskEntry:
        entry = TaskEntry(
            task_id=task_id,
            title=title,
            stage=stage,
            source=source,
            mode_tag=mode_tag,
            req_id=req_id,
            cancel_id=self._new_cancel_id(),
            cancel_event=cancel_event or asyncio.Event(),
        )
        self.active_tasks[task_id] = entry
        self._wake()
        return entry

    def update_task(
        self,
        task_id: str,
        stage: str | None = None,
        title: str | None = None,
        source: str | None = None,
        mode_tag: str | None = None,
        current: int | None = None,
        total: int | None = None,
        percent: float | None = None,
        speed_bps: float | None = None,
        eta: str | int | float | None = None,
        reset_timer: bool = False,
    ) -> None:
        entry = self.active_tasks.get(task_id)
        if not entry:
            return
        was_waiting = "queued" in entry.stage.lower() or "waiting" in entry.stage.lower()
        if stage is not None:
            entry.stage = stage
            now_waiting = "queued" in stage.lower() or "waiting" in stage.lower()
            if reset_timer or (was_waiting and not now_waiting):
                entry.started_at = time.monotonic()
        elif reset_timer:
            entry.started_at = time.monotonic()
        if title is not None:
            entry.title = title
        if source is not None:
            entry.source = source
        if mode_tag is not None:
            entry.mode_tag = mode_tag
        if current is not None:
            entry.processed_bytes = max(0, int(current))
        if total is not None:
            entry.total_bytes = max(0, int(total))
        if percent is not None:
            entry.percent = float(percent)
        elif entry.total_bytes > 0:
            entry.percent = (entry.processed_bytes * 100.0) / entry.total_bytes
        if speed_bps is not None:
            entry.speed_bps = max(0.0, float(speed_bps))
        if eta is not None and str(eta).strip() != "":
            if isinstance(eta, (int, float)):
                entry.eta = _format_duration(float(eta))
            else:
                entry.eta = str(eta).strip()
        elif entry.speed_bps > 0 and entry.total_bytes > entry.processed_bytes:
            entry.eta = _format_duration((entry.total_bytes - entry.processed_bytes) / entry.speed_bps)
        self._wake()

    def finish_task(self, task_id: str, success: bool = True) -> None:
        removed = self.active_tasks.pop(task_id, None)
        if removed is not None:
            if removed.cancelled:
                pass
            elif success:
                self.completed_count += 1
            else:
                self.failed_count += 1
        self._wake()

    def cancel_by_id(self, raw_id: str) -> tuple[bool, str]:
        cid = (raw_id or "").strip().lstrip("/").lower()
        if cid.startswith("cancel_"):
            cid = cid[len("cancel_"):]
        if "@" in cid:
            cid = cid.split("@", 1)[0]
        if not cid:
            return False, "Cancel ID missing."

        for t in list(self.active_tasks.values()):
            if t.cancel_id.lower() == cid or t.task_id.lower() == cid:
                t.cancelled = True
                t.cancel_event.set()
                if "queued" in t.stage.lower() or "waiting" in t.stage.lower():
                    t.stage = "Cancelled (Skipping...)"
                else:
                    t.stage = "Cancelling..."
                self._wake()
                return True, f"🛑 Cancelled: <code>{html.escape(t.title[:55])}</code> (<code>/cancel_{t.cancel_id}</code>)"

        for req_id, (q_cid, ev) in list(self.queued_cancels.items()):
            if q_cid.lower() == cid or req_id.lower() == cid:
                ev.set()
                matched_q = next((q for rid, q in self.queued_requests if rid == req_id), req_id)
                self.queued_requests = [(rid, q) for rid, q in self.queued_requests if rid != req_id]
                self._wake()
                return True, f"🛑 Cancelled queued request: <code>{html.escape(str(matched_q)[:55])}</code> (<code>/cancel_{q_cid}</code>)"

        return False, f"⚠️ Koi active ya queued task ID <code>{html.escape(cid)}</code> nahi mila."

    def cancel_all(self) -> int:
        count = 0
        for t in list(self.active_tasks.values()):
            if not t.cancelled:
                t.cancelled = True
                t.cancel_event.set()
                t.stage = "Cancelling..."
                count += 1
        for req_id, (_, ev) in list(self.queued_cancels.items()):
            if not ev.is_set():
                ev.set()
                count += 1
        self.queued_requests.clear()
        self._wake()
        return count

    def _ordered_display_items(self) -> tuple[list[tuple[str, object]], int, int]:
        tasks = list(self.active_tasks.values())
        running: list[TaskEntry] = []
        waiting: list[TaskEntry] = []
        for t in tasks:
            low = t.stage.lower()
            if "queued" in low or "waiting" in low:
                waiting.append(t)
            else:
                running.append(t)

        items: list[tuple[str, object]] = []
        for t in running:
            items.append(("active", t))
        for t in waiting:
            items.append(("queued_task", t))
        for req_id, query in self.queued_requests:
            q_cid = self.queued_cancels.get(req_id, ("", None))[0]
            items.append(("queued_req", (req_id, query, q_cid)))
        return items, len(running), len(waiting) + len(self.queued_requests)

    def change_page(self, action: str) -> int:
        items, _, _ = self._ordered_display_items()
        total_pages = max(1, (len(items) + self.page_size - 1) // self.page_size)
        if action == "prev":
            self.current_page = (self.current_page - 1) % total_pages
        elif action == "next":
            self.current_page = (self.current_page + 1) % total_pages
        else:
            self.current_page = max(0, min(self.current_page, total_pages - 1))
        return self.current_page

    def render_view(self) -> tuple[str, InlineKeyboardMarkup | None]:
        items, running_count, waiting_count = self._ordered_display_items()
        all_tasks = list(self.active_tasks.values())
        snap = self.metrics.snapshot()

        dl_speed_total = sum(t.speed_bps for t in all_tasks if "download" in t.stage.lower())
        ul_speed_total = sum(t.speed_bps for t in all_tasks if "upload" in t.stage.lower())

        total_items = len(items)
        total_pages = max(1, (total_items + self.page_size - 1) // self.page_size)
        if self.current_page >= total_pages:
            self.current_page = max(0, total_pages - 1)
        elif self.current_page < 0:
            self.current_page = 0

        start = self.current_page * self.page_size
        page_items = items[start:start + self.page_size]
        blocks: list[str] = []

        for idx, (kind, payload) in enumerate(page_items, start=start + 1):
            if kind == "active":
                t = payload  # type: ignore[assignment]
                bar = _render_circle_bar(t.percent)
                elapsed = _format_duration(time.monotonic() - t.started_at)
                src_txt = f" | <code>{html.escape(t.source)}</code>" if t.source else ""
                icon = "⬆️" if "upload" in t.stage.lower() else ("🔎" if "search" in t.stage.lower() else "💡")
                proc_txt = _format_bytes(t.processed_bytes)
                tot_txt = _format_bytes(t.total_bytes) if t.total_bytes else "--"
                spd_txt = f"{_format_bytes(t.speed_bps)}/s" if t.speed_bps else "0B/s"
                eta_txt = html.escape(t.eta or "--")

                block = (
                    f"<b>{idx}. {html.escape(t.title[:90])}</b>\n"
                    f"╭{icon} <b>{html.escape(t.stage)}</b>{src_txt}\n"
                    f"├ [{bar}] » <b>{t.percent:.2f}%</b>\n"
                    f"├ Processed: <code>{proc_txt}</code> / <code>{tot_txt}</code>\n"
                    f"├ Speed: <code>{spd_txt}</code> | ETA: <code>{eta_txt}</code>\n"
                    f"├ Elapsed: <code>{elapsed}</code>\n"
                    f"├ Mode: <code>{html.escape(t.mode_tag)}</code>\n"
                    f"╰ Cancel: /cancel_{t.cancel_id}"
                )
                blocks.append(block)
            elif kind == "queued_task":
                t = payload  # type: ignore[assignment]
                src_txt = f" | <code>{html.escape(t.source)}</code>" if t.source else ""
                block = (
                    f"<b>{idx}. {html.escape(t.title[:90])}</b>\n"
                    f"╭⏳ <b>{html.escape(t.stage)}</b>{src_txt}\n"
                    f"╰ Cancel: /cancel_{t.cancel_id}"
                )
                blocks.append(block)
            else:
                req_id, query, q_cid = payload  # type: ignore[misc]
                cancel_part = f"\n╰ Cancel: /cancel_{q_cid}" if q_cid else ""
                block = (
                    f"<b>{idx}. 🎬 {html.escape(str(query)[:85])}</b>\n"
                    f"╭⏳ <b>Queued Request (Waiting Worker)</b>"
                    f"{cancel_part}"
                )
                blocks.append(block)

        if not blocks:
            blocks.append("✅ <b>Idle</b> — All queued tasks finished.")

        cpu_str = f"{snap['cpu_pct']:.1f}%" if snap["cpu_pct"] is not None else "N/A"
        ram_str = f"{snap['ram_pct']:.1f}%" if snap["ram_pct"] is not None else "N/A"
        free_str = _format_bytes(snap["free_bytes"])
        uptime_str = _format_duration(snap["uptime_s"])

        page_line = f" | <b>Page:</b> <code>{self.current_page + 1}/{total_pages}</code>" if total_items > 0 else ""
        cancel_all_line = "\n<b>🛑 Cancel All:</b> /cancelall" if total_items > 0 else ""

        footer = (
            "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬\n"
            f"<b>Running:</b> <code>{running_count}</code> | "
            f"<b>Queued:</b> <code>{waiting_count}</code> | "
            f"<b>Done:</b> <code>{self.completed_count}</code>{page_line}\n"
            f"<b>Cpu:</b> <code>{cpu_str}</code> | <b>Free:</b> <code>{free_str}</code>\n"
            f"<b>Ram:</b> <code>{ram_str}</code> | <b>Uptime:</b> <code>{uptime_str}</code>\n"
            f"<b>DL:</b> <code>{_format_bytes(dl_speed_total)}/s</code> | "
            f"<b>UL:</b> <code>{_format_bytes(ul_speed_total)}/s</code>"
            f"{cancel_all_line}"
        )
        blocks.append(footer)
        text = "\n".join(blocks)[:4090]

        markup: InlineKeyboardMarkup | None = None
        if total_items > 0:
            if total_pages > 1:
                markup = InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("◀️ Prev", callback_data="status_pg:prev"),
                            InlineKeyboardButton(f"📄 {self.current_page + 1}/{total_pages} 🔄", callback_data="status_pg:refresh"),
                            InlineKeyboardButton("Next ▶️", callback_data="status_pg:next"),
                        ]
                    ]
                )
            else:
                markup = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🔄 Refresh (1/1)", callback_data="status_pg:refresh")]]
                )
        return text, markup

    def render_text(self) -> str:
        text, _ = self.render_view()
        return text

    async def _push_status_update(self, force: bool = False) -> None:
        if not self._status_chat_id:
            return
        now = time.monotonic()
        if not force and (now - self._last_edit_ts) < self._min_interval:
            return

        has_work = bool(self.active_tasks or self.queued_requests)
        async with self._lock:
            if not has_work:
                if self._status_msg is not None:
                    # Delete temp dashboard if sharing FILE_CHANNEL_ID; show Idle summary in dedicated LOG_CHANNEL_ID
                    if self.config.log_channel_id and self._status_chat_id == self.config.log_channel_id:
                        idle_txt, idle_markup = self.render_view()
                        if idle_txt != self._last_text or self._last_markup_sig != "none":
                            try:
                                await self._status_msg.edit_text(
                                    idle_txt,
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=idle_markup,
                                )
                                self._last_text = idle_txt
                                self._last_markup_sig = "none"
                                self._last_edit_ts = time.monotonic()
                            except Exception:
                                pass
                    else:
                        try:
                            await self._status_msg.delete()
                        except Exception:
                            pass
                        self._status_msg = None
                        self._last_text = ""
                        self._last_markup_sig = ""
                return

            text, markup = self.render_view()
            items, _, _ = self._ordered_display_items()
            total_pages = max(1, (len(items) + self.page_size - 1) // self.page_size)
            markup_sig = f"{self.current_page}/{total_pages}"
            if text == self._last_text and markup_sig == self._last_markup_sig and self._status_msg is not None:
                return

            try:
                if self._status_msg is None:
                    self._status_msg = await self.main_client.send_message(
                        chat_id=self._status_chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                else:
                    await self._status_msg.edit_text(
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=markup,
                    )
                self._last_text = text
                self._last_markup_sig = markup_sig
                self._last_edit_ts = time.monotonic()
            except Exception as exc:
                msg_low = str(exc).lower()
                if "message_id_invalid" in msg_low or "message to edit not found" in msg_low:
                    self._status_msg = None
                logger.debug("Status dashboard update skipped: %s", exc)

    async def _refresh_loop(self) -> None:
        while True:
            self._wake_event.clear()
            await self._push_status_update(force=True)
            while self.active_tasks or self.queued_requests:
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=self._min_interval)
                except asyncio.TimeoutError:
                    pass
                self._wake_event.clear()
                await self._push_status_update(force=False)
                await asyncio.sleep(self._min_interval)
            await self._push_status_update(force=True)
            # Wait briefly for any brand-new incoming request before exiting loop
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                if not (self.active_tasks or self.queued_requests):
                    break
