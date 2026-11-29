"""`ordered_models` must not invent a model the user never selected.

The old code fell back to `{"chat_model": "gpt-4o-mini", "asr_model":
"whisper-1", "vision_model": "qwen3.5-ocr"}`. On a fresh install (or after the
user clears a role's list) that turned "nothing selected" into three real API
calls against models the provider may not even have, and the resulting 404
noise buried the actual cause.

These tests pin the new contract — raise a readable error instead — and pin the
one path that must NOT be affected: the model-free ASR kinds (tencent /
doubao), which never reach `ordered_models` at all.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from pipeline import lesson

OPENAI = {"id": "op1", "kind": "openai", "base_url": "https://x/v1", "api_key": "k"}
TENCENT = {"id": "tc1", "kind": "tencent", "base_url": "", "secret_id": "sid",
           "secret_key": "sk", "region": "ap-shanghai"}


def _cfg(**overrides) -> dict:
    cfg = {"providers": [dict(OPENAI)], "chat_provider": "op1", "asr_provider": "op1",
           "vision_provider": "op1"}
    cfg.update(overrides)
    return cfg


@pytest.mark.parametrize("model_key,role,list_key", [
    ("chat_model", "chat", "chat_models"),
    ("asr_model", "asr", "asr_models"),
    ("vision_model", "vision", "vision_models"),
])
def test_no_selection_raises_instead_of_using_a_default(model_key, role, list_key):
    with pytest.raises(RuntimeError) as exc:
        lesson.ordered_models(_cfg(), model_key, role, list_key)
    msg = str(exc.value)
    assert "还没有选择模型" in msg, msg
    assert "转写设置" in msg, msg


def test_selection_is_returned_in_order_with_the_primary_first():
    cfg = _cfg(chat_models=["b", "c", "b"], chat_model="a")
    assert lesson.ordered_models(cfg, "chat_model", "chat", "chat_models") == ["b", "c", "a"]
    # a primary already in the list is not duplicated
    cfg = _cfg(chat_models=["a", "b"], chat_model="a")
    assert lesson.ordered_models(cfg, "chat_model", "chat", "chat_models") == ["a", "b"]


def test_selection_is_capped_per_role():
    cfg = _cfg(chat_models=[f"m{i}" for i in range(20)], chat_model="m0")
    assert len(lesson.ordered_models(cfg, "chat_model", "chat", "chat_models")) == 8


def test_chat_with_failover_surfaces_the_readable_error():
    """The pipeline entry point must not swallow it into a network error."""
    with pytest.raises(RuntimeError, match="还没有选择模型"):
        lesson.chat_with_failover(_cfg(), [{"role": "user", "content": "hi"}])


def test_ocr_with_failover_surfaces_the_readable_error(tmp_path):
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"\xff\xd8x")
    with pytest.raises(RuntimeError, match="还没有选择模型"):
        lesson.ocr_with_failover(_cfg(), frame)


def test_model_free_asr_never_reaches_ordered_models():
    """tencent/doubao carry no model name at all.

    `transcribe.py` builds its candidate list as `[...] or [model]` (never
    through ordered_models), and the lesson-side segmented path bails out on the
    empty base_url first. Either way the new error must not surface here.
    """
    cfg = _cfg(providers=[dict(TENCENT)], asr_provider="tc1", asr_models=[], asr_model="")
    with pytest.raises(RuntimeError) as exc:
        lesson.audio_transcribe_with_failover(cfg, Path("unused.mp3"))
    assert "还没有选择模型" not in str(exc.value), str(exc.value)
    assert "转写 provider 未配置" in str(exc.value), str(exc.value)
