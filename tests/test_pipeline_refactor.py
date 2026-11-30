"""Regression tests for the 2026-12 transcription/lesson refactor.

Covers the five quality complaints:
  1. opening speech lost when the arbiter silently returns nothing;
  2. tail words lost when arbitration falls back to ASR;
  3. one sentence split into several rows at commas / subtitle budgets;
  4. translation built without context and with unvalidated captions;
  5. shadowing covering only a few minutes of a long video.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pipeline.align as al
import pipeline.lesson as lesson
import pipeline.ocr as ocr
import pipeline.subtitles as subs
import pipeline.transcribe as tr


# --------------------------------------------------------------------------
# chat reply validation / failover
# --------------------------------------------------------------------------

def test_empty_reasoning_reply_is_rejected():
    data = {
        "choices": [{
            "message": {"content": "", "reasoning_content": "x" * 500},
            "finish_reason": "length",
        }],
        "usage": {"completion_tokens": 8192},
    }
    content, problem = lesson._inspect_chat_reply(data)
    assert content == ""
    assert "空内容" in problem
    assert "finish_reason=length" in problem
    assert "8192" in problem


def test_truncated_reply_is_rejected_even_with_text():
    content, problem = lesson._inspect_chat_reply({
        "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}],
    })
    assert content == ""
    assert "截断" in problem


def test_normal_reply_is_accepted():
    content, problem = lesson._inspect_chat_reply({
        "choices": [{"message": {"content": "  hello  "}, "finish_reason": "stop"}],
    })
    assert content == "hello"
    assert problem == ""


def test_failover_retries_empty_reply_with_bigger_budget(monkeypatch):
    class _Resp:
        status_code = 200

        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

    budgets: list[int] = []

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **kw):
            budgets.append(kw["json"]["max_tokens"])
            if len(budgets) == 1:
                return _Resp({"choices": [{
                    "message": {"content": "", "reasoning_content": "x" * 50},
                    "finish_reason": "length",
                }]})
            return _Resp({"choices": [{
                "message": {"content": "fixed"}, "finish_reason": "stop",
            }]})

    monkeypatch.setattr(lesson.httpx, "Client", _Client)
    cfg = {
        "providers": [{"id": "p", "base_url": "http://stub", "api_key": "k"}],
        "chat_provider": "p",
        "chat_model": "m",
    }
    content, model = lesson.chat_with_failover(
        cfg, [{"role": "user", "content": "hi"}], max_tokens=4000)
    assert (content, model) == ("fixed", "m")
    assert budgets == [4000, 8000]


# --------------------------------------------------------------------------
# arbitration: chunking + deterministic fallback (tail words must survive)
# --------------------------------------------------------------------------

def _amb(asr_text: str, caption: str) -> dict:
    slot = {"start": 0.0, "end": 2.0, "text": asr_text, "lang": "en",
            "source": "asr", "speech": [[0.0, 1.8]]}
    return {
        "asr": asr_text,
        "caption": caption,
        "slot": slot,
        "seg": {"start": 0.0, "end": 2.0, "text": asr_text, "lang": "en",
                "source": "asr"},
        "sub_text": caption,
    }


def test_arbiter_chunks_large_ambiguous_sets(monkeypatch):
    calls: list[int] = []
    ambiguous = [_amb(f"sentence number {i} ok", f"sentence number {i} ok")
                 for i in range(45)]

    def fake_chat(cfg, messages, **kw):
        n = messages[0]["content"].count('"asr": ')
        calls.append(n)
        # echo the ASR text so every verdict passes the similarity gate
        return json.dumps([{"id": k, "text": f"sentence number {k} ok"}
                           for k in range(n)]), "stub"

    monkeypatch.setattr(lesson, "chat_with_failover", fake_chat)
    results = [a["slot"] for a in ambiguous]
    al._arbiter_resolve(ambiguous, results, cfg={"chat_model": "stub"})
    assert calls == [20, 20, 5]
    assert all(s["uncertain"] is False for s in results)
    assert all(s["source"] == "arbitrated" for s in results)


def test_arbiter_fallback_completes_short_asr_tail(monkeypatch):
    def fake_chat(cfg, messages, **kw):
        raise RuntimeError("reasoning model returned empty content")

    monkeypatch.setattr(lesson, "chat_with_failover", fake_chat)
    a = _amb("and then you can sit down and eat.",
             "and then you can sit down and eat healthily.")
    results = [a["slot"]]
    al._arbiter_resolve([a], results, cfg={"chat_model": "stub"})
    assert results[0]["text"].endswith("eat healthily.")


def test_arbiter_fallback_prefers_rescued_caption(monkeypatch):
    def fake_chat(cfg, messages, **kw):
        raise RuntimeError("empty content")

    monkeypatch.setattr(lesson, "chat_with_failover", fake_chat)
    a = _amb("garbled unrecognisable words", "Can I interview you one minute?")
    a["rescue"] = True
    results = [a["slot"]]
    al._arbiter_resolve([a], results, cfg={"chat_model": "stub"})
    assert results[0]["text"] == "Can I interview you one minute?"


def test_merge_keeps_comma_fragments_in_one_sentence():
    segs = [
        {"start": 0.0, "end": 2.0, "text": "Don in your opinion,",
         "lang": "en", "source": "asr", "speech": [[0.1, 1.8]]},
        {"start": 2.0, "end": 5.0, "text": "how much money do you make?",
         "lang": "en", "source": "asr", "speech": [[2.2, 4.8]]},
    ]
    out = al.merge_asr_fragments(segs)
    assert len(out) == 1
    assert out[0]["text"] == "Don in your opinion, how much money do you make?"


def test_merge_does_not_cross_terminal_punctuation_or_long_pause():
    segs = [
        {"start": 0.0, "end": 2.0, "text": "First sentence.",
         "lang": "en", "source": "asr", "speech": [[0.1, 1.8]]},
        {"start": 2.0, "end": 4.0, "text": "Second sentence.",
         "lang": "en", "source": "asr", "speech": [[2.1, 3.8]]},
        # a comma-ended fragment separated by a >0.9 s pause from the next
        {"start": 4.0, "end": 5.0, "text": "a clause,",
         "lang": "en", "source": "asr", "speech": [[4.0, 5.0]]},
        {"start": 6.0, "end": 8.0, "text": "after a pause",
         "lang": "en", "source": "asr", "speech": [[6.7, 7.8]]},
    ]
    out = al.merge_asr_fragments(segs)
    assert [s["text"] for s in out] == [
        "First sentence.", "Second sentence.", "a clause,",
        "after a pause",
    ]


# --------------------------------------------------------------------------
# reading-unit budget instead of subtitle-line budget
# --------------------------------------------------------------------------

def test_reading_resplit_keeps_a_150_char_sentence_together():
    sentence = "word " * 30
    assert len(sentence) == 150
    old = tr.resplit_for_subtitles([sentence], part_dur=30.0)
    new = tr.resplit_for_reading([sentence], part_dur=30.0)
    assert len(old) > 1, "the old subtitle budget is what split one sentence"
    assert new == [sentence]


# --------------------------------------------------------------------------
# translation: context, proper nouns, caption validation
# --------------------------------------------------------------------------

def test_translation_prompt_carries_context_and_proper_noun_rule():
    prompts: list[str] = []

    def fake_chat(client, cfg, messages, max_tokens=8000, temperature=0.3):
        prompts.append(messages[0]["content"])
        return json.dumps(["我在中国工作。"])

    orig = lesson._chat
    lesson._chat = fake_chat
    try:
        result = lesson._translate_batch(
            [(0, {"text": "I work in China.", "lang": "en"})], {},
            object(), context="- 上一句：I live in England.",
        )
    finally:
        lesson._chat = orig
    assert result[0] == "我在中国工作。"
    assert "I live in England." in prompts[0]
    assert "通行中文译名" in prompts[0]


def test_untranslated_caption_translation_is_retranslated():
    segments = [{"start": 0, "end": 1, "text": "Hello.", "lang": "en",
                 "translation": "Hello."}]
    calls: list[str] = []

    def fake_chat(client, cfg, messages, max_tokens=8000, temperature=0.3):
        calls.append(messages[0]["content"])
        return json.dumps(["你好。"])

    orig = lesson._chat
    lesson._chat = fake_chat
    try:
        out = lesson.translate_segments(segments, {}, workers=1)
    finally:
        lesson._chat = orig
    assert out == ["你好。"]
    assert calls, "an English 'translation' must not be trusted"


# --------------------------------------------------------------------------
# shadowing covers the whole timeline
# --------------------------------------------------------------------------

def test_shadowing_fills_gaps_across_the_whole_video():
    segments = [
        {"start": float(i * 10), "end": float(i * 10 + 8),
         "text": f"this is a complete sentence number {i} for practice",
         "lang": "en"}
        for i in range(60)
    ]
    entries = [{"sentenceId": 0, "tip": "原提示"},
               {"sentenceId": 50, "tip": "后段提示"}]
    out = lesson._ensure_shadowing_coverage(segments, entries, target_gap=120.0)
    starts = sorted(float(segments[e["sentenceId"]]["start"]) for e in out)
    total = float(segments[-1]["end"])
    # explicit picks survive
    assert any(e["tip"] == "原提示" for e in out)
    assert any(e["tip"] == "后段提示" for e in out)
    # no uncovered window longer than the target
    assert starts[0] <= 120.0
    assert all(b - a <= 120.0 + 1e-6 for a, b in zip(starts, starts[1:]))
    assert total - starts[-1] <= 120.0 + 1e-6
    # no duplicate sentence picked twice
    ids = [e["sentenceId"] for e in out]
    assert len(ids) == len(set(ids))


# --------------------------------------------------------------------------
# OCR junk
# --------------------------------------------------------------------------

def test_ocr_meta_lines_are_dropped():
    assert ocr.clean_ocr_text("plaintext") == ""
    assert ocr.clean_ocr_text("-empty-") == ""
    assert ocr.clean_ocr_text("</think:6124c78e>-empty-") == ""
    assert ocr.clean_ocr_text("图中没有字幕") == ""
    assert ocr.clean_ocr_text("TEDx Northwestern") == ""
    assert ocr.clean_ocr_text("TEDxNorthwesternU") == ""
    assert ocr.clean_ocr_text("空字符串") == ""
    assert ocr.clean_ocr_text("图中的字幕文字为空字符串。") == ""
    assert ocr.clean_ocr_text("plaintext\nHello there.") == "Hello there."


def test_ocr_meta_answers_are_refusals_but_real_captions_survive():
    assert ocr.is_model_refusal("图中没有字幕")
    assert ocr.is_model_refusal("TEDx Northwestern")
    assert ocr.is_model_refusal("TEDxNorthwesternU")
    assert ocr.is_model_refusal("空字符串")
    assert ocr.is_model_refusal(
        "抱歉，我还没有学会回答这个问题。如果你有其他问题，我非常乐意为你提供帮助。")
    assert not ocr.is_model_refusal(
        "I work for the national union of students.")


def test_probe_sample_times_are_spread_across_the_video():
    spans = [{"start": float(i * 10), "end": float(i * 10 + 6)} for i in range(40)]
    times = ocr._probe_sample_times(400.0, spans, samples=6)
    assert len(times) == 6
    assert times == sorted(times)
    assert 0 < times[0] < times[-1] < 400
    fallback = ocr._probe_sample_times(60.0, [], samples=4)
    assert len(fallback) == 4
    assert 0 < fallback[0] < fallback[-1] < 60


def test_probe_caption_heuristic_rejects_meta_and_accepts_dialogue():
    assert ocr._looks_like_caption("Tell me about yourself.")
    assert ocr._looks_like_caption("我在全国学生联合会工作")
    assert not ocr._looks_like_caption("plaintext")
    assert not ocr._looks_like_caption("TEDx Northwestern")
    assert not ocr._looks_like_caption("图中没有字幕")


# --------------------------------------------------------------------------
# downloaded CC tracks shown in the player
# --------------------------------------------------------------------------

def test_display_cues_follow_english_timing_with_chinese_translation(tmp_path):
    (tmp_path / "media.mp4").write_bytes(b"")
    (tmp_path / "media.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello there.\n\n"
        "2\n00:00:02,100 --> 00:00:03,400\nHow are you today?\n\n"
        "3\n00:00:04,000 --> 00:00:05,000\nGood to see you.\n\n",
        encoding="utf-8")
    (tmp_path / "media.zh.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,400\n你好，你今天怎么样？\n\n"
        "2\n00:00:04,000 --> 00:00:05,000\n很高兴见到你。\n\n",
        encoding="utf-8")
    cues = subs.display_cues(tmp_path / "media.mp4")
    # one cue per English line, in English timing order
    assert [c["text"] for c in cues] == [
        "Hello there.", "How are you today?", "Good to see you."]
    assert (cues[0]["start"], cues[0]["end"]) == (1.0, 2.0)
    # a Chinese block covering two English cues is reused on both
    assert cues[0]["translation"] == "你好，你今天怎么样？"
    assert cues[1]["translation"] == "你好，你今天怎么样？"
    assert cues[2]["translation"] == "很高兴见到你。"


# --------------------------------------------------------------------------
# standalone runner (works without pytest)
# --------------------------------------------------------------------------

def _main() -> int:
    failed = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        if fn.__code__.co_argcount:      # pytest fixture (monkeypatch)
            continue
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc}")
    print(f"{len([n for n in globals() if n.startswith('test_')]) - failed} passed, "
          f"{failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
