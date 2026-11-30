from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field
from typing import TextIO

_ELAPSED_REFRESH_INTERVAL_SECONDS = 1.0


@dataclass
class ProgressBar:
    stream: TextIO = sys.stderr
    width: int = 28
    _active: bool = field(default=False, init=False, repr=False)
    _step: int = field(default=1, init=False, repr=False)
    _step_total: int = field(default=1, init=False, repr=False)
    _total: int = field(default=0, init=False, repr=False)
    _current: int = field(default=0, init=False, repr=False)
    _label: str = field(default="", init=False, repr=False)
    _detail: str = field(default="", init=False, repr=False)
    _unit: str = field(default="items", init=False, repr=False)
    _started_at: float = field(default=0.0, init=False, repr=False)
    _count_total: int | None = field(default=None, init=False, repr=False)
    _count_current: int | None = field(default=None, init=False, repr=False)
    _last_length: int = field(default=0, init=False, repr=False)
    _refresh_thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _refresh_stop: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def start_step(
        self,
        *,
        step: int,
        total_steps: int,
        label: str,
        total: int,
        unit: str = "items",
        detail: str | None = None,
        count_total: int | None = None,
        count_current: int | None = None,
    ) -> None:
        with self._lock:
            now = time.monotonic()
            if self._active:
                self._end_line()
            self._active = True
            self._step = step
            self._step_total = max(total_steps, 1)
            self._total = max(total, 0)
            self._current = 0
            self._label = label
            self._detail = detail or ""
            self._unit = unit
            self._started_at = now
            self._count_total = max(count_total, 0) if count_total is not None else None
            if self._count_total is None:
                self._count_current = None
            else:
                starting_count = 0 if count_current is None else count_current
                self._count_current = max(0, min(starting_count, self._count_total))
            self._ensure_refresh_thread_locked()
            self._render(now=now)

    def advance(
        self,
        *,
        amount: int = 1,
        label: str | None = None,
        detail: str | None = None,
        count_current: int | None = None,
        completed_sample_bytes: int | None = None,
        completed_sample_elapsed: float | None = None,
    ) -> None:
        with self._lock:
            now = time.monotonic()
            if not self._active:
                return
            self._current = max(0, min(self._total, self._current + amount))
            if label is not None:
                self._label = label
            if detail is not None:
                self._detail = detail
            if count_current is not None and self._count_total is not None:
                self._count_current = max(0, min(count_current, self._count_total))
            del completed_sample_bytes, completed_sample_elapsed
            self._render(now=now)

    def complete(
        self,
        *,
        label: str | None = None,
        detail: str | None = None,
        count_current: int | None = None,
    ) -> None:
        refresh_thread: threading.Thread | None = None
        with self._lock:
            now = time.monotonic()
            if not self._active:
                return
            self._current = self._total
            if label is not None:
                self._label = label
            if detail is not None:
                self._detail = detail
            if self._count_total is not None:
                if count_current is None:
                    self._count_current = self._count_total
                else:
                    self._count_current = max(0, min(count_current, self._count_total))
            self._render(final=True, now=now)
            self._active = False
            self._last_length = 0
            refresh_thread = self._stop_refresh_thread_locked()
        if refresh_thread is not None:
            refresh_thread.join(timeout=_ELAPSED_REFRESH_INTERVAL_SECONDS)

    def abort(self, label: str) -> None:
        refresh_thread: threading.Thread | None = None
        with self._lock:
            now = time.monotonic()
            if not self._active:
                self.stream.write(f"{label}\n")
                self.stream.flush()
                return
            self._label = label
            self._render(final=True, now=now)
            self._active = False
            self._last_length = 0
            refresh_thread = self._stop_refresh_thread_locked()
        if refresh_thread is not None:
            refresh_thread.join(timeout=_ELAPSED_REFRESH_INTERVAL_SECONDS)

    def _render(self, *, final: bool = False, now: float | None = None) -> None:
        render_now = time.monotonic() if now is None else now
        total_for_bar = max(self._total, 1)
        current_for_bar = self._current
        if self._total == 0 and final:
            current_for_bar = total_for_bar
        filled = int(self.width * current_for_bar / total_for_bar)
        bar = "#" * filled + "-" * (self.width - filled)
        percent = int(current_for_bar * 100 / total_for_bar)
        stats = self._format_stats(now=render_now)
        detail = f", {self._detail}" if self._detail else ""
        line = (
            f"Step {self._step}/{self._step_total} {self._label} "
            f"[{bar}] {percent:3d}% {stats}{detail}"
        )
        padding = " " * max(0, self._last_length - len(line))
        self.stream.write(f"\r{line}{padding}")
        if final:
            self.stream.write("\n")
        self.stream.flush()
        self._last_length = len(line)

    def _format_stats(self, *, now: float) -> str:
        elapsed_seconds = max(0.0, now - self._started_at)
        elapsed = _format_duration(elapsed_seconds)
        if self._unit == "bytes":
            remaining = max(0, self._total - self._current)
            rate = self._current / max(elapsed_seconds, 0.001)
            speed = f"{_format_bytes(int(rate))}/s" if rate > 0 else "-- B/s"
            return (
                f"{_format_bytes(self._current)}/{_format_bytes(self._total)}, "
                f"{_format_bytes(remaining)} left, {speed}, elapsed {elapsed}"
            )

        remaining = max(0, self._total - self._current)
        return f"{self._current}/{self._total}, {remaining} left, elapsed {elapsed}"

    def _end_line(self) -> None:
        self.stream.write("\n")
        self.stream.flush()

    def _ensure_refresh_thread_locked(self) -> None:
        if self._refresh_thread is not None and self._refresh_thread.is_alive():
            return
        self._refresh_stop.clear()
        self._refresh_thread = threading.Thread(
            target=self._refresh_loop,
            name="amp-progress-refresh",
            daemon=True,
        )
        self._refresh_thread.start()

    def _stop_refresh_thread_locked(self) -> threading.Thread | None:
        refresh_thread = self._refresh_thread
        if refresh_thread is None:
            return None
        self._refresh_stop.set()
        self._refresh_thread = None
        return refresh_thread

    def _refresh_loop(self) -> None:
        while not self._refresh_stop.wait(_ELAPSED_REFRESH_INTERVAL_SECONDS):
            with self._lock:
                if not self._active:
                    continue
                self._render(now=time.monotonic())


def _format_bytes(value: int) -> str:
    if value < 1024:
        return f"{value} B"
    size = float(value)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        size /= 1024.0
        if size < 1024.0 or unit == "TiB":
            return f"{size:.1f} {unit}"
    return f"{value} B"


def _format_duration(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"
