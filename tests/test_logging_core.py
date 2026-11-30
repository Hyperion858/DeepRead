"""Unified logging core + run-log history.

These tests are about the contract the rest of the app relies on:

* every entry is structured and carries the audit context (who/course/request);
* query is cursor-paginated and filters before truncating;
* rotation keeps a bounded archive that the API can actually list;
* a course run is addressable by ``run_id`` after it is archived, and ``seq``
  stays contiguous without rescanning the file.
"""
from __future__ import annotations

import json

import pytest

from pipeline import logging_core
from pipeline.runlog import RunLogStore


@pytest.fixture()
def log_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_core, "_STATE",
                        {"data_dir": None, "handler": None})
    logging_core.configure(tmp_path)
    yield tmp_path
    logging_core.configure(tmp_path)


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def test_log_event_writes_audit_fields(log_dir):
    logging_core.log_event(
        "action", "删除课程", data_dir=log_dir, course_id="c1",
        user_id="u1", username="alice", request_id="r1", ip="1.2.3.4",
        detail="理由: 重复", level="warn")

    rows = _lines(log_dir / "logs" / "action.jsonl")
    assert len(rows) == 1
    row = rows[0]
    assert row["category"] == "action"
    assert row["level"] == "warn"
    assert row["message"] == "删除课程"
    assert row["course_id"] == "c1"
    assert row["user_id"] == "u1"
    assert row["username"] == "alice"
    assert row["request_id"] == "r1"
    assert row["ip"] == "1.2.3.4"
    assert row["detail"] == "理由: 重复"
    assert row["id"]


def test_detail_and_url_secrets_are_redacted(log_dir):
    logging_core.log_event(
        "material", "导入", data_dir=log_dir,
        detail="https://example.com/v?token=SECRET&sig=ALSO_SECRET")
    row = _lines(log_dir / "logs" / "material.jsonl")[0]
    assert "SECRET" not in row["detail"]
    assert "token=***" in row["detail"]


def test_query_filters_and_cursor_pagination(log_dir):
    for i in range(5):
        logging_core.log_event(
            "action", f"事件 {i}", data_dir=log_dir, user_id="u1",
            course_id="c1" if i % 2 == 0 else "c2")
    logging_core.log_event("action", "别人的事件", data_dir=log_dir, user_id="u2")

    rows = logging_core.query_logs(
        log_dir, ["action"], keyword="事件", user_id="u1", limit=10)
    assert len(rows) == 5
    assert all(r["user_id"] == "u1" for r in rows)

    page1 = logging_core.query_logs_page(
        log_dir, ["action"], keyword="事件", user_id="u1", limit=2)
    assert len(page1["entries"]) == 2
    assert page1["next"]
    page2 = logging_core.query_logs_page(
        log_dir, ["action"], keyword="事件", user_id="u1", limit=2,
        **page1["next"])
    ids1 = {r["id"] for r in page1["entries"]}
    ids2 = {r["id"] for r in page2["entries"]}
    assert not (ids1 & ids2)


def test_rotation_keeps_listable_archives(tmp_path, monkeypatch, log_dir):
    monkeypatch.setattr(logging_core, "MAX_BYTES", 300)
    monkeypatch.setattr(logging_core, "KEEP", 2)
    # reconfigure so the handler picks up the tiny limit
    logging_core.configure(tmp_path)
    logging_core._STATE["handler"].max_bytes = 300
    logging_core._STATE["handler"].keep = 2
    for i in range(30):
        logging_core.log_event("runtime", f"entry {i}", data_dir=tmp_path,
                               detail="x" * 60)
    files = logging_core.list_log_files(tmp_path, "runtime")
    assert files[0]["current"] is True
    assert any(not f["current"] for f in files)
    assert len([f for f in files if not f["current"]]) <= 2


def test_tail_only_returns_bytes_appended_after_offset(log_dir):
    logging_core.log_event("runtime", "old", data_dir=log_dir)
    offsets = logging_core.file_end_offsets(log_dir, ["runtime"])
    logging_core.log_event("runtime", "new", data_dir=log_dir)
    rows, new_offsets = logging_core.read_log_tail(
        log_dir, ["runtime"], offsets)
    assert [r["message"] for r in rows] == ["new"]
    assert new_offsets["runtime"] > offsets["runtime"]


def test_clear_logs_truncates_current_and_removes_archives(log_dir):
    logging_core.log_event("action", "keep me", data_dir=log_dir)
    archive = log_dir / "logs" / "action.jsonl.1"
    archive.write_text('{"message":"old"}\n', encoding="utf-8")
    result = logging_core.clear_logs(log_dir, ["action"], include_archives=True)
    assert result["cleared"] == ["action"]
    assert result["removed_archives"] == 1
    assert (log_dir / "logs" / "action.jsonl").read_text(encoding="utf-8") == ""
    assert not archive.exists()


def test_runlog_seq_and_archive_history(tmp_path):
    courses = tmp_path / "courses"
    store = RunLogStore(lambda: courses, keep=3)
    cid = "20260101000000-abc123"
    (courses / cid).mkdir(parents=True)

    first = store.start(cid)
    for i in range(3):
        store.append(cid, {"stage": "ocr", "message": f"tick {i}"})
    store.finish(cid, "ready")

    rows = store.read(cid)["entries"]
    assert [r["seq"] for r in rows] == [1, 2, 3]
    assert all(r["run_id"] == first for r in rows)

    second = store.start(cid)
    store.append(cid, {"stage": "asr", "message": "new run"})
    store.finish(cid, "error")

    runs = store.list_runs(cid)
    assert {r["run_id"] for r in runs} == {first, second}
    archived = store.read(cid, first)["entries"]
    assert [r["message"] for r in archived] == ["tick 0", "tick 1", "tick 2"]
    assert store.read(cid)["entries"][0]["message"] == "new run"

    # A fresh process must not resurrect the finished active run as "running".
    restarted = RunLogStore(lambda: courses, keep=3)
    statuses = {r["run_id"]: r["status"] for r in restarted.list_runs(cid)}
    assert statuses[first] == "ready"
    assert statuses[second] == "error"


def test_runlog_read_new_does_not_skip_backlog(tmp_path):
    courses = tmp_path / "courses"
    store = RunLogStore(lambda: courses)
    cid = "c1"
    (courses / cid).mkdir(parents=True)
    store.start(cid)
    for i in range(5):
        store.append(cid, {"stage": "s", "message": str(i)})

    first = store.read_new(cid, 0, limit=2)
    assert [e["seq"] for e in first["entries"]] == [1, 2]
    second = store.read_new(cid, first["last_seq"], limit=2)
    assert [e["seq"] for e in second["entries"]] == [3, 4]
    third = store.read_new(cid, second["last_seq"], limit=2)
    assert [e["seq"] for e in third["entries"]] == [5]


def test_runlog_retention_drops_old_archives(tmp_path):
    courses = tmp_path / "courses"
    store = RunLogStore(lambda: courses, keep=2)
    cid = "c1"
    (courses / cid).mkdir(parents=True)
    run_ids = []
    for i in range(4):
        run_ids.append(store.start(cid))
        store.append(cid, {"stage": "s", "message": str(i)})
        store.finish(cid, "ready")
    runs = store.list_runs(cid)
    assert len(runs) <= 3          # active + 2 archived
    files = list((courses / cid).glob("runlog-*.jsonl"))
    assert len(files) <= 2
