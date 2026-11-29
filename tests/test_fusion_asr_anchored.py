"""Fusion invariants: the audio owns the timeline, the captions own the words.

Every case here is a live failure from course 20261128164307-84c9c7 (a 12:40
interview with burned-in bilingual captions):

* a 15.27 s caption blob overwrote a 1.23 s ASR sentence's span, and the four
  ASR sentences inside that span — including "I worked for the national union
  of students", which the recogniser had transcribed perfectly — were then
  dropped as "fully contained";
* a caption no ASR sentence claimed was deleted outright (41 cues in, 7 out);
* an unrelated caption replaced a correct ASR reading.

The old L1/L2/L3 dispatch is gone, so these tests replace the old level tests.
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


# ------------------------------------------------------- timeline ownership

def test_caption_never_stretches_the_audio_timeline():
    """The 15-second block from the screenshot: ASR spoke for 1.2 s."""
    asr = [_seg(73.69, 74.92, "How long have you been doing?")]
    cue = [_seg(73.63, 88.90, "How long have you been doing?", source="OCR")]
    out = al.fuse(asr, [], cue, cfg=None)
    assert len(out) == 1
    assert (out[0]["start"], out[0]["end"]) == (73.69, 74.92)


def test_caption_blob_cannot_swallow_the_sentences_inside_it():
    """The real loss: a 15.27 s OCR cue sat on top of six good ASR sentences."""
    asr = [
        _seg(73.69, 76.58, "I'm an employee or employee."),
        _seg(76.58, 77.69, "Yeah okay."),
        _seg(77.69, 78.92, "How long have you been doing?"),
        _seg(79.38, 82.88, "I've been doing it for 27 years."),
        _seg(82.88, 88.45,
             "It's 27 years and before that I worked for the national union of students."),
    ]
    blob = [_seg(73.63, 88.90,
                 "OKhow long have you been doing thisseven yearsand before that",
                 source="OCR")]
    out = al.fuse(asr, [], blob, cfg=None)
    joined = " ".join(s["text"] for s in out)
    assert "national union of students" in joined
    assert len(out) == 5, [s["text"] for s in out]
    # every sentence kept the span the recogniser gave it
    assert [(s["start"], s["end"]) for s in out] == [(s["start"], s["end"]) for s in asr]


def test_caption_that_no_sentence_claims_is_not_deleted():
    """A cue covering audio the ASR never segmented must still reach the output."""
    asr = [_seg(0.0, 2.0, "first spoken line here"),
           _seg(8.0, 10.0, "last spoken line here")]
    cues = [_seg(2.4, 7.6, "a line the recogniser never segmented", source="OCR")]
    out = al.fuse(asr, [], cues, cfg=None)
    texts = [s["text"] for s in out]
    assert "a line the recogniser never segmented" in texts
    filled = next(s for s in out if s["text"] == "a line the recogniser never segmented")
    assert filled["uncertain"] is True          # auxiliary, not confirmed speech


# --------------------------------------------------------------- wording

def test_agreeing_caption_supplies_the_wording():
    asr = [_seg(9.2, 11.2, "i worked for the national union of students")]
    cue = [_seg(9.0, 11.4, "I worked for the National Union of Students.", source="OCR")]
    out = al.fuse(asr, [], cue, cfg=None)
    assert out[0]["text"] == "I worked for the National Union of Students."
    assert out[0]["source"] == "OCR"
    assert out[0]["uncertain"] is False
    assert (out[0]["start"], out[0]["end"]) == (9.2, 11.2)   # audio timing


def test_caption_completes_a_truncated_asr_line():
    asr = [_seg(9.5, 11.5, "hello world")]
    cue = [_seg(9.6, 11.4, "hello world how are you", source="OCR")]
    out = al.fuse(asr, [], cue, cfg=None)
    assert out[0]["text"] == "hello world how are you"
    assert out[0]["source"] == "OCR"
    assert (out[0]["start"], out[0]["end"]) == (9.5, 11.5)


def test_truncated_caption_does_not_shorten_the_asr_text():
    asr = [_seg(9.5, 11.5, "hello world how are you today")]
    cue = [_seg(9.6, 11.4, "hello world", source="OCR")]
    out = al.fuse(asr, [], cue, cfg=None)
    assert out[0]["text"] == "hello world how are you today"
    assert out[0]["source"] == "asr"


def test_unrelated_caption_never_replaces_the_audio_text():
    """OCR read the wrong thing (or a logo); the audio reading stands."""
    asr = [_seg(10.0, 14.0, "help Chinese clients make money")]
    cue = [_seg(10.2, 13.8, "sponsor card subscribe now", source="OCR")]
    out = al.fuse(asr, [], cue, cfg=None)
    assert out[0]["text"] == "help Chinese clients make money"
    assert out[0]["uncertain"] is True


# ----------------------------------------------------------- hole hygiene

def test_cards_outside_the_speech_region_stay_out():
    asr = [_seg(50.0, 54.0, "one spoken sentence about nothing")]
    cues = [
        _seg(0.0, 3.0, "opening logo card", source="OCR"),
        _seg(50.2, 53.8, "one spoken sentence about nothing", source="OCR"),
        _seg(90.0, 93.0, "outro sponsor card", source="OCR"),
    ]
    out = al.fuse(asr, [], cues, cfg=None)
    assert len(out) == 1
    assert out[0]["text"] == "one spoken sentence about nothing"
    assert (out[0]["start"], out[0]["end"]) == (50.0, 54.0)


def test_decorative_overlay_inside_speech_is_not_a_sentence():
    asr = [_seg(10.0, 14.0, "a real spoken sentence here")]
    cue = [_seg(11.0, 11.6, "LOGO", source="OCR")]
    out = al.fuse(asr, [], cue, cfg=None)
    assert [s["text"] for s in out] == ["a real spoken sentence here"]


# ------------------------------------------------------------- no captions

def test_no_cues_is_pure_asr():
    asr = [_seg(0.0, 4.0, "first spoken sentence"),
           _seg(5.0, 9.0, "second spoken sentence")]
    out = al.fuse(asr, [], [], cfg=None)
    assert [s["text"] for s in out] == ["first spoken sentence", "second spoken sentence"]
    assert all(s["source"] == "asr" and s["uncertain"] is False for s in out)


def test_caption_only_cues_are_the_timeline():
    out = al.fuse([], [
        _seg(0, 4, "opening line of text", "embedded"),
        _seg(5, 9, "closing line of text", "embedded"),
    ], [], cfg=None)
    assert [s["text"] for s in out] == ["opening line of text", "closing line of text"]
    assert all(s["source"] == "embedded" and s["uncertain"] is False for s in out)


def test_embedded_track_outranks_ocr_when_both_exist():
    asr = [_seg(1.0, 3.0, "hello everyone welcome back")]
    emb = [_seg(0.9, 3.1, "hello everyone, welcome back!", "embedded")]
    ocr = [_seg(0.8, 3.2, "hello every one welcome back", "OCR")]
    out = al.fuse(asr, emb, ocr, cfg=None)
    assert out[0]["source"] == "embedded"
