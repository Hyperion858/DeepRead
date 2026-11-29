"""End-to-end config contract for model-free ASR providers (tencent / doubao).

Why this file exists
--------------------
The transcribe-settings page used to refuse to save a Tencent Cloud provider:
Save demanded "at least one ASR model" while a tencent/doubao provider has no
model to pick at all.  `pipeline/transcribe.py::_provider` routes those kinds
by `kind` alone (mode "tencent" / "doubao") and only reads credentials, so the
frontend now persists `asr_models: []` + `asr_model: ""` for them.

This test proves the *server side* of that contract with the real FastAPI app:

  1. `PUT /api/config` with the body app.js actually sends is accepted (200);
  2. the stored `asr_provider` stays on the tencent provider — i.e. the
     `if cfg.get("asr_provider") not in live_ids` reset in `put_config` does
     not swallow it (that reset would silently point ASR at providers[0]);
  3. `asr_models == []` / `asr_model == ""` survive the round-trip (no
     `asr_models[0]` back-fill resurrecting a model);
  4. `pipeline.transcribe._provider(stored_cfg)` still resolves mode
     "tencent" / "doubao" with an empty model list and does not raise;
  5. the dead-provider reset guard itself is NOT broken by the fix.

Isolation
---------
`server.py` resolves DATA_DIR / CONFIG_PATH at import time *and* runs two
import-time side effects (`_mark_interrupted_courses()` sweeps real
`data/courses/*/status.json`, and a daemon backup thread is started).  Both are
neutralised for the duration of the import only: the sweep is short-circuited
by hiding `data/courses`, the scheduler thread is never started.  Runtime paths
(CONFIG_PATH / DATA_DIR / db.DB_PATH) are redirected to `tmp_path`, so the real
`data/` directory is never written.
"""
from __future__ import annotations

import contextlib
import threading
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

import pipeline.transcribe as tr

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
        server.health_mod.configure(tmp_path / "model_health.json")
        db.init_db()          # idempotent; covers a server already in sys.modules
        if db.get_user_by_name(ADMIN_NAME) is None:
            db.create_user(ADMIN_NAME, auth.hash_password(ADMIN_PASS), "admin", "QA")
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
        "ocr_workers": 6, "ocr_bottom_crop": 0.22, "asr_workers": 4,
        "translate_workers": 3, "asr_mode": "segmented", "public_base_url": "",
        "chat_model": "qwen-plus", "asr_model": "", "vision_model": "",
    }
    body.update(overrides)
    return body


# --------------------------------------------------------------------------
# 1. Saving a tencent ASR provider together with the provider list
# --------------------------------------------------------------------------

def test_saving_tencent_asr_keeps_provider_and_drops_models(app_api):
    client, _ = app_api
    body = _frontend_body("tc1")
    body["providers"] = [OPENAI, TENCENT]      # openai FIRST: a reset bug picks it

    resp = client.put("/api/config", json=body)
    assert resp.status_code == 200, resp.text

    cfg = client.get("/api/config").json()
    assert cfg["asr_provider"] == "tc1", (
        "server reset asr_provider away from the tencent provider "
        f"(got {cfg['asr_provider']!r})"
    )
    assert cfg["asr_models"] == []
    assert cfg["asr_model"] == ""
    # the fix must not blank the other roles
    assert cfg["chat_models"] == ["qwen-plus"]
    assert cfg["chat_model"] == "qwen-plus"
    assert cfg["vision_models"] == []


# --------------------------------------------------------------------------
# 2. The body the transcribe-settings page really sends (no providers key)
# --------------------------------------------------------------------------

def test_frontend_save_body_without_providers_keeps_tencent(app_api):
    client, _ = app_api
    client.put("/api/config", json={"providers": [OPENAI, TENCENT]})

    resp = client.put("/api/config", json=_frontend_body("tc1"))
    assert resp.status_code == 200, resp.text

    cfg = client.get("/api/config").json()
    assert cfg["asr_provider"] == "tc1"
    assert cfg["asr_models"] == []
    assert cfg["asr_model"] == ""


# --------------------------------------------------------------------------
# 3. The stored config still resolves the tencent / doubao pipeline path
# --------------------------------------------------------------------------

def test_stored_config_resolves_tencent_mode_without_models(app_api):
    client, server = app_api
    client.put("/api/config", json={"providers": [OPENAI, TENCENT]})
    assert client.put("/api/config", json=_frontend_body("tc1")).status_code == 200

    cfg = server.load_config()          # on-disk config, secrets unmasked
    prov = tr._provider(cfg)            # must not raise on an empty model list
    assert prov["mode"] == "tencent"
    assert prov["provider_id"] == "tc1"
    assert prov["secret_id"] == "AKIDfake"
    assert prov["secret_key"] == "fakesecret"
    assert prov["region"] == "ap-shanghai"
    assert prov["engine"] == "16k_zh"
    # only a placeholder is filled in; the tencent path never sends it
    assert prov["model"] in ("", "whisper-1")


def test_stored_config_resolves_doubao_mode_without_models(app_api):
    client, server = app_api
    body = _frontend_body("db1", chat_provider="op1")
    body["providers"] = [OPENAI, DOUBAO]
    assert client.put("/api/config", json=body).status_code == 200

    cfg = server.load_config()
    prov = tr._provider(cfg)            # must not raise
    assert prov["mode"] == "doubao"
    assert prov["provider_id"] == "db1"
    assert prov["api_key"] == "fake-key"
    assert prov["app_id"] == "app1"


# --------------------------------------------------------------------------
# 4. The dead-provider reset guard in put_config is still alive
# --------------------------------------------------------------------------

def test_dead_asr_provider_reset_guard_still_works(app_api):
    client, _ = app_api
    seed = _frontend_body("tc1")
    seed["providers"] = [OPENAI, TENCENT]
    assert client.put("/api/config", json=seed).status_code == 200

    # model page removes the tencent provider and does not mention asr_provider
    assert client.put("/api/config", json={"providers": [OPENAI]}).status_code == 200

    cfg = client.get("/api/config").json()
    # A dangling asr_provider must never point at a provider that no longer
    # exists. HOW it gets repaired is still open (P1-2: reset to "" so the
    # generate guard errors out, or pick the first ASR-capable provider) — so
    # assert the invariant, not the policy.
    # TODO(P1-2): tighten once the remap policy is decided.
    live_ids = {"op1"}
    assert cfg["asr_provider"] in live_ids, (
        f"dangling asr_provider left pointing at a dead provider: {cfg['asr_provider']!r}"
    )
    assert cfg["asr_provider"] != "tc1"
