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
import shutil
import time

from cbgram import Client
from cbgram.enums import ParseMode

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
    stage: str = "Searching..."      # "Searching...", "Downloading...", "Uploading..."
    source: str = ""
    mode_tag: str = "#Search » #Queue"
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
    - Maintains a single rate-limited live WZML-X progress message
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
        self.active_tasks: dict[str, TaskEntry] = {}
        self.completed_count: int = 0
        self.failed_count: int = 0

        self._bot_rr = 0
        self._prem_rr = 0
        self._lock = asyncio.Lock()

        self._status_msg = None
        self._status_chat_id: int | str | None = config.log_channel_id or config.file_channel_id
        self._last_text = ""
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

    def enqueue_request(self, req_id: str, query: str) -> None:
        self.queued_requests.append((req_id, query))
        self._wake()

    def start_processing_request(self, req_id: str) -> None:
        self.queued_requests = [(rid, q) for rid, q in self.queued_requests if rid != req_id]
        self._wake()

    def register_task(
        self,
        task_id: str,
        title: str,
        stage: str = "Downloading...",
        source: str = "",
        mode_tag: str = "#Direct » #Upload",
    ) -> TaskEntry:
        entry = TaskEntry(
            task_id=task_id,
            title=title,
            stage=stage,
            source=source,
            mode_tag=mode_tag,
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
    ) -> None:
        entry = self.active_tasks.get(task_id)
        if not entry:
            return
        if stage is not None:
            entry.stage = stage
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
            if success:
                self.completed_count += 1
            else:
                self.failed_count += 1
        self._wake()

    def render_text(self) -> str:
        tasks = list(self.active_tasks.values())
        snap = self.metrics.snapshot()
        max_shown = 8
        blocks: list[str] = []

        dl_speed_total = sum(t.speed_bps for t in tasks if "download" in t.stage.lower())
        ul_speed_total = sum(t.speed_bps for t in tasks if "upload" in t.stage.lower())

        for idx, t in enumerate(tasks[:max_shown], start=1):
            bar = _render_circle_bar(t.percent)
            elapsed = _format_duration(time.monotonic() - t.started_at)
            src_txt = f" | <code>{html.escape(t.source)}</code>" if t.source else ""
            icon = "⬆️" if "upload" in t.stage.lower() else ("🔎" if "search" in t.stage.lower() else "💡")
            proc_txt = _format_bytes(t.processed_bytes)
            tot_txt = _format_bytes(t.total_bytes) if t.total_bytes else "--"
            spd_txt = f"{_format_bytes(t.speed_bps)}/s" if t.speed_bps else "0B/s"
            eta_txt = html.escape(t.eta or "--")

            block = (
                f"<b>{idx}. {html.escape(t.title[:95])}</b>\n"
                f"╭{icon} <b>{html.escape(t.stage)}</b>{src_txt}\n"
                f"├ [{bar}] » <b>{t.percent:.2f}%</b>\n"
                f"├ Processed: <code>{proc_txt}</code> / <code>{tot_txt}</code>\n"
                f"├ Speed: <code>{spd_txt}</code> | ETA: <code>{eta_txt}</code>\n"
                f"├ Elapsed: <code>{elapsed}</code>\n"
                f"╰ Mode: <code>{html.escape(t.mode_tag)}</code>"
            )
            blocks.append(block)

        if len(tasks) > max_shown:
            blocks.append(f"<i>... +{len(tasks) - max_shown} more active task(s) running</i>")

        if self.queued_requests:
            q_names = ", ".join(f"<code>{html.escape(q[:28])}</code>" for _, q in self.queued_requests[:6])
            extra_q = f" (+{len(self.queued_requests) - 6} more)" if len(self.queued_requests) > 6 else ""
            blocks.append(f"⏳ <b>Queued ({len(self.queued_requests)}):</b> {q_names}{extra_q}")

        if not blocks:
            blocks.append("✅ <b>Idle</b> — All queued tasks finished.")

        cpu_str = f"{snap['cpu_pct']:.1f}%" if snap["cpu_pct"] is not None else "N/A"
        ram_str = f"{snap['ram_pct']:.1f}%" if snap["ram_pct"] is not None else "N/A"
        free_str = _format_bytes(snap["free_bytes"])
        uptime_str = _format_duration(snap["uptime_s"])

        footer = (
            "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬\n"
            f"<b>Tasks:</b> <code>{len(tasks)}</code> | "
            f"<b>Queued:</b> <code>{len(self.queued_requests)}</code> | "
            f"<b>Done:</b> <code>{self.completed_count}</code>\n"
            f"<b>Cpu:</b> <code>{cpu_str}</code> | <b>Free:</b> <code>{free_str}</code>\n"
            f"<b>Ram:</b> <code>{ram_str}</code> | <b>Uptime:</b> <code>{uptime_str}</code>\n"
            f"<b>DL:</b> <code>{_format_bytes(dl_speed_total)}/s</code> | "
            f"<b>UL:</b> <code>{_format_bytes(ul_speed_total)}/s</code>"
        )
        blocks.append(footer)
        return "\n".join(blocks)[:4090]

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
                        idle_txt = self.render_text()
                        if idle_txt != self._last_text:
                            try:
                                await self._status_msg.edit_text(idle_txt, parse_mode=ParseMode.HTML)
                                self._last_text = idle_txt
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
                return

            text = self.render_text()
            if text == self._last_text and self._status_msg is not None:
                return

            try:
                if self._status_msg is None:
                    self._status_msg = await self.main_client.send_message(
                        chat_id=self._status_chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await self._status_msg.edit_text(text=text, parse_mode=ParseMode.HTML)
                self._last_text = text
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
