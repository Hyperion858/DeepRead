"""Course-wide sentence deletion + restore.

Deletion lives in courses/<cid>/deleted_sentences.json (not per-user
calibration), records a snapshot of each removed sentence, and can be undone
one-by-one or all at once. Any user who can view the course may delete, by
design (no owner/admin gate).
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
    return client, server, cdir


def test_delete_is_course_wide_and_records_snapshot(env):
    client, _server, cdir = env

    resp = client.post(f"/api/courses/{CID}/sentences/1/delete")
    assert resp.status_code == 200, resp.text
    items = resp.json()["deleted_sentences"]
    assert [x["id"] for x in items] == [1]
    assert items[0]["text"] == "junk"          # snapshot for the restore list
    assert items[0]["start"] == 1.0 and items[0]["end"] == 2.0

    # persisted to the course-level file, and read back by the course payload
    on_disk = json.loads((cdir / "deleted_sentences.json").read_text(encoding="utf-8"))
    assert [x["id"] for x in on_disk["items"]] == [1]
    course = client.get(f"/api/courses/{CID}").json()
    assert [x["id"] for x in course["deleted_sentences"]] == [1]


def test_delete_is_idempotent(env):
    client, _server, _cdir = env

    client.post(f"/api/courses/{CID}/sentences/1/delete")
    resp = client.post(f"/api/courses/{CID}/sentences/1/delete")

    assert resp.status_code == 200
    assert [x["id"] for x in resp.json()["deleted_sentences"]] == [1]


def test_restore_one(env):
    client, _server, _cdir = env
    client.post(f"/api/courses/{CID}/sentences/1/delete")
    client.post(f"/api/courses/{CID}/sentences/2/delete")

    resp = client.post(f"/api/courses/{CID}/sentences/1/restore")

    assert resp.status_code == 200
    assert [x["id"] for x in resp.json()["deleted_sentences"]] == [2]


def test_restore_all_resets_to_default(env):
    client, _server, _cdir = env
    client.post(f"/api/courses/{CID}/sentences/0/delete")
    client.post(f"/api/courses/{CID}/sentences/1/delete")

    resp = client.post(f"/api/courses/{CID}/sentences/restore-all")

    assert resp.status_code == 200
    assert resp.json()["deleted_sentences"] == []
    course = client.get(f"/api/courses/{CID}").json()
    assert course["deleted_sentences"] == []


def test_delete_unknown_sentence_404(env):
    client, _server, _cdir = env

    resp = client.post(f"/api/courses/{CID}/sentences/99/delete")

    assert resp.status_code == 404


def test_viewer_can_delete_without_manage_permission(env):
    """Deletion is deliberately not owner/admin-gated: a shared (read-only)
    learner may delete too."""
    client, server, _cdir = env
    import db
    assert client.post("/api/admin/users", json={
        "username": "del_learner", "password": "pw-123456", "role": "user",
    }).status_code == 200
    learner = db.get_user_by_name("del_learner")
    db.grant_course(CID, learner["id"])
    assert client.post("/api/auth/login", json={
        "username": "del_learner", "password": "pw-123456",
    }).status_code == 200

    resp = client.post(f"/api/courses/{CID}/sentences/1/delete")

    assert resp.status_code == 200, resp.text
    assert [x["id"] for x in resp.json()["deleted_sentences"]] == [1]
