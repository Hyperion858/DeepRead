"""Shared pytest setup.

`tests/` is not a package, so each test module gets the repo root on sys.path
from here and imports `pipeline.*` / `server` normally.

The config-API isolation machinery lives here (rather than in one test module)
because several files drive `PUT /api/config` through the real FastAPI app:
importing `server` at all has side effects, and every one of those tests must
run against a throwaway `data/` directory.
"""
from __future__ import annotations

import contextlib
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ADMIN_NAME = "qa_admin"
ADMIN_PASS = "qa-pass-123"

OPENAI = {
    "id": "op1", "name": "DashScope", "kind": "openai",
    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "api_key": "sk-fake",
}
TENCENT = {
    "id": "tc1", "name": "腾讯云", "kind": "tencent",
    "secret_id": "AKIDfake", "secret_key": "fakesecret",
    "region": "ap-shanghai", "engine": "16k_zh",
}
DOUBAO = {
    "id": "db1", "name": "豆包", "kind": "doubao",
    "api_key": "fake-key", "app_id": "app1",
}
GROQ = {
    "id": "gq1", "name": "Groq", "kind": "groq",
    "base_url": "https://api.groq.com/openai/v1", "api_key": "gsk-fake",
}


@contextlib.contextmanager
def _import_server_isolated():
    """Import server.py without letting its import-time side effects escape."""
    real_exists = Path.exists

    def guarded_exists(self):
        # hide data/courses so the startup sweep cannot rewrite real course
        # status files; every other path keeps its real answer
        if self.name == "courses" and self.parent.name == "data":
            return False
        return real_exists(self)

    with mock.patch.object(Path, "exists", guarded_exists), \
            mock.patch.object(threading.Thread, "start", lambda self: None):
        import server  # noqa: PLC0415 — intentionally imported after patching
    yield server


@pytest.fixture()
def app_api(tmp_path, monkeypatch):
    """(TestClient logged in as admin, server module) against a throwaway config."""
    import auth
    import db

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deepread.db")
    monkeypatch.setattr(db, "_LOCAL", threading.local())   # drop cached connection

    with _import_server_isolated() as server:
        monkeypatch.setattr(server, "CONFIG_PATH", tmp_path / "config.json")
        monkeypatch.setattr(server, "DATA_DIR", tmp_path)
        server.logging_core.configure(tmp_path)
        server.health_mod.configure(tmp_path / "model_health.json")
        server.cookies_mod.configure(tmp_path)
        db.init_db()          # idempotent; covers a server already in sys.modules
        if db.get_user_by_name(ADMIN_NAME) is None:
            db.create_user(ADMIN_NAME, auth.hash_password(ADMIN_PASS), "admin")
        with TestClient(server.app) as client:
            resp = client.post("/api/auth/login",
                               json={"username": ADMIN_NAME, "password": ADMIN_PASS})
            assert resp.status_code == 200, resp.text
            yield client, server


def _frontend_body(asr_provider: str, **overrides) -> dict:
    """The exact shape `app.js::renderTranscribeSettings` PUTs on Save.

    Note there is no "providers" key: the settings page never re-sends the
    provider list, only the role picks.
    """
    body = {
        "chat_models": ["qwen-plus"], "asr_models": [], "vision_models": [],
        "chat_provider": "op1", "asr_provider": asr_provider,
        "vision_provider": "op1",
        "ocr_workers": 6, "asr_workers": 4,
        "translate_workers": 3, "asr_mode": "segmented", "public_base_url": "",
        "chat_model": "qwen-plus", "asr_model": "", "vision_model": "",
    }
    body.update(overrides)
    return body
