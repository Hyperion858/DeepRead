"""PR-A: one fallback chain for the OCR provider.

`ocr_with_failover` used to read

    _resolve_provider(cfg, "vision_provider") or _resolve_provider(cfg, "chat_provider")

but `_resolve_provider` already falls through to `providers[0]` whenever the id
is missing, so it always returns a truthy dict and the right-hand side was dead
code.  With `vision_provider` unset, the single-model path
(`ocr._vision_provider`, chain dedicated -> chat -> providers[0]) used
`chat_provider` while the multi-model path used `providers[0]`; whenever
`providers[0]` was a Tencent Cloud entry (`base_url == ""`) every frame raised
"OCR provider 未配置", the retry loop gave up and OCR silently produced zero
subtitles.

The fix gives `_resolve_provider` an optional `fallback_key`; the default ""
keeps every existing caller (chat / asr) byte-for-byte identical.
"""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from pipeline import health, lesson

# providers[0] is a tencent entry: no base_url at all. This is the shape that
# made the old code raise on every frame.
TENCENT = {"id": "t1", "kind": "tencent", "base_url": "", "api_key": "tk"}
CHAT = {"id": "c1", "base_url": "https://chat/v1", "api_key": "ck"}
VISION = {"id": "v1", "base_url": "https://vision/v1", "api_key": "vk"}


def _cfg(**overrides) -> dict:
    cfg = {
        "providers": [dict(TENCENT), dict(CHAT)],
        "chat_provider": "c1",
        "chat_model": "chat-model",
        "vision_provider": "",
        "vision_model": "vmodel",
    }
    cfg.update(overrides)
    return cfg


@pytest.fixture(autouse=True)
def _isolate_health(tmp_path):
    """Point health marks at a throwaway file and drop them afterwards.

    Nothing here may touch the repo's real `data/model_health.json`, and marks
    leaking into other tests' snapshots would make this file order-dependent.
    """
    health.configure(tmp_path / "model_health.json")
    try:
        yield
    finally:
        health.clear()


def test_empty_vision_provider_falls_back_to_chat_provider():
    """Unset vision_provider must resolve to chat_provider, not providers[0].

    This is the pre-fix failure point: the old expression returned providers[0]
    (the tencent entry) because `_resolve_provider("vision_provider")` never
    returned a falsy value, so the `or` branch was unreachable.
    """
    cfg = _cfg()
    prov = lesson._resolve_provider(cfg, "vision_provider",
                                    fallback_key="chat_provider")
    assert prov["id"] == "c1"


def test_dedicated_vision_provider_wins_over_fallback():
    """A configured vision_provider is not overridden by the fallback."""
    cfg = _cfg(providers=[dict(TENCENT), dict(CHAT), dict(VISION)],
               vision_provider="v1")
    prov = lesson._resolve_provider(cfg, "vision_provider",
                                    fallback_key="chat_provider")
    assert prov["id"] == "v1"


def test_default_fallback_key_keeps_existing_callers_unchanged():
    """chat / asr call `_resolve_provider(cfg, key)` with no fallback at all.

    With the default `fallback_key=""` the semantics are the old ones: a set id
    wins, an unknown/empty id yields providers[0].
    """
    cfg = _cfg(chat_provider="c1", asr_provider="")
    assert lesson._resolve_provider(cfg, "chat_provider")["id"] == "c1"
    assert lesson._resolve_provider(cfg, "asr_provider")["id"] == "t1"
    # no providers at all still yields {} (callers check `if not prov`)
    assert lesson._resolve_provider({"providers": []}, "asr_provider") == {}


def test_ocr_with_failover_uses_chat_provider_when_vision_unset(tmp_path, monkeypatch):
    """End-to-end on the multi-model path: no "OCR provider 未配置" raise.

    Approach chosen: monkeypatch `httpx.post` (ocr_with_failover calls the module
    attribute at request time) to answer 200 with a valid chat-completions
    payload. That is more useful than asserting on an exception message — it
    proves the request reached the *chat* provider's base_url and that the
    recognised text comes back out.
    """
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"\xff\xd8fake-jpeg")
    cfg = _cfg(vision_models=["vmodel", "vmodel2"])  # >1 model => failover path

    seen: list[str] = []

    class _Resp:
        status_code = 200
        text = '{"choices": [{"message": {"content": "\u8fd9\u662f\u5b57\u5e55"}}]}'

        def json(self):
            return {"choices": [{"message": {"content": "这是字幕"}}]}

    def _fake_post(url, headers=None, json=None, timeout=None):  # noqa: A002
        seen.append(url)
        return _Resp()

    monkeypatch.setattr(httpx, "post", _fake_post)

    text = lesson.ocr_with_failover(cfg, frame)

    assert text == "这是字幕"
    assert seen and seen[0] == "https://chat/v1/chat/completions"


def test_ocr_with_failover_still_reports_a_provider_less_config():
    """Sanity: with no providers at all the config error is still raised."""
    with pytest.raises(RuntimeError, match="OCR provider 未配置"):
        lesson.ocr_with_failover({"providers": [], "vision_model": "m"},
                                 Path("unused.jpg"))
