"""Regression tests for POST /api/courses/{cid}/generate ("↻ 重新生成课程").

Bug: the endpoint read `channels` inside the `if "asr" in channels` guard
*before* the channel-resolution block had assigned it. Because the same
function assigns `channels` further down, Python treated it as a local and
raised

    UnboundLocalError: cannot access local variable 'channels'
    where it is not associated with a value

which FastAPI turned into HTTP 500 — so the button failed on every click,
regardless of provider configuration or course state.

The tests below drive the real FastAPI app through TestClient and assert the
endpoint answers 200 (never 500) while still resolving channels exactly like
before: request body > course meta.channels > material last_channels > all.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

CID = "c_regen01"

# A complete OpenAI-compatible provider, good enough for both the chat guard
# (needs base_url) and the ASR guard (kind != tencent/doubao -> needs base_url).
PROVIDER = {
    "id": "op1",
    "name": "DashScope",
    "kind": "openai",
    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "api_key": "sk-fake",
}


def _write_json(path: Path, payload: dict) -> None:
    """Write JSON the way server.write_json does (UTF-8, no ASCII escaping)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class _PipelineSpy:
    """Stand-in for `run_pipeline` that records the call instead of running it."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._done = threading.Event()

    def __call__(self, cid: str, **kwargs) -> None:
        self.calls.append({"cid": cid, **kwargs})
        self._done.set()

    def wait(self, timeout: float = 5.0) -> bool:
        """Block until the background thread has invoked the spy."""
        return self._done.wait(timeout)


@pytest.fixture()
def env(app_api, tmp_path, monkeypatch):
    """(client, server, course_dir, pipeline_spy) on a throwaway data/config dir."""
    client, server = app_api
    monkeypatch.setattr(server, "COURSES_DIR", tmp_path / "courses")
    cdir = tmp_path / "courses" / CID
    cdir.mkdir(parents=True)
    # "done" is not a working stage, so the 409 "课程正在生成中" guard stays open.
    _write_json(cdir / "status.json", {"stage": "done", "detail": "完成", "progress": 100})
    _write_json(cdir / "meta.json",
                {"id": CID, "material_id": "", "title": "回归用例", "channels": []})
    server.save_config({
        "providers": [PROVIDER],
        "chat_provider": "op1",
        "asr_provider": "op1",
        "vision_provider": "op1",
        "chat_model": "qwen-plus",
    })
    spy = _PipelineSpy()
    monkeypatch.setattr(server, "run_pipeline", spy)
    try:
        yield client, server, cdir, spy
    finally:
        # the spy never runs the real pipeline, so it never clears the job slot
        server.JOBS.pop(CID, None)


def test_regenerate_with_frontend_body_returns_200(env):
    """The exact request app/app.js sends for「↻ 重新生成课程」."""
    client, _server, _cdir, _spy = env

    resp = client.post(f"/api/courses/{CID}/generate",
                       json={"channels": ["embedded", "ocr", "asr"]})

    assert resp.status_code != 500, resp.text
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True}


def test_regenerate_forwards_all_channels_and_starts_pipeline(env):
    """After the fix the resolved channel set still reaches run_pipeline."""
    client, server, _cdir, spy = env

    resp = client.post(f"/api/courses/{CID}/generate",
                       json={"channels": ["embedded", "ocr", "asr"]})

    assert resp.status_code == 200, resp.text
    assert spy.wait(), "run_pipeline was never started"
    assert spy.calls[0]["cid"] == CID
    assert set(spy.calls[0]["channels"]) == {"embedded", "ocr", "asr"}
    assert CID in server.JOBS


def test_regenerate_uses_meta_channels_when_body_has_none(env):
    """No body at all -> fall back to the channel choice stored on the course."""
    client, _server, cdir, spy = env
    _write_json(cdir / "meta.json",
                {"id": CID, "material_id": "", "title": "回归用例", "channels": ["asr"]})

    resp = client.post(f"/api/courses/{CID}/generate")

    assert resp.status_code == 200, resp.text
    assert spy.wait(), "run_pipeline was never started"
    assert set(spy.calls[0]["channels"]) == {"asr"}


def test_regenerate_falls_back_to_material_last_channels(env, monkeypatch):
    """No body, no meta.channels -> reuse material.last_channels."""
    client, server, cdir, spy = env
    # `material_dir()` reads the module global at call time, so patching it
    # keeps the material fixture inside tmp_path.
    monkeypatch.setattr(server, "MATERIALS_DIR", cdir.parent.parent / "materials")
    mid = "m_regen01"
    _write_json(cdir / "meta.json",
                {"id": CID, "material_id": mid, "title": "回归用例", "channels": []})
    _write_json(server.material_dir(mid) / "material.json",
                {"id": mid, "title": "素材", "kind": "video",
                 "last_channels": ["ocr", "asr"]})

    resp = client.post(f"/api/courses/{CID}/generate")

    assert resp.status_code == 200, resp.text
    assert spy.wait(), "run_pipeline was never started"
    assert set(spy.calls[0]["channels"]) == {"ocr", "asr"}


def test_regenerate_rejects_invalid_channels_with_400(env):
    """Validation message/status must stay exactly as before the fix."""
    client, server, _cdir, spy = env

    resp = client.post(f"/api/courses/{CID}/generate", json={"channels": ["bogus"]})

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "channels 无效，至少选择一个：embedded / ocr / asr"
    assert not spy.wait(timeout=0.3), "pipeline must not start on invalid channels"
    assert CID not in server.JOBS
