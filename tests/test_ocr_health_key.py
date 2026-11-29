"""Guard the OCR health-mark key: it must be keyed by the provider id.

`pipeline.health._key` builds `f"{provider_id}||{model}"` and the settings page
queries it with exactly that shape (`healthFor(pid, model)` in app/app.js does
`${pid}||${model}`).  The OCR paths used to mark health with an empty provider
id, writing `"||m1"` — a key the settings page never asks for, so a dead vision
model was invisible there.

No test here may touch the repo's real `data/model_health.json`; every test that
writes marks first points `health.configure()` at a `tmp_path` file.
"""
from __future__ import annotations

from pipeline import health
from pipeline.ocr import _vision_provider


def _cfg(provider_id: str = "p1") -> dict:
    return {
        "providers": [{"id": "p1", "base_url": "https://x/v1", "api_key": "k"}],
        "vision_provider": provider_id,
        "vision_model": "m1",
    }


def test_vision_provider_returns_provider_id():
    """`_vision_provider` must carry the id through, not just base/key/model."""
    cfg = _cfg("p1")
    p = _vision_provider(cfg)
    assert p["id"] == "p1"
    # the legacy keys callers already read must survive
    assert p["base_url"] == "https://x/v1"
    assert p["api_key"] == "k"
    assert p["model"] == "m1"

    # a dangling vision_provider id falls back to providers[0] and must not
    # raise — the pid comes from the resolved entry, never from the raw cfg
    dangling = _cfg("does-not-exist")
    p2 = _vision_provider(dangling)
    assert p2["id"] == "p1"


def test_ocr_health_mark_uses_pid_key(tmp_path):
    """The mark lands on `"<pid>||<model>"`, the key the settings page reads."""
    health.configure(tmp_path / "model_health.json")

    cfg = _cfg("p1")
    p = _vision_provider(cfg)
    health.note(p.get("id", ""), p.get("model", ""), False, "boom")

    snap = health.snapshot()
    # health._key (pipeline/health.py:29) is f"{provider_id}||{model}"; the
    # frontend's healthFor(pid, model) queries `${pid}||${model}` — this is the
    # exact key, so the dead model shows up in 转写设置.
    assert list(snap) == ["p1||m1"]
    assert f"{p['id']}||{p['model']}" in snap
    # before the fix the id was dropped and the mark was stored under "||m1",
    # which nothing ever look up
    assert "||m1" not in snap
