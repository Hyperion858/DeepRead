"""Course/material rename must keep every list on the same name.

The material library, course cards and the admin course-assignment table all
read their titles from course ``meta.json`` (materials additionally keep their
own ``material.json`` title). Renaming in either place therefore has to write
both files, and a legacy material whose ``course_id`` was never written back
still has to find its course through ``meta.material_id``.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

CID = "c_rename01"
MID = "m_rename01"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def env(app_api, tmp_path, monkeypatch):
    """(client, server, course_dir, material_dir) on a throwaway data dir."""
    client, server = app_api
    monkeypatch.setattr(server, "COURSES_DIR", tmp_path / "courses")
    monkeypatch.setattr(server, "MATERIALS_DIR", tmp_path / "materials")
    cdir = tmp_path / "courses" / CID
    mdir = tmp_path / "materials" / MID
    _write_json(cdir / "meta.json", {
        "id": CID, "material_id": MID, "title": "旧名字", "channels": [],
    })
    _write_json(cdir / "status.json", {"stage": "ready", "detail": "", "progress": 1})
    # legacy shape: material -> course back-link is missing on purpose
    _write_json(mdir / "material.json", {
        "id": MID, "title": "旧名字", "kind": "video", "status": "ready",
    })
    return client, server, cdir, mdir


def test_material_rename_syncs_course_and_admin_list(env):
    client, _server, cdir, mdir = env

    resp = client.post(f"/api/materials/{MID}/rename", json={"title": "新名字"})

    assert resp.status_code == 200, resp.text
    assert json.loads((mdir / "material.json").read_text(encoding="utf-8"))["title"] == "新名字"
    meta = json.loads((cdir / "meta.json").read_text(encoding="utf-8"))
    assert meta["title"] == "新名字"
    # the scan-repaired back-link makes later renames O(1)
    assert json.loads((mdir / "material.json").read_text(encoding="utf-8"))["course_id"] == CID
    # course library (and the admin grant table, which reads the same feed)
    courses = client.get("/api/courses").json()
    assert [c["title"] for c in courses if c["id"] == CID] == ["新名字"]


def test_course_rename_syncs_material(env):
    client, _server, cdir, mdir = env

    resp = client.post(f"/api/courses/{CID}/rename", json={"title": "课程新名"})

    assert resp.status_code == 200, resp.text
    assert json.loads((cdir / "meta.json").read_text(encoding="utf-8"))["title"] == "课程新名"
    mat = json.loads((mdir / "material.json").read_text(encoding="utf-8"))
    assert mat["title"] == "课程新名"
    assert mat["course_id"] == CID
    courses = client.get("/api/courses").json()
    assert [c["title"] for c in courses if c["id"] == CID] == ["课程新名"]


@pytest.mark.parametrize("path", [
    f"/api/materials/{MID}/rename",
    f"/api/courses/{CID}/rename",
])
def test_rename_rejects_empty_title(env, path):
    client, _server, _cdir, _mdir = env

    resp = client.post(path, json={"title": "   "})

    assert resp.status_code == 400, resp.text


def test_grantee_cannot_rename_course(env):
    client, server, _cdir, _mdir = env
    assert client.post("/api/admin/users", json={
        "username": "rename_learner", "password": "pw-123456", "role": "user",
    }).status_code == 200
    import db
    learner = db.get_user_by_name("rename_learner")
    db.grant_course(CID, learner["id"])
    assert client.post("/api/auth/login", json={
        "username": "rename_learner", "password": "pw-123456",
    }).status_code == 200

    resp = client.post(f"/api/courses/{CID}/rename", json={"title": "越权改名"})

    assert resp.status_code == 403, resp.text
