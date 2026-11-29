"""Real-time run log: in-stage ticks must reach runlog.jsonl.

The user's complaint was a 5m42s ASR pass silently sitting between two log
lines. In-stage progress now logs too, but rate-limited per course so an
80-frame OCR pass does not add 80 rows.

Covered here:
  1. a tick lands in runlog.jsonl with stage / message / progress;
  2. the same tick also moves the live panel (status.json);
  3. rapid ticks collapse to one log row while the panel still advances;
  4. milestones (set_stage) are never rate-limited, and inherit the bar.

Isolation: `app_api` redirects CONFIG_PATH / DATA_DIR only, so every test here
also points COURSES_DIR at tmp_path — otherwise the runlog would be appended to
the real data/courses tree.
"""
from __future__ import annotations

import json

import pytest

CID = "20260101000000-abc123"


@pytest.fixture()
def log_api(app_api, tmp_path, monkeypatch):
    """server module with the course tree pointed at a throwaway directory."""
    _, server = app_api
    monkeypatch.setattr(server, "COURSES_DIR", tmp_path / "courses")
    server._RUNLOG_TICK_AT.clear()
    server._RUNLOG_TICK_PENDING.clear()
    server._RUNLOG_TICK_LAST.clear()
    return server


def _runlog(server, cid: str = CID) -> list[dict]:
    path = server.course_dir(cid) / "runlog.jsonl"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _status(server, cid: str = CID) -> dict:
    path = server.course_dir(cid) / "status.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_progress_tick_logs_and_moves_the_panel(log_api):
    cb = log_api._progress_pair(CID, "ocr", 0.72, 0.18)
    cb(0.5, "OCR 识别 12/24 帧…")

    rows = _runlog(log_api)
    assert len(rows) == 1, rows
    assert rows[0]["stage"] == "ocr"
    assert rows[0]["message"] == "OCR 识别 12/24 帧…"
    assert abs(rows[0]["progress"] - 0.81) < 1e-6

    st = _status(log_api)
    assert st["detail"] == "OCR 识别 12/24 帧…"
    assert abs(st["progress"] - 0.81) < 1e-6


def test_rapid_ticks_collapse_to_one_row_but_panel_keeps_up(log_api):
    cb = log_api._progress_pair(CID, "transcribing", 0.15, 0.55)
    for i in range(6):
        cb(i / 10.0, f"第 {i} 帧")

    rows = _runlog(log_api)
    assert len(rows) == 1, [r["message"] for r in rows]      # within the 1.5s gap
    assert rows[0]["message"] == "第 0 帧"
    # the panel is NOT throttled: it shows the newest tick
    assert _status(log_api)["detail"] == "第 5 帧"


def test_milestones_are_never_rate_limited(log_api):
    log_api.set_stage(CID, "preparing", "校验媒体 A/V 时长一致性…", 0.02)
    log_api.set_stage(CID, "preparing", "媒体时长 9分11秒，A/V 时长一致", 0.03)
    log_api.set_stage(CID, "subtitles", "无内嵌字幕轨", 0.08)

    rows = _runlog(log_api)
    assert [r["message"] for r in rows] == [
        "校验媒体 A/V 时长一致性…", "媒体时长 9分11秒，A/V 时长一致", "无内嵌字幕轨"]
    assert [r["progress"] for r in rows] == [0.02, 0.03, 0.08]


def test_milestone_after_ticks_inherits_the_current_percentage(log_api):
    """The ASR note_cb path: a milestone keeps the bar where the ticks left it."""
    log_api._progress_pair(CID, "transcribing", 0.15, 0.55)(
        0.6, "腾讯云识别中 · 已等待 12s")
    log_api.set_stage(CID, "transcribing", "已提交腾讯云整段识别任务（TaskId=99）")

    rows = _runlog(log_api)
    assert len(rows) == 2, rows
    assert rows[-1]["message"] == "已提交腾讯云整段识别任务（TaskId=99）"
    assert rows[-1]["progress"] == rows[0]["progress"]


def test_suppressed_tick_is_flushed_when_the_gate_reopens(log_api):
    """A time-gated tick is not dropped: it flushes before the next tick
    that passes both gates, so the log never lags behind the live panel."""
    cb = log_api._progress_pair(CID, "ocr", 0.72, 0.18)
    cb(0.02, "定位字幕区域…已采样 11/12 帧")          # passes the gates -> logged
    cb(0.20, "字幕区域已定位：裁切画面 66% 以下")      # passes step, hits the 1.5s gap -> pending
    assert len(_runlog(log_api)) == 1

    log_api._RUNLOG_TICK_AT.clear()                   # simulate the gate reopening
    cb(0.40, "扫描字幕切换点… 10%")
    rows = _runlog(log_api)
    assert [r["message"] for r in rows] == [
        "定位字幕区域…已采样 11/12 帧",
        "字幕区域已定位：裁切画面 66% 以下",
        "扫描字幕切换点… 10%",
    ]


def test_stale_pending_tick_is_discarded_not_flushed(log_api):
    """A pending tick older than 2x the gap never leaks into a later run."""
    import time as _time
    cb = log_api._progress_pair(CID, "ocr", 0.72, 0.18)
    cb(0.02, "第一帧")
    cb(0.20, "第二帧")                                # pending
    # age the pending entry past the freshness window
    cid_pending = log_api._RUNLOG_TICK_PENDING[CID]
    log_api._RUNLOG_TICK_PENDING[CID] = (
        _time.time() - 3600, cid_pending[1])
    log_api._RUNLOG_TICK_AT.clear()
    cb(0.40, "新的一帧")
    rows = _runlog(log_api)
    assert [r["message"] for r in rows] == ["第一帧", "新的一帧"]


def test_noise_ticks_advance_too_little_for_the_log(log_api):
    """抽帧 emits one tick per frame (~0.002 overall each): only the first
    reaches the log, the rest are noise — but the panel keeps every one."""
    cb = log_api._progress_pair(CID, "ocr", 0.72, 0.18)
    for i in range(1, 7):
        cb(0.30 + 0.27 * i / 26.0, f"抽帧中… 已提取 {i}/26 帧")

    rows = _runlog(log_api)
    assert [r["message"] for r in rows] == ["抽帧中… 已提取 1/26 帧"], rows
    assert _status(log_api)["detail"] == "抽帧中… 已提取 6/26 帧"


def test_stage_change_resets_the_step_gate(log_api):
    """A new stage starts a fresh log chapter even if the bar barely moved."""
    a = log_api._progress_pair(CID, "transcribing", 0.15, 0.55)
    b = log_api._progress_pair(CID, "ocr", 0.14, 0.55)   # same pct on purpose
    a(0.5, "转写完成")
    log_api._RUNLOG_TICK_AT.clear()                      # reopen the 1.5s gate
    b(0.5, "定位字幕区域…")

    rows = _runlog(log_api)
    assert [r["stage"] for r in rows] == ["transcribing", "ocr"], rows
    assert abs(rows[1]["progress"] - rows[0]["progress"]) < 0.02


def test_fmt_dur_reads_like_a_human(log_api):
    assert log_api._fmt_dur(42) == "42秒"
    assert log_api._fmt_dur(551.4) == "9分11秒"
    assert log_api._fmt_dur(0) == "0秒"
