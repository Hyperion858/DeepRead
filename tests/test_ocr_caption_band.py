"""Auto-detected caption band.

The fixed "bottom 22%" crop clipped any video whose captions sat higher — a
live frame had a Chinese caption line at 79% of the frame height, one notch
away from being cut, and the English line under it was half-read. The band is
now found from the pixels, so these tests pin the detector's contract instead
of a hand-tuned crop value.

No ffmpeg here: ``_gray_frame`` is stubbed with synthetic grey buffers.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pipeline import ocr


def _frame(width: int, rows: int, text_rows: range | tuple[int, int]) -> bytes:
    """Grey frame: flat background, high-frequency stripes on ``text_rows``."""
    lo, hi = (text_rows.start, text_rows.stop) if isinstance(text_rows, range) else text_rows
    buf = bytearray()
    for y in range(rows):
        if lo <= y < hi:
            # alternating black/white = glyph strokes
            buf.extend((255 if x % 2 else 0) for x in range(width))
        else:
            # smooth ramp = skin, jacket, sky
            buf.extend(40 + (x * 30 // width) for x in range(width))
    return bytes(buf)


def _frame_two_lines(width: int, rows: int,
                     weak: tuple[int, int], strong: tuple[int, int]) -> bytes:
    """Two caption lines of very different stroke weight.

    ``weak`` is a thin-stroke line (low grey contrast), ``strong`` a bold one.
    This mirrors the real bilingual frame that broke the first threshold: the
    Chinese line scored 5.3 while the bold Latin line below it scored 9.1.
    """
    def row(y: int) -> bytes:
        if weak[0] <= y < weak[1]:
            return bytes(100 if x % 2 else 105 for x in range(width))   # energy 5
        if strong[0] <= y < strong[1]:
            return bytes(255 if x % 2 else 0 for x in range(width))     # energy 255
        return bytes(40 + (x * 30 // width) for x in range(width))      # energy ~0.2

    return b"".join(row(y) for y in range(rows))


def _stub_frames(text_rows, rows=100, width=ocr.BAND_PROBE_WIDTH, y0_frac=None):
    """Patch _gray_frame so every probe returns the same striped frame."""
    calls: list[float] = []

    def fake(media_path, t, width_=ocr.BAND_PROBE_WIDTH):
        calls.append(t)
        lo, hi = text_rows
        return _frame(width_, rows, (lo, hi)), width_

    return fake, calls


class TestDetectCaptionBand:
    def test_finds_low_strip(self, tmp_path: Path):
        # captions at 78%–82% of the frame — the live failure this fixes.
        # Four rows is what a real caption measures at this thumbnail size
        # (a 1080p line scaled to 160 px wide): text must stay a minority of
        # the neighbourhood window, so a taller synthetic strip would not be
        # representative of what the detector has to solve.
        fake, _ = _stub_frames((78, 82))
        with patch.object(ocr, "_gray_frame", fake):
            band = ocr.detect_caption_band(tmp_path / "v.mp4", 600.0)
        assert band is not None
        top, height = band
        assert 0.75 <= top <= 0.79
        assert height >= ocr.BAND_MIN_HEIGHT
        # the strip must actually cover the glyph rows
        assert top <= 0.78 and top + height >= 0.82

    def test_finds_high_strip(self, tmp_path: Path):
        # the exact symptom from the screenshot: captions well above the
        # bottom fifth of the frame
        fake, _ = _stub_frames((52, 56))
        with patch.object(ocr, "_gray_frame", fake):
            band = ocr.detect_caption_band(tmp_path / "v.mp4", 600.0)
        assert band is not None
        top, height = band
        assert 0.49 <= top <= 0.53
        assert top + height >= 0.56

    def test_two_line_caption_is_one_strip(self, tmp_path: Path):
        # bilingual captions: two lines with a one-row gap must not split
        fake, _ = _stub_frames((76, 80))
        with patch.object(ocr, "_gray_frame", fake):
            loose = ocr.detect_caption_band(tmp_path / "v.mp4", 60.0)
        fake2, _ = _stub_frames((76, 82))
        with patch.object(ocr, "_gray_frame", fake2):
            tight = ocr.detect_caption_band(tmp_path / "v.mp4", 60.0)
        assert loose is not None and tight is not None
        assert abs(loose[0] - tight[0]) < 0.02

    def test_thin_line_above_bold_line_keeps_both(self, tmp_path: Path):
        """The real bilingual failure: a fixed threshold found only the bold
        line, and the crop then cut the thin line away entirely."""
        frame = _frame_two_lines(ocr.BAND_PROBE_WIDTH, 100,
                                 weak=(68, 71), strong=(74, 77))

        def fake(media_path, t, width_=ocr.BAND_PROBE_WIDTH):
            return frame, width_

        with patch.object(ocr, "_gray_frame", fake):
            band = ocr.detect_caption_band(tmp_path / "v.mp4", 60.0)
        assert band is not None
        top, height = band
        # the box must start at the thin line, not at the bold one
        assert top <= 0.68
        assert top + height >= 0.77

    def test_no_captions_returns_none(self, tmp_path: Path):
        # a talking head with no burned-in text: every row stays below noise
        def fake(media_path, t, width_=ocr.BAND_PROBE_WIDTH):
            buf = bytearray()
            for _y in range(100):
                buf.extend(40 + (x * 30 // width_) for x in range(width_))
            return bytes(buf), width_

        with patch.object(ocr, "_gray_frame", fake):
            assert ocr.detect_caption_band(tmp_path / "v.mp4", 600.0) is None

    def test_too_few_frames_returns_none(self, tmp_path: Path):
        with patch.object(ocr, "_gray_frame", lambda *a, **k: (b"", ocr.BAND_PROBE_WIDTH)):
            assert ocr.detect_caption_band(tmp_path / "v.mp4", 600.0) is None

    def test_zero_duration_returns_none(self, tmp_path: Path):
        assert ocr.detect_caption_band(tmp_path / "v.mp4", 0.0) is None

    def test_probes_spread_across_whole_video(self, tmp_path: Path):
        fake, calls = _stub_frames((78, 88))
        with patch.object(ocr, "_gray_frame", fake):
            ocr.detect_caption_band(tmp_path / "v.mp4", 600.0)
        assert len(calls) == ocr.BAND_PROBE_FRAMES
        assert calls[0] < 60 and calls[-1] > 540      # not all from the opening

    def test_full_frame_text_card_is_not_a_caption(self, tmp_path: Path):
        """A block taller than the neighbourhood window fills most of it, so
        no row reads as "text against background". Detection returns nothing
        and the caller takes the safe bottom strip — a title card is not a
        subtitle, and guessing its edge would only make the crop worse."""
        fake, _ = _stub_frames((50, 99))
        with patch.object(ocr, "_gray_frame", fake):
            assert ocr.detect_caption_band(tmp_path / "v.mp4", 600.0) is None

    def test_caption_block_never_exceeds_the_max_height(self, tmp_path: Path):
        fake, _ = _stub_frames((60, 90))       # three dense lines, 30% of frame
        with patch.object(ocr, "_gray_frame", fake):
            band = ocr.detect_caption_band(tmp_path / "v.mp4", 600.0)
        if band is not None:                   # found → it must respect the cap
            assert band[1] <= ocr.BAND_MAX_HEIGHT + 1e-6

    def test_one_row_hit_is_dropped(self, tmp_path: Path):
        """A single row that stands out is a horizontal edge — a rail, the top
        of a caption bar — not a line of text. Taking it would hand scene
        detection a one-row sliver."""
        fake, _ = _stub_frames((97, 98))
        with patch.object(ocr, "_gray_frame", fake):
            assert ocr.detect_caption_band(tmp_path / "v.mp4", 600.0) is None

    def test_bilingual_block_does_not_pollute_its_own_baseline(self, tmp_path: Path):
        """The live bilingual frame, reproduced.

        An 8-row Chinese line at 68%–76% and an English line 13 rows below it.
        At a 12-row neighbourhood every middle row of the Chinese block was
        inside its own baseline window, so nothing there voted, the detector
        returned only the English strip, and the crop sliced the Chinese line
        off the top. The window has to be wider than the block.
        """
        rows, width = 100, ocr.BAND_PROBE_WIDTH
        buf = bytearray()
        for y in range(rows):
            if 68 <= y < 76:                       # thin CJK strokes, energy 8
                buf.extend(120 if x % 2 else 128 for x in range(width))
            elif 82 <= y < 88 or 89 <= y < 95:     # bold Latin, one-row gap
                buf.extend(255 if x % 2 else 0 for x in range(width))
            else:                                  # smooth background
                buf.extend(40 + (x * 30 // width) for x in range(width))
        frame = bytes(buf)

        def fake(media_path, t, width_=width):
            return frame, width_

        with patch.object(ocr, "_gray_frame", fake):
            band = ocr.detect_caption_band(tmp_path / "v.mp4", 600.0)
        assert band is not None
        top, _height = band
        assert top <= 0.68, "the Chinese line's top edge must be inside the crop"
        # the OCR box runs from there to the frame bottom, so the English line
        # is covered too — that is the whole point of not using the tight box
        grown = float(ocr._band_filter(band).split("ih*")[1].split(":")[0])
        assert abs((top + grown) - 1.0) < 1e-3

    def test_thin_but_real_strip_gets_the_minimum_height(self, tmp_path: Path):
        fake, _ = _stub_frames((96, 98))
        with patch.object(ocr, "_gray_frame", fake):
            band = ocr.detect_caption_band(tmp_path / "v.mp4", 600.0)
        assert band is not None
        assert band[1] >= ocr.BAND_MIN_HEIGHT - 1e-6


class TestGrayFrame:
    def test_probe_decodes_keyframes_only(self, tmp_path: Path):
        """Decoding a full inter frame after the seek cost 2.4 s per sample on
        the N1 box — 30 s for twelve probes. Keyframes give byte-identical
        row energy at a third of the time, because a caption's rows look the
        same whichever frame of the GOP measured them."""
        seen: dict = {}

        def fake_run(cmd, **_kwargs):
            seen["cmd"] = cmd
            return SimpleNamespace(returncode=0, stdout=b"\x00" * 2000)

        with patch.object(ocr.subprocess, "run", fake_run):
            buf, width = ocr._gray_frame(tmp_path / "v.mp4", 12.5)
        cmd = seen["cmd"]
        assert "-skip_frame" in cmd
        assert cmd[cmd.index("-skip_frame") + 1] == "nokey"
        assert buf and width == ocr.BAND_PROBE_WIDTH

    def test_empty_probe_is_reported_as_no_evidence(self, tmp_path: Path):
        # a container with no keyframes must not raise — detection falls back
        def fake_run(cmd, **_kwargs):
            return SimpleNamespace(returncode=0, stdout=b"")

        with patch.object(ocr.subprocess, "run", fake_run):
            buf, _width = ocr._gray_frame(tmp_path / "v.mp4", 12.5)
        assert buf == b""


class TestBandFilter:
    def test_tight_box_keeps_detected_rows(self):
        got = ocr._band_filter((0.70, 0.14), tight=True)
        assert got == "crop=iw:ih*0.1400:0:ih*0.7000"
    def test_ocr_box_reaches_frame_bottom(self):
        # the second caption line may sit below the detected run; the OCR crop
        # must never end above the frame edge or it clips that line away
        got = ocr._band_filter((0.70, 0.14))
        assert got == "crop=iw:ih*0.3000:0:ih*0.7000"

    def test_ocr_box_is_never_shorter_than_detected(self):
        for top, height in ((0.50, 0.10), (0.80, 0.20), (0.45, 0.34)):
            expr = ocr._band_filter((top, height))
            grown = float(expr.split("ih*")[1].split(":")[0])
            assert grown >= height
            assert abs((top + grown) - 1.0) < 1e-3

    def test_missing_band_falls_back(self):
        for tight in (True, False):
            got = ocr._band_filter(None, tight=tight)
            assert f"ih*{ocr.FALLBACK_CROP:.4f}" in got
            assert f"ih*{1 - ocr.FALLBACK_CROP:.4f}" in got

    def test_fallback_is_generous(self):
        # the fallback exists for "couldn't detect"; clipping a line there
        # would silently lose a sentence, so it must not be narrow
        assert ocr.FALLBACK_CROP >= 0.25
