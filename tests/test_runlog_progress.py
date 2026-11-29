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


def test_fmt_dur_reads_like_a_human(log_api):
    assert log_api._fmt_dur(42) == "42秒"
    assert log_api._fmt_dur(551.4) == "9分11秒"
    assert log_api._fmt_dur(0) == "0秒"
