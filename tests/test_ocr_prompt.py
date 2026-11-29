"""What the vision model is actually shown, and how its answer is cleaned.

Two accuracy leaks lived here:

* the caption strip was scaled to 960 px wide, halving a 1080p frame's
  glyphs — thin CJK strokes dissolve at that size;
* the prompt said only "识别图中字幕文字", so the model freely merged two
  on-screen lines into one run-together string and would happily transcribe a
  channel handle or a watermark as if it were dialogue.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

from pipeline import ocr


class TestFrameResolution:
    def _capture(self, tmp_path: Path) -> str:
        captured: dict = {}

        def run(cmd, *a, **kw):
            captured["cmd"] = cmd
            out = Path(cmd[-1])
            out.write_bytes(b"jpeg")          # pretend the frame was written
            r = subprocess.CompletedProcess(cmd, 0)
            r.stdout, r.stderr = b"", b""
            return r

        with patch.object(subprocess, "run", run):
            ocr.extract_frames(tmp_path / "v.mp4", tmp_path,
                               band=(0.70, 0.15), sample_times=[1.0])
        return captured["cmd"][captured["cmd"].index("-vf") + 1]

    def test_crop_width_is_capped_but_never_upscaled(self, tmp_path: Path):
        vf = self._capture(tmp_path)
        assert f"{ocr.FRAME_MAX_WIDTH}:{ocr.FRAME_MAX_WIDTH}" in vf
        assert "force_original_aspect_ratio=decrease" in vf
        assert "960" not in vf                 # the old downscale is gone

    def test_ocr_crop_runs_from_the_band_top_to_the_frame_bottom(self, tmp_path: Path):
        vf = self._capture(tmp_path)
        assert "crop=iw:ih*0.3000:0:ih*0.7000" in vf

    def test_jpeg_quality_is_high_enough_for_thin_strokes(self, tmp_path: Path):
        captured: dict = {}

        def run(cmd, *a, **kw):
            captured["cmd"] = cmd
            Path(cmd[-1]).write_bytes(b"jpeg")
            r = subprocess.CompletedProcess(cmd, 0)
            r.stdout, r.stderr = b"", b""
            return r

        with patch.object(subprocess, "run", run):
            ocr.extract_frames(tmp_path / "v.mp4", tmp_path,
                               band=(0.70, 0.15), sample_times=[1.0])
        q = captured["cmd"][captured["cmd"].index("-q:v") + 1]
        assert int(q) <= 2


class TestPrompt:
    def test_prompt_asks_for_one_line_per_on_screen_line(self):
        assert "逐行" in ocr.OCR_PROMPT

    def test_prompt_excludes_overlays(self):
        for word in ("台标", "水印", "账号名"):
            assert word in ocr.OCR_PROMPT

    def test_prompt_forbids_interpretation(self):
        for word in ("不翻译", "不纠错", "不解释"):
            assert word in ocr.OCR_PROMPT

    def test_prompt_still_allows_no_caption(self):
        assert "空字符串" in ocr.OCR_PROMPT


class TestCleanOcrText:
    def test_two_lines_become_one_string(self):
        assert ocr.clean_ocr_text("我在全国学生联合会工作\n"
                                  "I work for the national union of students.") == \
            "我在全国学生联合会工作 I work for the national union of students."

    def test_blank_lines_collapse(self):
        assert ocr.clean_ocr_text("line one\n\n\n   \nline two") == "line one line two"

    def test_windows_newlines(self):
        assert ocr.clean_ocr_text("a\r\nb") == "a b"

    def test_single_line_untouched(self):
        assert ocr.clean_ocr_text("  hello there.  ") == "hello there."

    def test_no_caption_stays_empty(self):
        assert ocr.clean_ocr_text("") == ""
        assert ocr.clean_ocr_text("\n\n") == ""

    def test_json_wrapper_still_unwrapped(self):
        assert ocr.clean_ocr_text('{"subtitle": "hello there"}') == "hello there"


def test_clean_text_survives_the_bilingual_split():
    """Two-line answers must still split into main text + free translation."""
    from pipeline.align import _split_bilingual
    cleaned = ocr.clean_ocr_text("我在全国学生联合会工作\n"
                                 "I work for the national union of students.")
    main, secondary = _split_bilingual(cleaned)
    assert main and secondary
    assert ("national union" in main) != ("national union" in secondary)


def test_model_refusal_is_not_a_caption():
    """The exact two junk cues from the live 196 s farm vlog are dropped."""
    import pytest
    ocr = pytest.importorskip("pipeline.ocr")
    assert ocr.is_model_refusal(
        "很抱歉，你提供的字幕内容来自受版权保护的视频/影视材料，我不能为你转录这些受版权保护的文字内容。"
        " 我可以帮你： 1. 提供该视频字幕的简短摘要；")
    assert ocr.is_model_refusal(
        "no 不会的图中的文字均不属于说话字幕（左侧竖排为装饰文字，瓶盖为品牌标识），按照要求应输出空字符串。")
    assert ocr.is_model_refusal("I'm sorry, I can't transcribe copyrighted material.")
    # real captions must survive
    assert not ocr.is_model_refusal("the apple cider is really good too 苹果酒也很不错")
    assert not ocr.is_model_refusal("no dogs. that means you 不让狗进 说你呢")
    assert not ocr.is_model_refusal("")
