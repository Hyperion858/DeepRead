"""Word-level speech spans tighten fusion (方案A, 2026-11-29).

Real-world trigger (lawyer-interview course): Tencent merged 0-11.18 s of
street audio into ONE sentence whose FinalSentence covered only ~3 s of
speech ("Yeah yeahik yeah real quick yeah."). Hole-fill trimmed every
caption against that sentence span, so three legible captions inside it
were silently dropped — 9 s of dialogue lost from the transcript.

Fix under test:
  * tencent_asr._parse_result keeps the word-level ``Words`` array as
    per-sentence ``speech`` intervals (ResTextFormat=3 returns them);
  * shift_to_wall shifts those intervals with the sentence;
  * fusion trims hole-fill captions against the word spans instead of the
    sentence span, so unspoken interior becomes fillable holes;
  * a caption buried inside a sentence's spoken words (coverage >= 0.6) is
    that utterance's caption even below SIM_FLOOR — the arbiter judges it.

Run:  python -m pytest tests/test_word_span_fusion.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pipeline.align as al
import pipeline.tencent_asr as tc
import pipeline.transcribe as tr


# --------------------------------------------------------------------------
# tencent_asr: word timestamps survive parsing
# --------------------------------------------------------------------------

def test_parse_result_keeps_word_spans():
    data = {"Status": 2, "ResultDetail": [
        {"StartMs": 0, "EndMs": 11180, "FinalSentence": "Yeah yeahik yeah real quick yeah.",
         "Words": [
             {"Word": "Yeah", "OffsetStartMs": 8900, "OffsetEndMs": 9300},
             {"Word": "yeahik", "OffsetStartMs": 9500, "OffsetEndMs": 10100},
             {"Word": "yeah", "OffsetStartMs": 10400, "OffsetEndMs": 11100},
         ]},
        {"StartMs": 11560, "EndMs": 13640, "FinalSentence": "Uh what do you do for a living?",
         "Words": [{"Word": "Uh", "OffsetStartMs": 0, "OffsetEndMs": 400}]},
    ]}
    segs = tc._parse_result(data)
    assert len(segs) == 2
    # seg 0 starts at 0: sentence-relative == absolute
    assert segs[0]["speech"] == [[8.9, 9.3], [9.5, 10.1], [10.4, 11.1]]
    # seg 1 starts at 11.56 s: offsets are SENTENCE-RELATIVE (verified live:
    # the last word's OffsetEndMs equals EndMs-StartMs on all 233 sentences)
    # and must be rebased onto StartMs
    assert segs[1]["speech"] == [[11.56, 11.96]]
    # file-relative invariants untouched
    assert segs[0]["start"] == 0.0 and segs[0]["end"] == 11.18


def test_parse_result_skips_broken_words():
    data = {"Status": 2, "ResultDetail": [
        {"StartMs": 0, "EndMs": 2000, "FinalSentence": "hello world",
         "Words": [{"Word": "hello"},                     # no offsets -> skipped
                    {"Word": "world", "OffsetStartMs": "x", "OffsetEndMs": 900},
                    {"Word": "!", "OffsetStartMs": 1000, "OffsetEndMs": 1500},
                    {"Word": "inverted", "OffsetStartMs": 1800, "OffsetEndMs": 1700}]},
    ]}
    segs = tc._parse_result(data)
    assert segs[0]["speech"] == [[1.0, 1.5]]


def test_shift_to_wall_shifts_speech_spans():
    segs = [{"start": 0.0, "end": 2.0, "text": "x",
             "speech": [[0.2, 0.8], [1.0, 1.9]]}]
    tr.shift_to_wall(segs, 30.0)
    assert segs[0]["start"] == 30.0
    assert segs[0]["speech"] == [[30.2, 30.8], [31.0, 31.9]]


# --------------------------------------------------------------------------
# fusion: the lawyer-course scenario, end to end
# --------------------------------------------------------------------------

def _lawyer_asr():
    return [{
        "start": 0.0, "end": 11.18,
        "text": "Yeah yeahik yeah real quick yeah.",
        "lang": "en", "source": "asr",
        "speech": [[8.9, 9.3], [9.5, 10.1], [10.4, 11.0]],
    }, {
        "start": 11.56, "end": 13.64,
        "text": "Uh what do you do for a living?",
        "lang": "en", "source": "asr",
    }]


def _lawyer_cues():
    return [
        {"start": 0.1, "end": 1.97,
         "text": "哦，这是为了内容，对吧？ oh it is for content right", "source": "OCR"},
        {"start": 4.27, "end": 6.13,
         "text": "个人媒体 a personal media", "source": "OCR"},
        {"start": 8.8, "end": 10.93,
         "text": "我能很快采访您一分钟吗？ can i interview you one minute very quick", "source": "OCR"},
        {"start": 11.9, "end": 13.83,
         "text": "呃您是做什么工作的 uh what do you do for a living", "source": "OCR"},
    ]


def test_word_spans_free_the_unspoken_interior_for_holes():
    """The regression itself: captions inside the wide sentence span must
    survive hole-fill because the trim uses word spans, not the span."""
    out = al.fuse([dict(s) for s in _lawyer_asr()], [], _lawyer_cues(), cfg=None)
    texts = [s["text"] for s in out]
    assert any("for content right" in t for t in texts), texts
    assert any("a personal media" in t for t in texts), texts
    # the misheard sentence stays (no arbiter without cfg), flag uncertain,
    # and its slot was tightened to its word coverage — the unspoken
    # interior is no longer on the timeline
    first = next(s for s in out if "Yeah" in s["text"])
    assert first.get("uncertain") is True
    assert abs(first["start"] - 8.55) < 1e-6 and abs(first["end"] - 11.18) < 1e-6


def test_rescue_hands_buried_caption_to_the_arbiter():
    """ONE caption buried inside the sentence's spoken words (coverage >= 0.6)
    goes to the arbiter, which replaces the sentence text once, in place.
    (Two or more buried captions take the blob-rebuild path instead —
    see test_blob_rebuild_*.)"""
    import pipeline.lesson as lesson_mod

    reply = json.dumps([{"id": 0,
                         "text": "Can I interview you for one minute very quick?"}])

    class _Fake:
        def __call__(self, cfg, messages, **kw):
            assert '"captions"' not in messages[0]["content"]   # rescue path
            return reply, "stub"

    orig = lesson_mod.chat_with_failover
    lesson_mod.chat_with_failover = _Fake()
    try:
        cues = [_lawyer_cues()[2], _lawyer_cues()[3]]   # only cue 2 is buried
        out = al.fuse([dict(s) for s in _lawyer_asr()], [], cues,
                      cfg={"chat_model": "stub"})
    finally:
        lesson_mod.chat_with_failover = orig

    first = next(s for s in out if "interview" in s["text"].lower())
    assert first["source"] == "arbitrated" and first.get("uncertain") is False
    # the arbitrated slot keeps the tightened word span, not the wide one
    assert abs(first["start"] - 8.55) < 1e-6
    # still one sentence on the timeline, nothing duplicated
    assert sum("interview you" in s["text"].lower() for s in out) == 1
    # the rescued caption must NOT also appear as a hole-filled duplicate
    assert not any("采访您一分钟" in s["text"] for s in out)


def test_blob_rebuild_replaces_garbled_sentence_with_captions():
    """Three captions buried in one unpaired garbled sentence -> the blob
    path rebuilds one arbitrated line per caption, timed by the captions,
    and drops the garbled slot entirely."""
    import pipeline.lesson as lesson_mod

    blob_reply = json.dumps([{"id": 0, "texts": [
        "Oh it is for content, right?",
        "A personal media.",
        "Can I interview you one minute, very quick?",
    ]}])

    class _Fake:
        def __call__(self, cfg, messages, **kw):
            prompt = messages[0]["content"]
            if '"captions"' in prompt:
                return blob_reply, "stub"
            return json.dumps([{"id": 0, "text": "whatever"}]), "stub"

    orig = lesson_mod.chat_with_failover
    lesson_mod.chat_with_failover = _Fake()
    try:
        cfg = {"chat_model": "stub"}
        out = al.fuse([dict(s) for s in _lawyer_asr()], [], _lawyer_cues(), cfg=cfg)
    finally:
        lesson_mod.chat_with_failover = orig

    texts = [s["text"] for s in out]
    assert any("for content, right" in t for t in texts), texts
    assert any("personal media" in t for t in texts), texts
    assert any("interview you one minute" in t for t in texts), texts
    # the garbled sentence is gone entirely — no tightened remnant either
    assert not any("Yeah" in t for t in texts), texts
    rebuilt = [s for s in out if s["source"] == "arbitrated"]
    assert len(rebuilt) == 3
    assert all(s.get("uncertain") is False for s in rebuilt)
    assert abs(rebuilt[0]["start"] - 0.1) < 1e-6 and abs(rebuilt[0]["end"] - 1.97) < 1e-6
    # the healthy second sentence is untouched (paired with cue 3)
    assert any("what do you do for a living" in t.lower() for t in texts)
    assert cfg["_fuse_stats"]["blob"] == 1


def test_blob_rebuild_failure_falls_back_to_hole_fill():
    """If the arbiter fails or returns junk, the garbled slot stays (tightened
    to its words) and the buried captions fall back to hole-fill trim."""
    import pipeline.lesson as lesson_mod

    class _Fake:
        def __call__(self, cfg, messages, **kw):
            return "not json at all", "stub"

    orig = lesson_mod.chat_with_failover
    lesson_mod.chat_with_failover = _Fake()
    try:
        out = al.fuse([dict(s) for s in _lawyer_asr()], [], _lawyer_cues(),
                      cfg={"chat_model": "stub"})
    finally:
        lesson_mod.chat_with_failover = orig

    texts = [s["text"] for s in out]
    first = next(s for s in out if "Yeah" in s["text"])
    assert first.get("uncertain") is True
    assert abs(first["start"] - 8.55) < 1e-6 and abs(first["end"] - 11.18) < 1e-6
    # cue0/cue1 recovered via hole-fill; cue2 is fully swallowed by words
    assert any("for content right" in t for t in texts), texts
    assert any("a personal media" in t for t in texts), texts


def test_no_word_data_falls_back_to_sentence_span_trim():
    """Legacy path: without speech spans the old sentence-span behaviour is
    kept — a caption inside the span is trimmed away."""
    asr = _lawyer_asr()
    for s in asr:
        s.pop("speech", None)
    out = al.fuse(asr, [], _lawyer_cues(), cfg=None)
    texts = [s["text"] for s in out]
    assert not any("for content right" in t for t in texts), texts
    assert not any("a personal media" in t for t in texts), texts


def test_fuse_output_carries_no_speech_key():
    """Word spans are fusion-internal; the reader-facing lesson must not
    grow a 10x-bigger timeline blob."""
    out = al.fuse([dict(s) for s in _lawyer_asr()], [], _lawyer_cues(), cfg=None)
    assert all("speech" not in s for s in out)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
