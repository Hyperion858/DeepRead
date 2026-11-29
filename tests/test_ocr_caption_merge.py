"""Burned-caption merge guards (pipeline/ocr.py).

Live scars this locks down, from course 20261128164307-84c9c7:

* "It's about mindsetthat won't cost me much" — two captions glued without a
  space ("mindset"+"that");
* 13 of 41 cues longer than 6 s and 5 longer than 10 s, one spanning 15.27 s
  that then swallowed four ASR sentences in fusion;
* every neighbouring pair overlapping by ~0.5 s, which the timeline validator
  "resolved" by trimming real lines;
* a frame budget of 80 on a 12:40 video (one frame per 9.5 s), and a cap that
  thinned the sample list by cutting its tail — OCR coverage died at 3:44.
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pipeline.ocr as ocr


def _frames(lines: list[str], interval: float = 1.0, hold: float = 2.5):
    """Sample every ``interval`` seconds while each caption holds ``hold`` s."""
    out = []
    t = 0.0
    while t < interval * len(lines) * int(hold / interval):
        idx = min(len(lines) - 1, int(t // hold))
        out.append((round(t, 2), lines[idx]))
        t += interval
    return out


def test_english_fragments_join_with_a_space():
    frames = [(29.7, "It's about mindset"), (30.7, "that won't cost me much")]
    cues = ocr.merge_cues(frames, 1.0)
    assert cues[0]["text"] == "It's about mindset that won't cost me much"
    assert "mindsetthat" not in cues[0]["text"]


def test_cjk_fragments_join_without_a_space():
    # a comma at the seam is what marks a mid-sentence break in Chinese
    frames = [(10.0, "我真的很喜欢，"), (11.0, "我做的事")]
    cues = ocr.merge_cues(frames, 1.0)
    assert cues[0]["text"] == "我真的很喜欢我做的事"


def test_cue_never_overlaps_the_previous_cue():
    lines = ["I work for the national union", "of students in this country",
             "and I have done so for years"]
    cues = ocr.merge_cues(_frames(lines), 1.0)
    for prev, cur in zip(cues, cues[1:]):
        assert cur["start"] >= prev["end"] - 1e-9, (prev, cur)


def test_span_cap_breaks_a_run_of_captions():
    lines = [f"line {i} keeps going without punctuation" for i in range(24)]
    cues = ocr.merge_cues(_frames(lines, hold=1.0), 1.0)
    assert cues, "expected cues"
    for cue in cues:
        assert cue["end"] - cue["start"] <= ocr.MAX_CUE_SPAN + 1e-6, cue


def test_frame_budget_scales_with_the_media_length():
    # 12:40 at one frame per 3 s — the shipped default of 80 is far too sparse
    assert ocr.effective_frame_budget(760.0, 80) == 254
    # a short clip keeps the configured value
    assert ocr.effective_frame_budget(20.0, 80) == 80


def test_frame_budget_keeps_a_generous_configured_value():
    assert ocr.effective_frame_budget(300.0, 900) == 900


def test_over_budget_sampling_reaches_the_end_of_the_media():
    spans = [{"start": i * 3.7, "end": i * 3.7 + 3.0} for i in range(203)]
    changes = [float(i) for i in range(2, 760, 2)]
    out = ocr.plan_sample_times_v2(760.0, 1.0, spans, changes, max_frames=80)
    assert len(out) <= 80
    assert out[-1] > 700, "the old cap sliced the tail off — coverage must reach 12:40"
    assert out[0] < 60
