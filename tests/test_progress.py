from __future__ import annotations

import time as wall_time
from io import StringIO

import amp.progress as progress_module
from amp.progress import ProgressBar


def test_progress_bar_byte_stats_show_elapsed_time(monkeypatch) -> None:
    stream = StringIO()
    progress = ProgressBar(stream=stream)

    current_time = [0.0]
    monkeypatch.setattr(progress_module.time, "monotonic", lambda: current_time[0])

    progress.start_step(
        step=3,
        total_steps=4,
        label="Downloading package artifacts",
        total=1000,
        unit="bytes",
        detail="0/100 files",
        count_total=100,
        count_current=0,
    )
    current_time[0] = 1.0
    progress.advance(
        amount=100,
        detail="1/100 files",
        count_current=1,
        completed_sample_bytes=100,
        completed_sample_elapsed=0.25,
    )

    last_frame = stream.getvalue().split("\r")[-1]
    assert "100 B/1000 B" in last_frame
    assert "100 B/s" in last_frame
    assert "elapsed 00:01" in last_frame
    assert "ETA" not in last_frame


def test_progress_bar_item_stats_show_elapsed_time(monkeypatch) -> None:
    stream = StringIO()
    progress = ProgressBar(stream=stream)

    current_time = [0.0]
    monkeypatch.setattr(progress_module.time, "monotonic", lambda: current_time[0])

    progress.start_step(
        step=1,
        total_steps=4,
        label="Checking package references",
        total=10,
        detail="0/10 items",
    )
    current_time[0] = 65.0
    progress.advance(amount=2, detail="2/10 items")

    last_frame = stream.getvalue().split("\r")[-1]
    assert "2/10, 8 left, elapsed 01:05" in last_frame
    assert "ETA" not in last_frame


def test_progress_bar_elapsed_refreshes_without_explicit_progress_updates(monkeypatch) -> None:
    stream = StringIO()
    progress = ProgressBar(stream=stream)

    current_time = [0.0]
    monkeypatch.setattr(progress_module.time, "monotonic", lambda: current_time[0])
    monkeypatch.setattr(progress_module, "_ELAPSED_REFRESH_INTERVAL_SECONDS", 0.01)

    progress.start_step(
        step=4,
        total_steps=4,
        label="Finalizing mirror state",
        total=1,
        detail="materializing package records",
    )
    current_time[0] = 65.0
    wall_time.sleep(0.03)
    snapshot = stream.getvalue().split("\r")[-1]
    progress.complete(label="Finalizing mirror state", detail="done")

    assert "elapsed 01:05" in snapshot
