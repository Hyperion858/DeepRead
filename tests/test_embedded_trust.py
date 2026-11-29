"""``embedded_trust`` — may an embedded subtitle track replace OCR entirely?

Kept separate from the fusion tests: trust no longer selects a fusion level
(there is only one path now), it only decides whether the OCR channel can be
skipped because a track already carries the captions.
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pipeline.align as al
import pipeline.transcribe as tr


def _seg(start: float, end: float, text: str, source: str = "embedded") -> dict:
    return {"start": start, "end": end, "text": text,
            "lang": tr.detect_lang(text), "source": source}


def test_trust_empty_or_too_few_cues():
    assert al.embedded_trust([], asr_count=0, media_dur=30.0) is False
    # count floor: max(3, 0.15 * asr_count)
    two = [_seg(0, 5, "ok fine text"), _seg(6, 11, "another good line")]
    assert al.embedded_trust(two, asr_count=0, media_dur=15.0) is False
    three = two + [_seg(12, 15, "third line ok")]
    assert al.embedded_trust(three, asr_count=0, media_dur=16.0) is True


def test_trust_rejects_implausible_sentence_lengths():
    cues = [
        _seg(0, 5, "hi"),                                  # < 4 chars
        _seg(6, 11, "a normal line here"),
        _seg(12, 15, "one more good line"),
    ]
    assert al.embedded_trust(cues, asr_count=0, media_dur=16.0) is False
    cues2 = [
        _seg(0, 5, "x" * 201),                             # > 200 chars
        _seg(6, 11, "a normal line here"),
        _seg(12, 15, "one more good line"),
    ]
    assert al.embedded_trust(cues2, asr_count=0, media_dur=16.0) is False


def test_trust_rejects_low_coverage():
    cues = [
        _seg(0, 4, "first line text"),
        _seg(5, 9, "second line text"),
        _seg(10, 13, "third line text"),
    ]
    # union 11 s of a 100 s video → 11% < 50%
    assert al.embedded_trust(cues, asr_count=0, media_dur=100.0) is False
    # the same cues over a 15 s video → 73% ✓
    assert al.embedded_trust(cues, asr_count=0, media_dur=15.0) is True


def test_trust_rejects_illegal_timestamps():
    base = [_seg(0, 4, "first line text"),
            _seg(5, 9, "second line text"),
            _seg(10, 13, "third line text")]
    assert al.embedded_trust(base, asr_count=0, media_dur=15.0) is True
    inverted = [dict(base[0], start=6.0, end=2.0)] + base[1:]      # end <= start
    assert al.embedded_trust(inverted, asr_count=0, media_dur=15.0) is False
    unordered = [base[0], base[2], base[1]]                        # starts descend
    assert al.embedded_trust(unordered, asr_count=0, media_dur=15.0) is False
    negative = [dict(base[0], start=-1.0, end=4.0)] + base[1:]
    assert al.embedded_trust(negative, asr_count=0, media_dur=15.0) is False


def test_trust_rejects_mixed_language_track():
    zh = [_seg(i * 6, i * 6 + 5, f"中文字幕第{i}句") for i in range(4)]
    assert al.embedded_trust(zh, asr_count=0, media_dur=30.0) is True
    mixed = zh[:1] + [_seg(i * 6, i * 6 + 5, f"english caption {i}")
                      for i in range(4)]
    # 1 zh + 4 en → dominant 80% < 90% → veto
    assert al.embedded_trust(mixed, asr_count=0, media_dur=30.0) is False
