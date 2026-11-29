"""T31 (B3) OCR scene-aware sampling — unit tests with stubbed ffmpeg.

No ffmpeg on this machine: detect_caption_changes is tested by stubbing
subprocess.run with a pre-recorded showinfo stderr, everything else runs on
pure synthetic data.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from pipeline import ocr


# ------------------------------------------------------- detect_caption_changes

SHOWINFO_STDERR = (
    b"ffmpeg version 6.0\n"
    b"[Parsed_showinfo_3 @ 0x0] n:   0 pts:  10240 pts_time:1.024\n"
    b"[Parsed_showinfo_3 @ 0x0] n:   1 pts:  46080 pts_time:4.608\n"
    b"[Parsed_showinfo_3 @ 0x0] n:   2 pts:  99999 pts_time:12\n"
    b"[Parsed_showinfo_3 @ 0x0] n:   3 pts: 104960 pts_time:10.496\n"  # out of order
)


def _fake_run(returncode=0, stderr=SHOWINFO_STDERR):
    def run(*args, **kwargs):
        r = subprocess.CompletedProcess(args[0] if args else [], returncode)
        r.stdout = b""
        r.stderr = stderr
        return r
    return run


class TestDetectCaptionChanges:
    def test_parses_pts_time_sorted_deduped(self, tmp_path: Path):
        with patch.object(subprocess, "run", _fake_run()):
            times = ocr.detect_caption_changes(tmp_path / "v.mp4", tmp_path)
        # 12 appears twice? no — dedupe only; input 1.024, 4.608, 12, 10.496
        assert times == [1.024, 4.608, 10.496, 12.0]

    def test_nonzero_returncode_returns_empty(self, tmp_path: Path):
        with patch.object(subprocess, "run", _fake_run(returncode=1)):
            assert ocr.detect_caption_changes(tmp_path / "v.mp4", tmp_path) == []

    def test_ffmpeg_missing_returns_empty(self, tmp_path: Path):
        def run(*args, **kwargs):
            raise FileNotFoundError("ffmpeg not found")
        with patch.object(subprocess, "run", run):
            assert ocr.detect_caption_changes(tmp_path / "v.mp4", tmp_path) == []

    def test_timeout_returns_empty(self, tmp_path: Path):
        def run(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=1800)
        with patch.object(subprocess, "run", run):
            assert ocr.detect_caption_changes(tmp_path / "v.mp4", tmp_path) == []

    def test_vf_uses_detected_band(self, tmp_path: Path):
        captured: dict = {}

        def run(cmd, *a, **kw):
            captured["cmd"] = cmd
            r = subprocess.CompletedProcess(cmd, 0)
            r.stdout = b""
            r.stderr = b""
            return r

        with patch.object(subprocess, "run", run):
            ocr.detect_caption_changes(tmp_path / "v.mp4", tmp_path,
                                       threshold=0.3, band=(0.70, 0.14))
        vf = captured["cmd"][captured["cmd"].index("-vf") + 1]
        assert "gt(scene,0.30)" in vf
        # scene detection uses the TIGHT box: it only asks "did the strip
        # change", and a frame-tall crop would fire on a person moving
        assert "crop=iw:ih*0.1400:0:ih*0.7000" in vf

    def test_vf_falls_back_to_bottom_strip(self, tmp_path: Path):
        captured: dict = {}

        def run(cmd, *a, **kw):
            captured["cmd"] = cmd
            r = subprocess.CompletedProcess(cmd, 0)
            r.stdout = b""
            r.stderr = b""
            return r

        with patch.object(subprocess, "run", run):
            ocr.detect_caption_changes(tmp_path / "v.mp4", tmp_path)
        vf = captured["cmd"][captured["cmd"].index("-vf") + 1]
        fallback = ocr.FALLBACK_CROP
        assert f"crop=iw:ih*{fallback:.4f}:0:ih*{1 - fallback:.4f}" in vf

    def test_cancel_raises(self, tmp_path: Path):
        from pipeline.transcribe import PipelineCancelled
        with patch.object(subprocess, "run", _fake_run()):
            with pytest.raises(PipelineCancelled):
                ocr.detect_caption_changes(tmp_path / "v.mp4", tmp_path,
                                           should_cancel=lambda: True)


# ------------------------------------------------------- plan_sample_times_v2

SPANS = [{"start": 2.0, "end": 4.0}, {"start": 20.0, "end": 22.0}]


class TestPlanSampleTimesV2:
    def test_no_changes_falls_back(self):
        # no scene info at all → legacy grid / ASR-guided sampler
        out = ocr.plan_sample_times_v2(30.0, 2.0, SPANS, None)
        assert out == ocr._fallback_sample_times(30.0, 2.0, SPANS)

    def test_stable_midpoints_and_asr_probes(self):
        changes = [0.0, 6.0, 10.0]
        out = ocr.plan_sample_times_v2(14.0, 2.0, SPANS, changes)
        # stable stretches: (0,6) mid 3.0, (6,10) mid 8.0, (10,14) mid 12.0
        # ASR mids: 3.0, 21.0(>duration 14 → dropped)
        assert out == [3.0, 8.0, 12.0]

    def test_close_changes_merged(self):
        # 5.0/5.3/5.5 are one caption event (fade flapping, gaps < 0.8)
        out = ocr.plan_sample_times_v2(14.0, 2.0, [], [5.0, 5.3, 5.5, 10.0])
        # merged → [5.0, 10.0]; stretches (0,5)m2.5 (5,10)m7.5 (10,14)m12
        assert out == [2.5, 7.5, 12.0]

    def test_gap_at_least_min_change_gap_not_merged(self):
        # 0.9 s apart → two separate caption events (default gap is 0.8)
        out = ocr.plan_sample_times_v2(14.0, 2.0, [], [5.0, 5.9, 10.0])
        # merged → [5.0, 5.9, 10.0]; sliver (5,5.9)=0.9s? kept: ≥0.4 → mid 5.45
        assert out == [2.5, 5.45, 7.95, 12.0]

    def test_sliver_stretches_skipped(self):
        # a 0.2 s stretch can't hold a steady caption → no probe there
        out = ocr.plan_sample_times_v2(14.0, 2.0, [], [6.0, 6.2, 10.0])
        # 6.2 merges into 6.0 (< 0.8 gap) → stretches (0,6) (6,10) (10,14)
        assert 6.1 not in out
        assert out == [3.0, 8.0, 12.0]

    def test_changes_outside_duration_dropped(self):
        out = ocr.plan_sample_times_v2(10.0, 2.0, [], [-5.0, 4.0, 99.0])
        # only 4.0 survives → stretches (0,4) m2.0 and (4,10) m7.0
        assert out == [2.0, 7.0]

    def test_cap_keeps_asr_first(self):
        changes = [float(i) for i in range(1, 200)]  # many events
        spans = [{"start": 50.0, "end": 51.0}]       # one ASR anchor mid 50.5
        out = ocr.plan_sample_times_v2(200.0, 2.0, spans, changes,
                                       max_frames=30)
        assert len(out) <= 30
        assert 50.5 in out  # ASR anchor survives the cap

    def test_empty_everything_falls_back(self):
        out = ocr.plan_sample_times_v2(30.0, 2.0, [], [])
        assert out == ocr._fallback_sample_times(30.0, 2.0, [])


# ------------------------------------------------------------- merge_cues snap

class TestMergeCuesChangeSnap:
    def _run(self, frames, changes, interval=2.0):
        return ocr.merge_cues(frames, interval, change_times=changes)

    def test_start_snaps_to_real_change(self):
        # frame at t=6 saw caption A; the real change was at 5.2
        cues = self._run([(6.0, "你好世界")], changes=[5.2])
        assert len(cues) == 1
        assert cues[0]["start"] == pytest.approx(5.2)

    def test_start_falls_back_to_half_interval(self):
        # change at 3.0 is too far from the frame at 8.0 (> interval+0.5)
        cues = self._run([(8.0, "你好世界")], changes=[3.0])
        assert cues[0]["start"] == pytest.approx(7.0)  # 8 - interval/2

    def test_end_snaps_to_next_change(self):
        # caption seen until 8.0, next change at 8.4 → end snaps there
        cues = self._run([(6.0, "你好"), (8.0, "你好")], changes=[5.2, 8.4])
        assert cues[0]["end"] == pytest.approx(8.4)

    def test_far_next_change_keeps_estimate(self):
        # next change 10 s away — snapping would swallow real content
        cues = self._run([(6.0, "你好")], changes=[5.0, 15.0])
        assert cues[0]["end"] == pytest.approx(8.0)  # t + interval

    def test_no_snap_without_changes(self):
        cues = self._run([(6.0, "你好")], changes=None)
        assert cues[0]["start"] == pytest.approx(5.0)
        assert cues[0]["end"] == pytest.approx(8.0)

    def test_end_always_after_start(self):
        # change times that would produce start>=end must not crash
        cues = self._run([(6.0, "你好")], changes=[5.9, 6.05])
        for c in cues:
            assert c["end"] > c["start"]
