"""Per-sentence deletion is stored in the per-user calibration file.

The reader's 🗑 button hides a sentence from 精读全文 / 长难句 / 跟读; that
choice must survive a page reload (GET /api/courses/{cid}) and be readable via
the calibration endpoint. Deletion is per-user, like offsets and text edits.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

CID = "c_sentence_del"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def env(app_api, tmp_path, monkeypatch):
    client, server = app_api
    monkeypatch.setattr(server, "COURSES_DIR", tmp_path / "courses")
    cdir = tmp_path / "courses" / CID
    _write_json(cdir / "meta.json", {"id": CID, "material_id": "", "title": "删句测试"})
    _write_json(cdir / "status.json", {"stage": "ready", "detail": "", "progress": 1})
    _write_json(cdir / "lesson.json", {"sentences": [
        {"id": 0, "start": 0.0, "end": 1.0, "text": "first", "lang": "en"},
        {"id": 1, "start": 1.0, "end": 2.0, "text": "junk", "lang": "en"},
        {"id": 2, "start": 2.0, "end": 3.0, "text": "third", "lang": "en"},
    ]})
    _write_json(cdir / "source.json", {"segments": []})
    return client, cdir


def test_deleted_sentences_round_trip(env):
    client, _cdir = env

    resp = client.post(f"/api/courses/{CID}/calibration", json={
        "global_offset": 0, "overrides": {}, "text_edits": {},
        "deleted_sentences": [1],
    })
    assert resp.status_code == 200, resp.text

    # the course-load payload the study page actually reads
    course = client.get(f"/api/courses/{CID}").json()
    assert course["calibration"]["deleted_sentences"] == [1]

    # and the dedicated endpoint
    cal = client.get(f"/api/courses/{CID}/calibration").json()
    assert cal["deleted_sentences"] == [1]


def test_calibration_without_deleted_key_defaults_empty(env):
    client, _cdir = env

    client.post(f"/api/courses/{CID}/calibration", json={
        "global_offset": 0, "overrides": {}, "text_edits": {},
    })

    course = client.get(f"/api/courses/{CID}").json()
    assert course["calibration"]["deleted_sentences"] == []
