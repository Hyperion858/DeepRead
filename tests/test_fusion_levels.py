"""T32/T33 — fusion level dispatch tests (fuse / embedded_trust / L1 / L2 / L3).

L0/L1: a trusted embedded track IS the sentence timeline, ASR only fills
holes (> 50% holes → fall through). L2: cue sequence is the slot timeline,
ASR snaps onto slots (center within 1.5 s or overlap > 0.2 s), cheap prefix
rules, arbiter for the ambiguous band, weak matches never swallow a slot.
L3: no usable cues → pure ASR. No ffmpeg / no network needed.
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pipeline.align as al
import pipeline.transcribe as tr


def _seg(start: float, end: float, text: str, source: str = "asr") -> dict:
    return {"start": start, "end": end, "text": text,
            "lang": tr.detect_lang(text), "source": source}


# ----------------------------------------------------------- embedded_trust

def test_trust_empty_or_too_few_cues():
    assert al.embedded_trust([], asr_count=0, media_dur=30.0) is False
    # count floor: max(3, 0.15 * asr_count)
    two = [_seg(0, 5, "ok fine text", "embedded"), _seg(6, 11, "another good line", "embedded")]
    assert al.embedded_trust(two, asr_count=0, media_dur=15.0) is False
    three = two + [_seg(12, 15, "third line ok", "embedded")]
    assert al.embedded_trust(three, asr_count=0, media_dur=16.0) is True


def test_trust_rejects_implausible_sentence_lengths():
    cues = [
        _seg(0, 5, "hi", "embedded"),                      # < 4 chars
        _seg(6, 11, "a normal line here", "embedded"),
        _seg(12, 15, "one more good line", "embedded"),
    ]
    assert al.embedded_trust(cues, asr_count=0, media_dur=16.0) is False
    long_text = "x" * 201
    cues2 = [
        _seg(0, 5, long_text, "embedded"),                 # > 200 chars
        _seg(6, 11, "a normal line here", "embedded"),
        _seg(12, 15, "one more good line", "embedded"),
    ]
    assert al.embedded_trust(cues2, asr_count=0, media_dur=16.0) is False


def test_trust_rejects_low_coverage():
    cues = [
        _seg(0, 4, "first line text", "embedded"),
        _seg(5, 9, "second line text", "embedded"),
        _seg(10, 13, "third line text", "embedded"),
    ]
    # union 11 s of a 100 s video → 11% < 50%
    assert al.embedded_trust(cues, asr_count=0, media_dur=100.0) is False
    # the same cues over a 15 s video → 73% ✓
    assert al.embedded_trust(cues, asr_count=0, media_dur=15.0) is True


def test_trust_rejects_illegal_timestamps():
    base = [_seg(0, 4, "first line text", "embedded"),
            _seg(5, 9, "second line text", "embedded"),
            _seg(10, 13, "third line text", "embedded")]
    assert al.embedded_trust(base, asr_count=0, media_dur=15.0) is True
    inverted = [dict(base[0], start=6.0, end=2.0)] + base[1:]      # end <= start
    assert al.embedded_trust(inverted, asr_count=0, media_dur=15.0) is False
    unordered = [base[0], base[2], base[1]]                        # starts descend
    assert al.embedded_trust(unordered, asr_count=0, media_dur=15.0) is False
    negative = [dict(base[0], start=-1.0, end=4.0)] + base[1:]
    assert al.embedded_trust(negative, asr_count=0, media_dur=15.0) is False


def test_trust_rejects_mixed_language_track():
    zh = [_seg(i * 6, i * 6 + 5, f"中文字幕第{i}句", "embedded") for i in range(4)]
    assert al.embedded_trust(zh, asr_count=0, media_dur=30.0) is True
    mixed = zh[:1] + [_seg(i * 6, i * 6 + 5, f"english caption {i}", "embedded")
                      for i in range(4)]
    # 1 zh + 4 en → dominant 80% < 90% → veto
    assert al.embedded_trust(mixed, asr_count=0, media_dur=30.0) is False


# ------------------------------------------------------------------- L1

def _good_track(media_dur: float = 30.0) -> list[dict]:
    """Three well-formed cues covering > 50% of the media."""
    return [
        _seg(0, 5, "hello everyone welcome back", "embedded"),
        _seg(6, 11, "today we talk about contract law", "embedded"),
        _seg(12, 17, "the third line of dialogue", "embedded"),
    ]


def test_l1_trusted_cues_are_sentences_asr_fills_holes():
    # one sentence overlaps the track (covered, ignored by L1) and one sits
    # in a hole (filled) — 1 hole out of 2 is within the 50% budget
    asr = [
        _seg(2.0, 4.0, "hello everyone welcome back"),
        _seg(20.0, 24.0, "a spoken sentence in the hole"),
    ]
    out = al.fuse(asr, _good_track(), [], media_dur=30.0)
    # 3 cue sentences + 1 ASR hole-fill, nothing else
    assert len(out) == 4
    assert [s["text"] for s in out] == [
        "hello everyone welcome back",
        "today we talk about contract law",
        "the third line of dialogue",
        "a spoken sentence in the hole",
    ]
    assert all(s["uncertain"] is False for s in out)
    assert [s["source"] for s in out] == ["embedded", "embedded", "embedded", "asr"]
    # the fill keeps the ASR timing, cues keep theirs
    assert out[-1]["start"] == 20.0
    assert out[0]["end"] == 5.0


def test_l1_falls_back_when_holes_exceed_half():
    # 3 ASR sentences, none overlapping any cue (cues cover the gaps only);
    # spaced > 8 s apart so merge_asr_fragments can't join them
    asr = [
        _seg(4.5, 5.5, "sentence sitting in gap one"),
        _seg(13.0, 14.0, "sentence sitting in gap two"),
        _seg(22.0, 23.0, "sentence sitting in gap three"),
    ]
    cues = [
        _seg(0, 4, "hello everyone welcome back", "embedded"),
        _seg(7, 11, "today we talk about contract law", "embedded"),
        _seg(16, 20, "the third line of dialogue", "embedded"),
    ]
    # force trust so we exercise the L1-internal hole check (fill 3/3 > 50%)
    out = al.fuse(asr, cues, [], cfg=None, media_dur=20.0, embedded_trusted=True)
    # fell through to L2 (trunk = the embedded cues): weak matches keep the
    # ASR text + timing and flag uncertain — L1 would have emitted them plain
    assert len(out) == 3
    assert [s["text"] for s in out] == [a["text"] for a in asr]
    assert [s["start"] for s in out] == [4.5, 13.0, 22.0]
    assert all(s["uncertain"] is True for s in out)


# ------------------------------------------------------------------- L2

def test_l2_snaps_asr_to_trunk_timing():
    asr = [_seg(9.2, 11.2, "alpha beta gamma delta epsilon")]
    cue = [_seg(9.8, 13.0, "alpha beta gamma delta epsilon", source="OCR")]
    # centers 10.2 vs 11.4 → within 1.5 s; sim 1.0 → strong → trunk timing
    out = al.fuse(asr, [], cue, cfg=None)
    assert len(out) == 1
    assert out[0]["start"] == 9.8 and out[0]["end"] == 13.0
    assert out[0]["text"] == "alpha beta gamma delta epsilon"
    assert out[0]["source"] == "OCR"
    assert out[0]["uncertain"] is False


def test_l2_prefix_rules_keep_the_fuller_text():
    # ASR is the prefix of the caption → caption text wins
    asr1 = [_seg(9.5, 11.5, "hello world")]
    cue1 = [_seg(9.6, 11.4, "hello world how are you", source="OCR")]
    out1 = al.fuse(asr1, [], cue1, cfg=None)
    assert out1[0]["text"] == "hello world how are you"
    assert out1[0]["source"] == "OCR"
    # caption is the prefix of the ASR → ASR text wins (caption caught mid-fade)
    asr2 = [_seg(9.5, 11.5, "hello world how are you today")]
    cue2 = [_seg(9.6, 11.4, "hello world", source="OCR")]
    out2 = al.fuse(asr2, [], cue2, cfg=None)
    assert out2[0]["text"] == "hello world how are you today"
    assert out2[0]["source"] == "asr"
    # both rule hits use trunk timing and consume the slot
    for out in (out1, out2):
        assert out[0]["start"] == 9.6 and out[0]["end"] == 11.4
        assert out[0]["uncertain"] is False


def test_l2_weak_match_keeps_asr_and_spares_slot():
    # a decorative caption ("sponsor card") sits under a real spoken sentence;
    # the dissimilar sentence must keep its own text + timing (uncertain) and
    # NOT consume the slot, so the true matching sentence still snaps onto it.
    # (ASR order matters: the terminal period blocks fragment-merge; the weak
    # sentence only PARTIALLY overlaps the trunk window so canonicalize trims
    # the boundary instead of dropping either side.)
    cue = [_seg(0.0, 3.0, "sponsor card", source="OCR")]
    asr = [
        _seg(2.5, 4.5, "totally unrelated spoken words."),
        _seg(0.2, 2.4, "sponsor card"),
    ]
    out = al.fuse(asr, [], cue, cfg=None)
    texts = {s["text"] for s in out}
    assert "totally unrelated spoken words." in texts       # weak: kept
    assert "sponsor card" in texts                          # strong: trunk text
    weak = next(s for s in out if s["text"] == "totally unrelated spoken words.")
    assert weak["start"] == 2.5 and weak["end"] == 4.5      # own timing
    assert weak["uncertain"] is True
    strong = next(s for s in out if s["text"] == "sponsor card")
    assert strong["start"] == 0.0 and strong["end"] <= 3.0  # trunk timing


def test_l2_unmatched_cues_do_not_pollute_the_timeline():
    # decorative cues nothing speaks near stay OUT of the fused timeline
    asr = [_seg(50.0, 54.0, "one spoken sentence about nothing")]
    cues = [
        _seg(0.0, 3.0, "opening logo card", source="OCR"),
        _seg(50.2, 53.8, "one spoken sentence about nothing", source="OCR"),
        _seg(90.0, 93.0, "outro sponsor card", source="OCR"),
    ]
    out = al.fuse(asr, [], cues, cfg=None)
    assert len(out) == 1
    assert out[0]["text"] == "one spoken sentence about nothing"
    assert out[0]["start"] == 50.2 and out[0]["end"] == 53.8


# ------------------------------------------------------------------- L3

def test_l3_no_usable_cues_is_pure_asr():
    asr = [
        _seg(0.0, 4.0, "first spoken sentence"),
        _seg(5.0, 9.0, "second spoken sentence"),
    ]
    out = al.fuse(asr, [], [], cfg=None)
    assert len(out) == 2
    assert [s["text"] for s in out] == ["first spoken sentence", "second spoken sentence"]
    assert all(s["source"] == "asr" and s["uncertain"] is False for s in out)


# ------------------------------------------------------- caption-only path

def test_caption_only_cues_are_the_timeline():
    out = al.fuse([], [
        _seg(0, 4, "opening line of text", "embedded"),
        _seg(5, 9, "closing line of text", "embedded"),
    ], [], cfg=None)
    assert [s["text"] for s in out] == ["opening line of text", "closing line of text"]
    assert all(s["source"] == "embedded" and s["uncertain"] is False for s in out)
