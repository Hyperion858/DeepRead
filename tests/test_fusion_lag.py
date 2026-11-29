"""Matching captions to sentences when the caption track runs out of step.

Burned subtitles lead or trail the voice as a matter of course: the line
appears before it is spoken, or lingers a couple of seconds after. The old
matcher asked "is there a cue within ±1.5 s that looks like this sentence",
so a track running 2 s late lost every caption — the sentence kept the
recogniser's wording (with its homophone errors) even though a correct,
human-authored line was sitting right there.

The matcher is now a monotone global alignment: order decides, time only
breaks ties. These tests pin the three ways that can go wrong.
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


SPEECH = [
    (10.0, 12.0, "I work for the national union of students."),
    (12.5, 14.5, "And I have been doing this for twenty seven years."),
    (15.0, 17.0, "It is a job about helping young people."),
]


def _asr() -> list[dict]:
    return [_seg(a, b, t) for a, b, t in SPEECH]


def _shift(shift: float, texts: list[str] | None = None) -> list[dict]:
    """Same captions, moved bodily by ``shift`` seconds."""
    out = []
    for k, (a, b, t) in enumerate(SPEECH):
        text = (texts or [t for _a, _b, t in SPEECH])[k]
        out.append(_seg(a + shift, b + shift, text, source="OCR"))
    return out


# --------------------------------------------------------------- lag / lead

def test_lagged_captions_still_supply_the_wording():
    """A track 2 s late is just a track that is 2 s late."""
    out = al.fuse(_asr(), [], _shift(+2.0), cfg=None)
    assert len(out) == 3
    assert all(s["source"] == "OCR" for s in out), [s["source"] for s in out]
    # wording comes from the caption, timing from the audio
    assert [s["text"] for s in out] == [t for _a, _b, t in SPEECH]
    assert (out[0]["start"], out[0]["end"]) == (10.0, 12.0)


def test_leading_captions_still_supply_the_wording():
    """And so is a track that shows the line before it is spoken."""
    out = al.fuse(_asr(), [], _shift(-2.0), cfg=None)
    assert len(out) == 3
    assert all(s["source"] == "OCR" for s in out)
    assert (out[2]["start"], out[2]["end"]) == (15.0, 17.0)


def test_extreme_lead_does_not_cross_sentences():
    """A 6 s lead is inside the window, but each cue must stay with its own
    sentence — the alignment is monotone, so neighbours cannot swap."""
    asr = _asr()
    cues = _shift(-6.0)
    out = al.fuse(asr, [], cues, cfg=None)
    texts = [s["text"] for s in out]
    assert texts == [t for _a, _b, t in SPEECH]
    assert [s["start"] for s in out] == [10.0, 12.5, 15.0]


def test_drift_is_reported_for_the_log():
    cfg: dict = {}
    al._fuse_asr_anchored(_asr(), _shift(+1.5), cfg)
    stats = cfg["_fuse_stats"]
    assert stats["matched"] == 3
    assert abs(stats["drift"] - 1.5) < 0.01      # cue is 1.5 s behind the voice


# ------------------------------------------------------- order beats distance

def test_a_cue_is_not_robbed_by_the_sentence_it_happens_to_sit_near():
    """Two sentences, two captions, and the timestamps are worn.

    The cue whose *text* belongs to sentence 0 sits closer to sentence 1; a
    greedy nearest-first matcher hands it to 1 and leaves 0 with the
    recogniser's text. Order-aware alignment gives each cue to its sentence.
    """
    asr = [
        _seg(10.0, 12.0, "We should talk about the housing problem."),
        _seg(12.2, 14.0, "Because rent has doubled in five years."),
    ]
    cues = [
        _seg(11.9, 14.0, "We should talk about the housing problem.", source="OCR"),
        _seg(14.1, 16.0, "Because rent has doubled in five years.", source="OCR"),
    ]
    out = al.fuse(asr, [], cues, cfg=None)
    assert [s["text"] for s in out] == [s["text"] for s in cues]
    assert [s["start"] for s in out] == [10.0, 12.2]


def test_one_cue_cannot_be_claimed_twice():
    asr = [
        _seg(10.0, 12.0, "It is a job about helping young people."),
        _seg(12.1, 14.0, "It is a job about helping young people."),
    ]
    cues = [_seg(10.1, 14.0, "It is a job about helping young people.", source="OCR")]
    out = al.fuse(asr, [], cues, cfg=None)
    # the cue is worth one sentence, not two
    assert sum(1 for s in out if s["source"] == "OCR") == 1


def test_distant_unrelated_cue_is_not_matched():
    """Beyond the window, similarity alone must not create a pairing."""
    asr = [_seg(10.0, 12.0, "I work for the national union of students.")]
    cues = [_seg(30.0, 32.0, "I work for the national union of students.", source="OCR")]
    out = al.fuse(asr, [], cues, cfg=None)
    assert out[0]["source"] == "asr"
    assert out[0]["uncertain"] is True


def test_missing_caption_costs_only_that_sentence():
    """A caption track that skips one line must not shift the rest."""
    asr = _asr()
    cues = _shift(0.0)
    del cues[1]
    out = al.fuse(asr, [], cues, cfg=None)
    by_text = {s["text"]: s for s in out}
    assert by_text["I work for the national union of students."]["source"] == "OCR"
    assert by_text["It is a job about helping young people."]["source"] == "OCR"
    # the middle sentence keeps the recogniser's reading, flagged
    mid = [s for s in out if "twenty seven years" in s["text"]]
    assert mid and mid[0]["source"] == "asr" and mid[0]["uncertain"] is True


# ------------------------------------------------------------- the DP itself

def test_align_cues_is_monotone():
    asr = _asr()
    cues = _shift(+1.2)
    pairs, _drift = al._align_cues(asr, cues)
    assert len(pairs) == 3
    assert [pairs[i][0] for i in sorted(pairs)] == [0, 1, 2]


def test_align_cues_empty_inputs():
    assert al._align_cues([], []) == ({}, 0.0)
    assert al._align_cues(_asr(), []) == ({}, 0.0)
