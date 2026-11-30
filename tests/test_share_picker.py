"""New share-picker + user-list surface.

* GET /api/users exposes id/username/disabled to any logged-in user so the
  course share dialog can tick users instead of typing a username blind.
  It must not leak roles/hashes/settings.
* POST /api/courses/{cid}/shares accepts either {"username": ...} (legacy
  input dialog) or {"user_id": ...} (the new picker).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

CID = "c_share_new"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def env(app_api, tmp_path, monkeypatch):
    client, server = app_api
    monkeypatch.setattr(server, "COURSES_DIR", tmp_path / "courses")
    cdir = tmp_path / "courses" / CID
    _write_json(cdir / "meta.json", {"id": CID, "material_id": "", "title": "共享测试"})
    _write_json(cdir / "status.json", {"stage": "ready", "detail": "", "progress": 1})
    return client, server, cdir


def _mk_user(client, name):
    r = client.post("/api/admin/users", json={
        "username": name, "password": "pw-123456", "role": "user",
    })
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_users_endpoint_lists_accounts_without_sensitive_fields(env):
    client, _server, _cdir = env
    _mk_user(client, "picker_alice")

    resp = client.get("/api/users")

    assert resp.status_code == 200
    users = resp.json()["users"]
    assert any(u["username"] == "picker_alice" for u in users)
    for u in users:
        assert set(u) == {"id", "username", "disabled"}


def test_share_by_user_id(env):
    client, _server, _cdir = env
    uid = _mk_user(client, "picker_bob")

    resp = client.post(f"/api/courses/{CID}/shares", json={"user_id": uid})

    assert resp.status_code == 200, resp.text
    assert any(g["user_id"] == uid for g in resp.json()["grantees"])


def test_share_by_username_still_works(env):
    client, _server, _cdir = env
    _mk_user(client, "picker_carol")

    resp = client.post(f"/api/courses/{CID}/shares", json={"username": "picker_carol"})

    assert resp.status_code == 200, resp.text
    assert any(g["username"] == "picker_carol" for g in resp.json()["grantees"])


def test_share_unknown_user_id_404(env):
    client, _server, _cdir = env

    resp = client.post(f"/api/courses/{CID}/shares", json={"user_id": "nope"})

    assert resp.status_code == 404
