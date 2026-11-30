"""Per-user permissions: global defaults + overrides, enforced at the API.

The admin page writes a three-state override per user (follow default / allow
/ deny); these tests pin the resolution order (override > default, admin
always allowed) and one real endpoint gate.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from conftest import ADMIN_NAME


def _new_user(username: str = "bob", role: str = "user") -> dict:
    import auth
    import db
    return db.create_user(username, auth.hash_password("secret-pw"), role)


def _login(server, username: str, password: str = "secret-pw") -> TestClient:
    client = TestClient(server.app)
    resp = client.post("/api/auth/login",
                       json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def test_override_beats_the_global_default(app_api):
    _, server = app_api
    import auth
    import db

    user = _new_user()
    db.set_setting("allow_user_generate", "0")
    assert auth.has_permission(db.get_user(user["id"]), "generate") is False

    db.set_user_permissions(user["id"], {"generate": True})
    assert auth.has_permission(db.get_user(user["id"]), "generate") is True

    # an explicit deny survives a permissive global default
    db.set_setting("allow_user_generate", "1")
    db.set_user_permissions(user["id"], {"generate": False})
    assert auth.has_permission(db.get_user(user["id"]), "generate") is False


def test_admin_always_has_every_permission(app_api):
    _, server = app_api
    import auth
    import db

    admin = db.get_user_by_name(ADMIN_NAME)
    for perm in auth.PERMISSIONS:
        db.set_setting(auth.PERMISSIONS[perm], "0")
        assert auth.has_permission(admin, perm) is True


def test_permissions_endpoint_round_trip(app_api):
    client, server = app_api
    user = _new_user()

    resp = client.get("/api/admin/permissions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["defaults"]["generate"] is True
    assert any(u["id"] == user["id"] for u in body["users"])

    resp = client.put("/api/admin/permissions", json={
        "defaults": {"import": False, "delete": False},
        "users": {user["id"]: {"import": True, "delete": False}},
    })
    assert resp.status_code == 200, resp.text

    body = client.get("/api/admin/permissions").json()
    assert body["defaults"]["import"] is False
    row = next(u for u in body["users"] if u["id"] == user["id"])
    assert row["permissions"] == {"import": True, "delete": False}


def test_import_gate_returns_403_for_a_denied_user(app_api):
    _, server = app_api
    import db
    db.set_setting("allow_user_import", "0")
    _new_user()
    bob = _login(server, "bob")

    resp = bob.post("/api/materials/import",
                    json={"url": "https://example.com/video"})
    assert resp.status_code == 403
    assert "导入素材" in resp.json()["detail"]

    # an admin-only route stays admin-only for a normal user
    assert bob.get("/api/admin/permissions").status_code == 403
