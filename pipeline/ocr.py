"""Hard-subtitle (burned-in) OCR extraction.

Douyin videos carry subtitles burned into the pixels — no subtitle stream.
Pipeline: sample bottom-region frames at a fixed interval via ffmpeg,
send crops to a vision LLM (OpenAI-compatible /chat/completions with
image_url data URIs), then merge identical consecutive captions into
timed cue lines. These cues feed the same align channel as embedded
subtitles (source="ocr").
"""
from __future__ import annotations

import base64
import json
import math
import re
import shutil
import subprocess
import threading
import time as _time_module
from pathlib import Path
from typing import Any, Callable

import httpx

from pipeline.transcribe import PipelineCancelled, detect_lang, probe_duration

SAMPLE_INTERVAL = 2.0   # seconds between sampled frames
OCR_PREFIX = "OCR"

# scene-detection defaults (overridable via cfg: ocr_scene_threshold etc.)
SCENE_THRESHOLD = 0.12      # caption band change sensitivity (0.4 is ffmpeg's
                            # default full-frame scene cut — captions need far less)
MAX_FRAMES = 80             # hard cap on OCR vision calls per course
MIN_CHANGE_GAP = 0.8        # scene changes closer than this are one caption event
# Floor on sampling density, in seconds of media per sampled frame. A burned
# caption stays on screen ~2-3 s; sampling sparser than this misses whole
# lines, which the caller reports as "OCR 只识别出 41 条". The configured
# ocr_max_frames stays the ceiling — this only lifts a budget that is too
# small for the media length (80 frames for a 12:40 video = one frame every
# 9.5 s). Both numbers are logged so the effective budget is never a secret.
MIN_SAMPLE_DENSITY = 3.0
# A burned caption never sits on screen for a quarter of a minute. Joins that
# would push a cue past this are refused, so two different lines can't fuse
# into one 15 s blob (live: a 15.27 s cue holding 6 words).
MAX_CUE_SPAN = 6.0

# ---- caption band auto-detection -----------------------------------------
# The fixed "bottom 22%" crop clipped any video whose captions sat higher: a
# live frame had the Chinese line's top edge at 79% of the frame height, one
# notch away from being cut, and the English line below it was half-read.
# The band is found from the pixels themselves, so nothing has to be tuned by
# hand. Implemented with the ffmpeg already in the image — the runtime ships
# neither numpy nor Pillow, and pulling in a 20 MB wheel to move a crop box is
# a bad trade.
BAND_PROBE_FRAMES = 12      # frames sampled to locate the strip
BAND_PROBE_WIDTH = 160      # thumbnail width; row resolution ≈ frame_h/this
BAND_SEARCH_FROM = 0.45     # captions never live above this fraction
BAND_PAD = 0.012            # pad the detected run so glyph ascenders survive
BAND_BRIDGE_ROWS = 6        # a two-line subtitle is ONE strip; at 90 rows a
                            # line gap is 2-5 rows, so bridge that much
BAND_NEIGHBOURHOOD = 10     # rows either side that define "locally elevated".
                            # Must stay wider than the thickest single caption
                            # block, or the block pollutes its own baseline: a
                            # bilingual frame has an 8-row Chinese line, and at
                            # +/-6 (12-row window) those 8 rows were the
                            # majority, the median landed on the glyphs, and
                            # every middle row went unvoted — the detector then
                            # returned the English line below it and the crop
                            # sliced the Chinese line clean off.
BAND_CONTRAST_RATIO = 0.15  # a text row beats its neighbourhood by 15%
BAND_CONTRAST_FLOOR = 1.0   # ...and by at least this much, on flat footage
BAND_MIN_HEIGHT = 0.05      # never hand scene detection a 1-row sliver
BAND_MIN_RUN_ROWS = 2       # a one-row hit is an edge, not a line of text
BAND_MAX_HEIGHT = 0.34      # a "caption" taller than a third is a text card
# Only used when detection finds nothing (no burned-in captions, a talking
# head with no text, an ffmpeg that refused to hand over a frame). Kept wide
# on purpose: the cost of reading extra pixels is a slightly bigger image,
# the cost of clipping a line is a lost sentence.
FALLBACK_CROP = 0.30
# Output width ceiling for the cropped caption strip. 960 halved a 1080p
# frame's glyphs, which is where thin CJK strokes started dissolving.
FRAME_MAX_WIDTH = 1600


def _vision_provider(cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve vision model for OCR.

    Roles: vision_provider (dedicated) -> chat_provider -> first provider.
    Model: vision_model -> chat_model.
    """
    providers = cfg.get("providers") or []
    pid = cfg.get("vision_provider") or cfg.get("chat_provider")
    prov = next((p for p in providers if p.get("id") == pid), None)
    if prov is None and providers:
        prov = providers[0]
    model = cfg.get("vision_model") or cfg.get("chat_model") or ""
    return {"id": (prov or {}).get("id", ""),
            "base_url": (prov or {}).get("base_url", "").rstrip("/"),
            "api_key": (prov or {}).get("api_key", ""),
            "model": model}


def _gray_frame(media_path: Path, t: float, width: int = BAND_PROBE_WIDTH) -> tuple[bytes, int]:
    """One frame as raw grey bytes at ``width`` px wide, straight from ffmpeg.

    Seeks to the first keyframe at or after ``t``. Decoding a full inter frame
    after the seek dominated the whole probe: 2.4 s per sample on the N1 box,
    30 s for the twelve probes. Keyframe-only decoding cuts that to 0.9 s with
    byte-identical output — a caption's rows don't care which frame of the GOP
    they were measured on. If a container has no keyframes at all this returns
    nothing, which the caller already treats as "no evidence" and answers with
    the generous bottom strip.
    """
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-skip_frame", "nokey",
             "-ss", f"{max(t, 0.0):.3f}", "-i", str(media_path),
             "-frames:v", "1", "-vf", f"scale={width}:-2,format=gray",
             "-f", "rawvideo", "-"],
            capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return b"", width
    if r.returncode != 0 or len(r.stdout) < width * 8:
        return b"", width
    return r.stdout, width


def _row_energy(buf: bytes, width: int) -> list[float]:
    """Per-row horizontal edge energy.

    A caption line is glyph strokes alternating against the background, so its
    rows produce many large horizontal jumps; a cheek, a jacket or a tree
    produces a smooth ramp. That difference is what locates the strip.
    """
    rows = len(buf) // width
    energy = [0.0] * rows
    if rows <= 0 or width < 4:
        return energy
    for y in range(rows):
        base = y * width
        prev = buf[base]
        total = 0
        for x in range(1, width):
            cur = buf[base + x]
            total += abs(cur - prev)
            prev = cur
        energy[y] = total / (width - 1)
    return energy


def detect_caption_band(
    media_path: Path,
    duration: float,
    progress_cb: Callable[[float, str], None] | None = None,
) -> tuple[float, float] | None:
    """Locate the burned-caption strip as ``(top_fraction, height_fraction)``.

    Samples frames across the whole video, scores every row by horizontal edge
    energy against its own neighbourhood, and keeps the rows that stand out in
    at least a third of the frames — a caption holds its rows, swaying grass,
    a walking person or a moving camera do not. Returns None when the evidence
    is too thin, so the caller can fall back to the safe bottom strip.

    The returned box is the **tight** one (only the rows that stood out). The
    top edge is the number that matters; see ``_band_filter`` for why callers
    grow it differently.
    """
    if not duration or duration <= 1:
        return None
    energies: list[list[float]] = []
    for i in range(BAND_PROBE_FRAMES):
        t = duration * (i + 0.5) / BAND_PROBE_FRAMES
        buf, width = _gray_frame(media_path, t)
        if not buf:
            continue
        energies.append(_row_energy(buf, width))
        if progress_cb:
            progress_cb(0.02, f"定位字幕区域…已采样 {len(energies)}/{BAND_PROBE_FRAMES} 帧")
    if len(energies) < 3:
        return None
    rows = min(len(e) for e in energies)
    if rows < 40:
        return None
    search_from = int(rows * BAND_SEARCH_FROM)

    # A row is "text" when it stands out from its own neighbourhood, not from
    # the whole frame. The first version compared every row against the frame
    # median times four, which works on a calm picture and collapses on a
    # busy one: on real footage of a pony in a sunlit field the grass pushed
    # the median row energy to 17 and the caption rows only reached 24 — a
    # threshold of 69 that nothing could ever clear, so detection returned
    # nothing and the crop fell back blind.
    #
    # Local contrast is scale-free: white glyphs on grass beat their
    # surrounding rows by the same relative margin as white glyphs on a flat
    # gradient, so one rule covers both. Votes across frames then discard
    # whatever moves — a caption holds its rows, swaying grass does not.
    votes = [0] * rows
    for e in energies:
        for y in range(search_from, rows):
            lo = max(search_from, y - BAND_NEIGHBOURHOOD)
            hi = min(rows, y + BAND_NEIGHBOURHOOD + 1)
            around = sorted(e[lo:y] + e[y + 1:hi])
            if not around:
                continue
            # The baseline is the middle of the neighbourhood: text has to be
            # a minority of the 2*BAND_NEIGHBOURHOOD window to read as text.
            # Real captions are 3-8 rows at this thumbnail size (a 1080p line
            # scaled to 160 px wide), so the window has to be comfortably
            # wider than that — see the constant's comment for what happened
            # at 12 rows. The same minority rule is what keeps textured
            # footage — grass, a printed jacket — from reading as text
            # everywhere. A full-frame title card is the one case it does not
            # cover, and that is fine: a title card is not a subtitle, and the
            # caller falls back to the generous bottom strip.
            base = around[len(around) // 2]
            if e[y] - base > max(base * BAND_CONTRAST_RATIO, BAND_CONTRAST_FLOOR):
                votes[y] += 1
    # a caption need not hold the screen the whole time; a third of the probes
    # is enough evidence, while still being far more than moving background
    # can accumulate at any one row
    need = max(2, len(energies) // 3)
    hits = [y for y in range(search_from, rows) if votes[y] >= need]
    if not hits:
        return None
    # bridge a line gap: a two-line bilingual caption is ONE strip
    runs: list[list[int]] = []
    for y in hits:
        if runs and y - runs[-1][1] <= BAND_BRIDGE_ROWS:
            runs[-1][1] = y
        else:
            runs.append([y, y])
    # a single row that stands out is a horizontal edge (a rail, a table, the
    # top of a caption bar) — real text is at least two rows at this resolution
    runs = [r for r in runs if r[1] - r[0] + 1 >= BAND_MIN_RUN_ROWS]
    if not runs:
        return None
    # Weak bands are ignored, strong ones are not. A caption in every frame
    # collects votes on nearly every probe; a patterned jacket in real footage
    # managed 5 of 12 against the caption's 11, and a rail managed one row.
    # Requiring half the strongest run's evidence drops both, and taking the
    # TOPMOST survivor is the safe direction: cropping above the caption only
    # adds background, cropping below its top edge cuts a line in half.
    peak = max(max(votes[y] for y in range(a, b + 1)) for a, b in runs)
    strong = [r for r in runs
              if max(votes[y] for y in range(r[0], r[1] + 1)) * 2 >= peak]
    lo, hi = strong[0]
    top = max(BAND_SEARCH_FROM, lo / rows - BAND_PAD)
    bottom = min(1.0, (hi + 1) / rows + BAND_PAD)
    if bottom - top < BAND_MIN_HEIGHT:
        bottom = min(1.0, top + BAND_MIN_HEIGHT)
        top = max(0.0, bottom - BAND_MIN_HEIGHT)
    if bottom - top > BAND_MAX_HEIGHT:
        top = bottom - BAND_MAX_HEIGHT
    return round(top, 4), round(bottom - top, 4)


def _crop_filter(top: float, height: float) -> str:
    """ffmpeg crop expression for a band given as height fractions."""
    return f"crop=iw:ih*{height:.4f}:0:ih*{top:.4f}"


def _band_filter(band: tuple[float, float] | None, tight: bool = False) -> str:
    """Crop expression for the detected band, or the safe bottom strip.

    Two callers want two different boxes and both matter:

    * OCR wants the **generous** box — from the detected top edge all the way
      down to the frame's bottom. The detector only sees the rows that lit
      up, so a second caption line a few rows lower (bilingual subs, a
      two-row wrap) can sit outside the detected run; extending to the edge
      costs a little extra background and guarantees nothing is clipped. The
      top edge is the only one worth cutting at, because that is the failure
      that costs a sentence.
    * Scene detection wants the **tight** box — it only asks "did the strip
      change", and a taller crop would fire on a person moving instead.
    """
    if not band:
        return _crop_filter(1.0 - FALLBACK_CROP, FALLBACK_CROP)
    top, height = band
    if tight:
        return _crop_filter(top, height)
    return _crop_filter(top, 1.0 - top)


def detect_caption_changes(
    media_path: Path,
    workdir: Path,
    threshold: float = SCENE_THRESHOLD,
    progress_cb: Callable[[float, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    band: tuple[float, float] | None = None,
    duration: float = 0.0,
) -> list[float]:
    """Detect caption-band scene changes with ONE ffmpeg pass.

    Crops the caption strip and asks ffmpeg's scene detector when it changes —
    each hit is a caption appearing/switching/leaving. This turns sampling
    from a blind fixed grid into "probe every stable stretch's midpoint": the
    same caption coverage with a fraction of the vision calls.

    ``band`` is the auto-detected strip; without it the safe bottom strip is
    used, which still works when a video's captions happen to sit low.

    The pass decodes keyframes only (-skip_frame nokey) and streams ffmpeg's
    ``-progress`` live, so the decoded media clock feeds a heartbeat tick
    every ~2 s.

    Returns change times in seconds (sorted). Any failure (no ffmpeg, broken
    stream, user cancel) yields [] and the caller falls back to the legacy
    sampler — scene detection is an optimization, never a hard dependency.
    """
    vf = (f"{_band_filter(band, tight=True)},scale=320:-2,"
          f"select='gt(scene,{max(0.01, min(threshold, 0.9)):.2f})',showinfo")
    # -skip_frame nokey: decode I-frames only (~1 per GOP instead of every
    # frame). The scene score is computed between consecutive pictures that
    # reach the filter — consecutive keyframes ~7 s apart still light up when
    # the caption band changed. On the N1 this took a 12:40 video's scan from
    # ~9 min (22803 frames) to seconds (~108 I-frames); caption switches
    # mid-GOP are covered by the sampler's 3 s density floor + ASR anchors,
    # and scene detection is best-effort anyway (failure -> legacy sampler).
    cmd = ["ffmpeg", "-skip_frame", "nokey", "-i", str(media_path),
           "-vf", vf, "-f", "null", "-nostats", "-progress", "pipe:1", "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        return []
    # showinfo reports to stderr while -progress writes stdout; drain stderr
    # on a helper thread so the stdout heartbeat loop never blocks on a full
    # pipe buffer.
    assert proc.stdout is not None and proc.stderr is not None
    err_chunks: list[bytes] = []
    t_err = threading.Thread(
        target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
    t_err.start()

    started = _time_module.monotonic()
    last_tick = 0.0
    if progress_cb:
        progress_cb(0.04, "扫描字幕切换点…（逐帧解码画面，长视频需要几分钟）")
    try:
        for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            # out_time_ms / out_time_us both carry MICROseconds (ffmpeg's
            # naming is misleading) — they are the decoded media clock
            if not (line.startswith("out_time_ms=") or line.startswith("out_time_us=")):
                continue
            try:
                t = float(line.split("=", 1)[1]) / 1e6
            except ValueError:
                continue
            if duration > 0 and t >= 0 and progress_cb is not None:
                now = _time_module.monotonic()
                if now - last_tick >= 2.0:
                    last_tick = now
                    frac = max(0.0, min(1.0, t / duration))
                    progress_cb(0.04 + 0.26 * frac,
                                f"扫描字幕切换点… {int(frac * 100)}%")
            if should_cancel and should_cancel():
                proc.kill()
                raise PipelineCancelled
            if _time_module.monotonic() - started > 1800:
                proc.kill()
                break
        t_err.join(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except Exception:  # noqa: BLE001 — best-effort pipe cleanup
                pass
    if proc.returncode != 0:
        return []
    times: list[float] = []
    blob = err_chunks[0].decode(errors="replace") if err_chunks else ""
    for m in re.finditer(r"pts_time:(\d+(?:\.\d+)?)", blob):
        t = float(m.group(1))
        if t >= 0:
            times.append(t)
    times = sorted(set(times))
    if progress_cb:
        progress_cb(0.30, (f"字幕扫描完成：{len(times)} 个切换点" if times
                           else "字幕扫描未发现切换点，回退按句采样"))
    return times


def _fallback_sample_times(duration: float, interval: float,
                           speech_spans: list[dict[str, Any]] | None) -> list[float]:
    """Legacy sampler (used when scene detection produced nothing): one probe
    per spoken sentence plus a dense sweep of silent stretches, or a uniform
    interval grid when there is no transcript."""
    if not speech_spans:
        n = max(1, round(duration / interval))
        return [round((i + 0.5) * interval, 2) for i in range(n)]
    times: list[float] = []
    for s in speech_spans:
        mid = (s["start"] + s["end"]) / 2
        if 0 <= mid < duration:
            times.append(round(mid, 2))
    # silent stretches: complement of [start, end] of speech
    spans = sorted((s["start"], s["end"]) for s in speech_spans if s["end"] > s["start"])
    silence: list[tuple[float, float]] = []
    prev = 0.0
    for a, b in spans:
        if a - prev >= interval:
            silence.append((prev, a))
        prev = max(prev, b)
    if duration - prev >= interval:
        silence.append((prev, duration))
    for a, b in silence:
        t = a + interval / 2
        while t < b:
            times.append(round(t, 2))
            t += interval
    return sorted(set(times))


def effective_frame_budget(duration: float, configured: int | None) -> int:
    """Frame budget actually used: never sparser than one frame per
    ``MIN_SAMPLE_DENSITY`` seconds of media.

    The configured ``ocr_max_frames`` stays the ceiling for normal-length
    material; it only wins when it is already generous enough. The shipped
    default (80) on a 12:40 interview means one frame every 9.5 s, which
    simply cannot see 2-3 s captions — that is why a video full of burned
    subtitles yielded 41 cues. Both the configured and the effective number
    reach the run log, so the lift is never silent.
    """
    budget = max(10, int(configured or MAX_FRAMES))
    if duration and duration > 0:
        budget = max(budget, int(math.ceil(float(duration) / MIN_SAMPLE_DENSITY)))
    return budget


def plan_sample_times_v2(
    duration: float,
    interval: float,
    speech_spans: list[dict[str, Any]] | None,
    change_times: list[float] | None,
    max_frames: int = MAX_FRAMES,
    min_change_gap: float = MIN_CHANGE_GAP,
) -> list[float]:
    """Scene-aware sampler: stable-stretch midpoints ∪ per-sentence probes.

    change_times partition the timeline into caption-stable stretches; the
    midpoint of each stretch is where a burned caption is guaranteed steady.
    ASR sentence midpoints are kept as extra anchors (captions burn while
    people speak — a probe inside every sentence catches its caption even
    when the scene detector missed a slow fade). Merged, deduped, and capped
    at max_frames (ASR anchors survive the cap first: they carry the
    cross-check duty; the rest fills chronologically).

    Falls back to _fallback_sample_times when scene detection returned
    nothing (no ffmpeg, silent failure) or nothing at all was sampled.
    """
    if not change_times:
        return _fallback_sample_times(duration, interval, speech_spans)
    # merge scene changes closer than min_change_gap (fade-in/out flapping
    # fires several cuts for ONE caption event)
    merged: list[float] = []
    for t in sorted(change_times):
        if 0 < t < duration:
            if merged and t - merged[-1] < min_change_gap:
                continue
            merged.append(t)
    boundaries = [0.0] + merged + [duration]
    # stable-stretch midpoints (skip slivers — no caption settles in <0.4 s)
    stable = [round((a + b) / 2, 2)
              for a, b in zip(boundaries, boundaries[1:]) if b - a >= 0.4]
    # per-sentence probes
    asr_times: list[float] = []
    for s in speech_spans or []:
        mid = (s["start"] + s["end"]) / 2
        if 0 <= mid < duration:
            asr_times.append(round(mid, 2))
    probes = sorted(set(asr_times) | set(stable))
    if not probes:
        return _fallback_sample_times(duration, interval, speech_spans)
    if len(probes) <= max_frames:
        return probes
    # Over budget: thin BOTH groups out evenly across the whole timeline.
    # The old code kept every ASR anchor and then sliced `[:max_frames]`,
    # which did two harmful things: with 203 anchors on a 12:40 video the
    # fill quota went to 0 (no scene probe survived) and the final slice cut
    # the anchors chronologically — OCR silently stopped at ~3:44 and the
    # remaining nine minutes were never looked at. Striding keeps the ASR
    # cross-check duty (half the budget) without abandoning caption coverage.
    asr_u = sorted(set(asr_times))
    stable_u = sorted(set(stable))
    asr_n = min(len(asr_u), max_frames // 2)
    stable_n = min(len(stable_u), max_frames - asr_n)
    asr_n = min(len(asr_u), max_frames - stable_n)   # hand surplus back
    picked = set(_stride(asr_u, asr_n)) | set(_stride(stable_u, stable_n))
    if len(picked) < max_frames:                      # a thin group: top up
        rest = [t for t in probes if t not in picked]
        picked |= set(_stride(rest, max_frames - len(picked)))
    return _stride(sorted(picked), max_frames)


def _stride(items: list[float], n: int) -> list[float]:
    """Pick ``n`` items spread evenly over the list, both ends included.

    Sampling the HEAD of a long list is how a budget cap turned into "OCR
    only covered the first 3 minutes"; an even stride covers the whole film.
    """
    if n <= 0 or not items:
        return []
    if n >= len(items):
        return list(items)
    if n == 1:
        return [items[len(items) // 2]]
    step = (len(items) - 1) / (n - 1)
    return [items[round(i * step)] for i in range(n)]


def probe_fps(media_path: Path) -> float:
    """Average frame rate of the first video stream; 0.0 when unprobeable."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate",
             "-of", "default=noprint_wrappers=1:nokey=1", str(media_path)],
            capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return 0.0
    lines = r.stdout.decode(errors="replace").strip().splitlines()
    if not lines or "/" not in lines[0]:
        return 0.0
    num, _, den = lines[0].strip().partition("/")
    try:
        n, d = float(num), float(den) or 1.0
        return n / d if n > 0 else 0.0
    except ValueError:
        return 0.0


def _extract_frames_single_pass(
    media_path: Path,
    frames_dir: Path,
    sample_times: list[float],
    band: tuple[float, float] | None,
    progress_cb: Callable[[float, str], None] | None,
    should_cancel: Callable[[], bool] | None,
    threads: int,
) -> list[Path] | None:
    """ONE ffmpeg decode pass emits a frame at every sample point.

    Per-sample seeks each decode forward from the preceding keyframe (the
    observed source has a ~7 s GOP): 254 seeks ≈ 30 min on the N1's four
    A53 cores, because every seek re-decodes up to a GOP and the 4 concurrent
    ffmpeg processes fight each other's threads. One full pass decodes fewer
    frames in total than all those partial GOPs, keeps one warm decoder on
    every core, and lands on the exact requested frame — no precision loss.

    Returns the frames named by SAMPLE index (f<i>.jpg ↔ sample_times[i]) on
    success, or None when this path is unavailable or failed — the caller then
    falls back to the per-seek path instead of failing the course.
    """
    fps = probe_fps(media_path)
    if fps <= 0:
        return None
    duration = probe_duration(media_path) or 0.0
    # a sample time past EOF would wait for a frame that never comes
    cap = int(duration * fps) - 1 if duration > 0 else 10**9
    # sample index -> frame number; two samples rounding onto one frame keep
    # the earlier index (same picture 33 ms apart, one OCR is enough)
    pairs: dict[int, int] = {}
    for i, t in enumerate(sample_times):
        pairs.setdefault(min(max(round(t * fps), 0), max(cap, 0)), i)
    ks = sorted(pairs)
    if not ks:
        return None
    # filtergraph commas must be escaped — select's arg is one expression
    expr = "+".join(f"eq(n\\,{k})" for k in ks)
    vf = (f"{_band_filter(band)},"
          f"scale={FRAME_MAX_WIDTH}:{FRAME_MAX_WIDTH}:force_original_aspect_ratio=decrease,"
          f"select={expr}")
    out_pattern = frames_dir / "o%06d.jpg"
    cmd = ["ffmpeg", "-y", "-v", "error", "-nostdin",
           "-i", str(media_path),
           "-vf", vf, "-fps_mode", "passthrough", "-frames:v", str(len(ks)),
           "-q:v", "2", "-threads", str(max(1, threads)),
           str(out_pattern),
           "-progress", "pipe:1", "-nostats"]
    started = _time_module.monotonic()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except OSError:
        return None
    err_tail: list[bytes] = []

    def _drain_stderr() -> None:
        try:
            for chunk in iter(lambda: proc.stderr.read(4096), b""):
                err_tail.append(chunk)
                del err_tail[:-8]        # keep only the tail for the report
        except Exception:  # noqa: BLE001 — reader must never wedge the pipe
            pass

    threading.Thread(target=_drain_stderr, daemon=True).start()
    cancelled = False
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            # -progress emits `out_time_us=...`; map it onto the same
            # 0.30→0.57 window the seek path uses so the bar stays monotonic
            if raw.startswith(b"out_time_us="):
                try:
                    us = int(raw.split(b"=", 1)[1].strip())
                except ValueError:
                    continue
                if duration > 0 and progress_cb:
                    frac = max(0.0, min(1.0, us / 1e6 / duration))
                    progress_cb(0.30 + 0.27 * frac,
                                f"单遍抽帧中… {frac * 100:.0f}%（解码线程 {max(1, threads)}）")
            if should_cancel and should_cancel():
                cancelled = True
                proc.terminate()
                raise PipelineCancelled
        rc = proc.wait(timeout=60)
    except PipelineCancelled:
        proc.kill()
        raise
    except subprocess.TimeoutExpired:
        proc.kill()
        return None
    finally:
        try:
            if proc.stderr:
                proc.stderr.close()
            if proc.stdout:
                proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass
        # partial output must never survive as "frames"
        if cancelled or rc != 0:
            for stale in frames_dir.glob("o*.jpg"):
                try:
                    stale.unlink()
                except OSError:
                    pass
    if rc != 0:
        if progress_cb:
            tail = b"".join(err_tail).decode(errors="replace")[-300:]
            progress_cb(0.30, f"单遍抽帧失败，回退逐帧 seek（ffmpeg: {tail or '无输出'}）")
        return None
    produced = sorted(frames_dir.glob("o*.jpg"))
    if len(produced) != len(ks):
        for stale in produced:
            try:
                stale.unlink()
            except OSError:
                pass
        if progress_cb:
            progress_cb(0.30, f"单遍抽帧产出 {len(produced)}/{len(ks)} 帧，回退逐帧 seek")
        return None
    # ordinal -> sample index: select emits the listed frames in decode order,
    # so produced[j] is ks[j]; rename to the f<sample_index> naming the OCR
    # step maps timestamps with
    out: list[Path] = []
    for j, frame in enumerate(produced):
        target = frames_dir / f"f{pairs[ks[j]]:06d}.jpg"
        frame.replace(target)
        out.append(target)
    if progress_cb:
        progress_cb(0.57, f"抽取 {len(out)} 帧（单遍解码 · "
                          f"{int(_time_module.monotonic() - started)}s）")
    return out


def extract_frames(media_path: Path, workdir: Path,
                   interval: float = SAMPLE_INTERVAL,
                   progress_cb: Callable[[float, str], None] | None = None,
                   should_cancel: Callable[[], bool] | None = None,
                   speech_spans: list[dict[str, Any]] | None = None,
                   band: tuple[float, float] | None = None,
                   sample_times: list[float] | None = None,
                   mode: str = "seek",
                   threads: int = 2) -> list[Path]:
    """Extract caption-band frames as jpgs, one ffmpeg seek per sample time.

    ``sample_times`` comes from plan_sample_times_v2 (scene-aware) when the
    caller already planned; when omitted the legacy ASR-guided sampler is
    used. One seek per sample: decode starts at the keyframe before the
    sample time and runs forward (~one GOP), instead of decoding the whole
    30fps stream in a single pass. On low-power ARM boxes this cuts a
    760s video's extraction from minutes to well under one minute.

    ``band`` is the auto-detected caption strip; without it the safe bottom
    strip is used.
    """
    frames_dir = workdir / "ocr_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    # Frames left over from an earlier run would both inflate the live count
    # (it looked stuck at "380 帧") and be OCR'd if this run failed early.
    for pattern in ("f*.jpg", "o*.jpg"):     # o*.jpg: unfinished single-pass run
        for stale in frames_dir.glob(pattern):
            try:
                stale.unlink()
            except OSError:
                pass
    if not sample_times:
        duration = probe_duration(media_path)
        sample_times = _fallback_sample_times(duration or 0.0, interval, speech_spans)
    expected = max(1, len(sample_times))
    # single-pass mode (default from config): one warm decoder, exact frames,
    # no per-seek GOP re-decode. None = unavailable/failed → seek fallback.
    if mode == "single_pass":
        frames = _extract_frames_single_pass(
            media_path, frames_dir, sample_times, band,
            progress_cb, should_cancel, threads)
        if frames is not None:
            return frames
    # Cap the strip at 1600px wide and never upscale: the crop already threw
    # away everything that is not the caption band, so the whole width budget
    # goes to the glyphs. At 960 (the old value) a 40px caption stroke arrived
    # 20px tall and thin strokes of CJK characters started dissolving;
    # force_original_aspect_ratio=decrease shrinks 1920 to 1600 and leaves a
    # 640p source alone, without an expression ffmpeg has to parse.
    import concurrent.futures as _futures

    vf = f"{_band_filter(band)},scale={FRAME_MAX_WIDTH}:{FRAME_MAX_WIDTH}" \
         f":force_original_aspect_ratio=decrease"

    def _grab(i: int) -> int:
        t = sample_times[i]
        out = frames_dir / f"f{i:06d}.jpg"
        try:
            r = subprocess.run(
                ["ffmpeg", "-y", "-ss", f"{t:.3f}", "-i", str(media_path),
                 "-frames:v", "1", "-vf", vf, "-q:v", "2",
                 "-threads", str(max(1, threads)), str(out)],
                capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            return -1
        return i if (r.returncode == 0 and out.exists()) else -1

    ok = 0
    grab_started = _time_module.monotonic()
    with _futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_grab, i) for i in range(expected)]
        for n_done, fut in enumerate(_futures.as_completed(futs), 1):
            if fut.result() >= 0:
                ok += 1
            if progress_cb:
                # 0.30 -> 0.57: scene scan ends at 0.30, so the bar moves
                # forward monotonically instead of jumping back to ~0.01.
                # The step gate in server.runlog_progress keeps this to a
                # handful of lines; the elapsed wait makes each surviving
                # line tell the whole story.
                waited = int(_time_module.monotonic() - grab_started)
                progress_cb(0.30 + 0.27 * n_done / expected,
                            f"抽帧中… 已提取 {ok}/{expected} 帧 · 已等待 {waited}s")
            # a cancel here must stop the ~760 queued seeks, not just the OCR step
            if should_cancel and should_cancel():
                for f in futs:
                    f.cancel()
                raise PipelineCancelled
    if progress_cb:
        progress_cb(0.57, f"抽取 {ok} 帧")
    if expected and ok == 0:
        raise RuntimeError("抽帧失败（所有采样点均未产出帧）")
    # filename carries the sample index → plan_sample_times[i] is its true
    # timestamp; the OCR step maps f<i> back to the plan so a missing seek
    # can't shift anyone's timestamps
    return sorted(frames_dir.glob("f*.jpg"))


_THINK_TAG_RE = re.compile(r"</?think[^>]*>", re.I)

# Whole lines a vision model sometimes emits instead of on-screen text.  They
# are the model talking about the frame, or a channel/event label, never
# dialogue.  Dropping them before flattening avoids feeding junk cues into
# fusion (live TED run: "plaintext", "</think:...>-empty-", "图中没有字幕",
# "TEDx Northwestern").
_META_OCR_LINE_RES = [
    re.compile(r"^```.*$"),
    re.compile(r"^(?:plaintext|text|output)\s*[:：]?\s*$", re.I),
    re.compile(r"^[-–—*_\s]*empty[-–—*_\s]*$", re.I),
    re.compile(r"^(?:图中)?(?:没有|无|未见)(?:任何)?字幕.*$"),
    re.compile(r"^(?:no|without)\s+(?:visible\s+)?(?:subtitles?|captions?)[.!]?$", re.I),
    # vision-model boilerplate that is not an image label but its own answer:
    # "空字符串" / "图中的字幕文字为空字符串。" were 17 of 20 cues on a live run
    re.compile(r"^空字符串[。.!！]?$"),
    re.compile(r"^.*(?:字幕|文字|文本|内容)(?:文字|文本|内容)?(?:均|都)?为?空字符串.*$"),
    re.compile(r"^.*(?:没有学会回答|无法回答这个问题|乐意为你提供帮助).*$"),
    # watermark without the space ("TEDxNorthwesternU" from a live run)
    re.compile(r"^tedx\s*[\w&.'-]+(?:\s+[\w&.'-]+){0,2}$", re.I),
]


def _is_meta_ocr_line(line: str) -> bool:
    s = line.strip()
    return bool(s) and any(p.match(s) for p in _META_OCR_LINE_RES)


def clean_ocr_text(s: str) -> str:
    """Vision models sometimes wrap the caption in JSON or labels; keep just the caption."""
    s = _THINK_TAG_RE.sub("", s or "").strip()
    if not s:
        return ""
    # {"subtitle": "..."} / {"text": "..."} wrappers
    m = re.search(r'\{\s*"?(?:subtitle|text|caption)"?\s*:\s*"((?:[^"\\]|\\.)*)"\s*\}', s, re.I)
    if m:
        s = m.group(1)
    else:
        # ```json fences, subtitle:/字幕: labels
        s = re.sub(r"^```[a-zA-Z]*\s*|```\s*$", "", s.strip(), flags=re.M | re.I).strip()
        m = re.search(r"^(?:subtitle|字幕|caption|text)\s*[:：]\s*(.+)$", s, re.S | re.I)
        if m:
            s = m.group(1).strip()
    s = re.sub(r"^(?:plaintext|text|output)\s*[:：]\s*", "", s, flags=re.I)
    # The prompt asks for one output line per on-screen line, so a bilingual
    # frame arrives as two lines.  Drop meta lines, then flatten: downstream
    # (cue merging, bilingual splitting) works on a single string; the words
    # and their order are what matter.
    lines = [ln.strip() for ln in re.split(r"\r?\n", s)]
    s = " ".join(ln for ln in lines if ln and not _is_meta_ocr_line(ln))
    return re.sub(r"[ \t]{2,}", " ", s).strip().strip('"').strip()


OCR_PROMPT = (
    "识别图中的字幕文字。\n"
    "· 按画面上的行逐行输出，一行对应一行，保留原始换行。\n"
    "· 只输出说话字幕：不要输出台标、账号名、频道号、水印、贴纸文字、"
    "按钮/界面文字和花字特效。\n"
    "· 只抄写，不翻译、不纠错、不改标点、不解释。\n"
    "· 图中没有字幕就输出空字符串。"
)


def ocr_frame(client: httpx.Client, prov: dict[str, Any], img_path: Path) -> str:
    b64 = base64.b64encode(img_path.read_bytes()).decode()
    r = client.post(
        f"{prov['base_url']}/chat/completions",
        headers={"Authorization": f"Bearer {prov['api_key']}"},
        json={
            "model": prov["model"],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": OCR_PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ]}],
            "max_tokens": 300,
            "temperature": 0,
        },
        timeout=httpx.Timeout(connect=15, read=90, write=30, pool=15),
    )
    if r.status_code != 200:
        raise RuntimeError(f"OCR API {r.status_code}: {r.text[:200]}")
    return clean_ocr_text(r.json()["choices"][0]["message"]["content"].strip())


def _norm(s: str) -> str:
    return re.sub(r"[\s。．.,，、!！?？;；:：'\"「」『』()（）\[\]]+", "", s)


def _join_caption(prev: str, nxt: str) -> str:
    """Concatenate two caption fragments of ONE sentence.

    Burned captions break mid-sentence ("...about mindset" / "that won't cost
    me much"), so the seam needs a space in Latin script. The old code glued
    them verbatim, and live transcripts carried the scar: "mindsetthat",
    "domotivation", "personlove", "jobyou'll". CJK needs no space.
    """
    left = prev.rstrip("。，,．.？！?!；;：:…")
    left = left.rstrip()
    right = nxt.lstrip()
    if not left:
        return right
    if not right:
        return left
    if (left[-1].isascii() and left[-1].isalnum()
            and right[0].isascii() and right[0].isalnum()):
        return f"{left} {right}"
    return left + right


def merge_cues(frame_texts: list[tuple[float, str]], interval: float,
               min_chars: int = 1,
               change_times: list[float] | None = None,
               max_span: float = MAX_CUE_SPAN) -> list[dict[str, Any]]:
    """Merge consecutive identical/overlapping captions into timed cues.

    frame_texts: [(t_seconds, text)] ordered by time. A caption that starts at
    frame k truly starts somewhere in (t_{k-1}, t_k]. With ``change_times``
    (real scene-change times from detect_caption_changes) the boundary snaps
    to the actual change near the frame; without them the half-interval
    approximation is used (start at t_k - interval/2, end at
    t_next_change + interval/2).

    Two guards learned from live data:
      * a join of two DIFFERENT captions is refused once the cue would pass
        ``max_span`` — otherwise a paragraph of consecutive lines fuses into
        one blob (observed: a 15.27 s cue whose text is a 6-word question);
      * each cue's start is clamped to the previous cue's end — the
        half-interval approximations overlapped every neighbouring pair by
        ~0.5 s, which the timeline validator then "fixed" by trimming or
        dropping real lines.
    """
    changes = sorted(set(change_times or []))

    def _snap_start(t: float) -> float:
        """Latest caption change within one frame-gap before the sample."""
        prev = None
        for c in changes:
            if c <= t + 1e-6:
                prev = c
            else:
                break
        if prev is not None and t - prev <= interval + 0.5:
            return max(0.0, prev)
        return max(0.0, t - interval / 2)

    def _snap_end(t: float) -> float:
        """First caption change after the last sighting."""
        for c in changes:
            if c > t:
                if c - t <= interval + 0.5:
                    return c
                break
        return t + interval

    cues: list[dict[str, Any]] = []

    def _push(text: str, start: float, end: float) -> None:
        """Append a cue, never letting it start before the previous one ends."""
        if cues:
            start = max(start, cues[-1]["end"])
        cues.append(_mk_cue(text, start, end))

    cur_text, cur_start, last_seen = None, None, None
    for t, text in frame_texts:
        text = text.strip()
        norm = _norm(text)
        if norm and cur_text is not None and (_norm(cur_text) == norm or norm in _norm(cur_text) or _norm(cur_text) in norm):
            # same or extended caption continues
            if len(norm) > len(_norm(cur_text)):
                cur_text = text  # OCR caught a fuller line (fade-in etc.)
            last_seen = t
            continue
        # caption switch: if the new caption starts where the old one ended
        # (a long sentence split across two frames), join instead of cut —
        # but never past max_span, or consecutive lines fuse into one blob
        if (norm and cur_text is not None and last_seen is not None
                and abs(t - last_seen) <= interval + 0.01
                and _is_continuation(cur_text, text)
                and (t + interval) - cur_start <= max_span):
            cur_text = _join_caption(cur_text, text)
            last_seen = t
            continue
        if cur_text is not None and _norm(cur_text):
            _push(cur_text, _snap_start(cur_start), _snap_end(last_seen))
        cur_text, cur_start, last_seen = (text if norm else None), t, t
    if cur_text is not None and _norm(cur_text):
        _push(cur_text, _snap_start(cur_start), _snap_end(last_seen))
    return [c for c in cues if len(_norm(c["text"])) >= min_chars]


def _mk_cue(text: str, start: float, end: float) -> dict[str, Any]:
    """One timed cue; guarantees start < end after boundary snapping."""
    if end <= start:
        end = start + 0.2
    return {"start": start, "end": end, "text": text, "lang": detect_lang(text)}


def merge_fragments(cues: list[dict[str, Any]], min_len: int = 14,
                    max_span: float = MAX_CUE_SPAN) -> list[dict[str, Any]]:
    """Post-merge: short cues (fragments left by frame sampling, e.g. 'quick',
    'm on a Friday') are absorbed into the neighbor they continue."""
    if not cues:
        return cues
    out: list[dict[str, Any]] = [dict(cues[0])]
    for c in cues[1:]:
        prev = out[-1]
        prev_n = _norm(prev["text"])
        cur_n = _norm(c["text"])
        gap = c["start"] - prev["end"]
        # either side is short, they are temporally adjacent, and text continues
        if (gap <= 3.0 and (len(prev_n) <= min_len or len(cur_n) <= min_len)
                and _is_continuation(prev["text"], c["text"])
                and max(prev["end"], c["end"]) - prev["start"] <= max_span):
            prev["text"] = _join_caption(prev["text"], c["text"])
            prev["end"] = max(prev["end"], c["end"])
        else:
            out.append(dict(c))
    return out


def _is_continuation(prev: str, nxt: str) -> bool:
    """Heuristic: the next caption continues an unfinished sentence when the
    previous one lacks terminal punctuation and the next lacks a capital at
    an English sentence start / is short."""
    p = prev.strip()
    n = nxt.strip()
    if not p or not n:
        return False
    # unfinished prev: no ending punctuation
    if p[-1] in "。．.？！?!":
        return False
    # english: next starting lowercase suggests continuation
    if p[-1] in "，,、；;：:" :
        return True
    if n[0].isascii() and n[0].isalpha() and n[0].islower():
        return True
    # chinese: prev ending with connector words
    if p[-1] in "的和是在了把对跟与或":
        return True
    return False


def _median_gap(results: list[tuple[float, str]]) -> float:
    """Median spacing between sample times (for cue-boundary half-intervals)."""
    ts = [t for t, _ in results]
    if len(ts) < 2:
        return 0.0
    gaps = sorted(b - a for a, b in zip(ts, ts[1:]) if b > a)
    return gaps[len(gaps) // 2]


# ---- model talk that must never become a cue ------------------------------
# Vision models occasionally answer with a refusal or a remark about the task
# instead of the caption. Live examples from one 196 s farm vlog:
#   "很抱歉，你提供的字幕内容来自受版权保护的视频/影视材料，我不能为你转录…"
#   "…图中的文字均不属于说话字幕（左侧竖排为装饰文字…），按照要求应输出空字符串。"
# Both are the model talking, never on-screen text, and they poisoned the cue
# track (39 cues, 2 of them junk). Matched after clean_ocr_text, dropped and
# counted instead of fused.
_REFUSAL_PATTERNS = [
    re.compile(r"(很|实在)?抱歉[^。]{0,60}(不能|无法)"),
    re.compile(r"(不能|无法|不便)(为你)?(转录|提取|输出|提供)[^。]{0,20}(字幕|文字|内容)"),
    re.compile(r"受版权保护的(视频|影视|材料|内容)"),
    re.compile(r"作为(一个)?\s*(AI|人工智能|语言模型)"),
    re.compile(r"按照要求应输出空字符串"),
    re.compile(r"图中的文字(均)?不属于"),
    re.compile(r"不属于(说话)?字幕"),
    # model/tool wrappers and "no caption" meta answers
    re.compile(r"^\s*(?:plaintext|text|output)\s*$", re.I),
    re.compile(r"^\s*[-–—*_\s]*empty[-–—*_\s]*$", re.I),
    re.compile(r"(?:图中)?(?:没有|无|未见)(?:任何)?字幕"),
    re.compile(r"空字符串"),
    re.compile(r"(?:没有学会回答|无法回答这个问题|乐意为你提供帮助)"),
    re.compile(r"^tedx\s*\w+(?:\s+\w+){0,3}\s*$", re.I),
    re.compile(r"(i'm sorry|i am sorry|i cannot|i can't)[^.]{0,40}(assist|help|transcribe|provide)",
               re.I),
]


def is_model_refusal(text: str) -> bool:
    """True when a vision reply is the model itself, not the caption."""
    s = (text or "").strip()
    if not s:
        return False
    return any(p.search(s) for p in _REFUSAL_PATTERNS)


def _probe_sample_times(duration: float, speech_spans: list[dict[str, Any]] | None,
                        samples: int = 6) -> list[float]:
    """A handful of spoke-aligned timestamps spread across the video."""
    mids = sorted({
        round((float(s.get("start") or 0.0) + float(s.get("end") or 0.0)) / 2, 2)
        for s in (speech_spans or [])
        if float(s.get("end") or 0.0) > float(s.get("start") or 0.0)
    })
    if mids:
        if len(mids) <= samples:
            return mids
        last = len(mids) - 1
        return [mids[round(i * last / (samples - 1))] for i in range(samples)]
    return [duration * (i + 0.5) / samples for i in range(samples)]


def _looks_like_caption(text: str) -> bool:
    s = clean_ocr_text(text)
    if not s or is_model_refusal(s):
        return False
    letters = len(re.findall(r"[A-Za-z一-鿿]", s))
    return len(s) >= 4 and letters >= 3


def probe_burned_in_subtitles(
    media_path: Path,
    course_dir: Path,
    cfg: dict[str, Any],
    speech_spans: list[dict[str, Any]] | None = None,
    samples: int = 6,
    should_cancel: Callable[[], bool] | None = None,
) -> bool:
    """Cheaply decide whether the picture carries burned-in captions.

    Six ASR-aligned frames are enough to tell a captioned video (text on most
    probes) from a clean one (none, or only a title/watermark).  A false
    negative costs a little caption coverage; a false positive only falls
    back to the old full OCR run.  Two separate frames must read as caption
    text, so a single title card cannot trigger the expensive channel.
    """
    prov = _vision_provider(cfg)
    if not prov.get("base_url") or not prov.get("model"):
        return False
    duration = probe_duration(media_path)
    if not duration or duration <= 1:
        return False
    band = detect_caption_band(media_path, duration)
    times = _probe_sample_times(duration, speech_spans, samples)
    frames_dir = course_dir / "ocr_frames"
    try:
        frames = extract_frames(
            media_path, course_dir, band=band, sample_times=times,
            mode="seek", threads=2, should_cancel=should_cancel,
        )
        if not frames:
            return False
        hits = 0
        with httpx.Client() as client:
            for frame in frames:
                if should_cancel and should_cancel():
                    raise PipelineCancelled
                try:
                    text = ocr_frame(client, prov, frame)
                except Exception:  # noqa: BLE001 — one bad probe is not a verdict
                    continue
                if _looks_like_caption(text):
                    hits += 1
        return hits >= 2
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)


def extract_ocr_subtitles(
    media_path: Path,
    course_dir: Path,
    cfg: dict[str, Any],
    progress_cb: Callable[[float, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    workers: int = 6,
    interval: float = SAMPLE_INTERVAL,
    speech_spans: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Full OCR subtitle channel. Returns [{start,end,text,lang,source='OCR'}].

    Sampling is scene-aware when ffmpeg scene detection succeeds (probe the
    midpoint of every caption-stable stretch plus one probe per spoken
    sentence, capped at ocr_max_frames); falls back to the ASR-guided grid
    otherwise. The frames directory is ALWAYS removed at the end — recognized
    text persists in the returned cues, so the jpgs are pure intermediates.
    """
    prov = _vision_provider(cfg)
    if not prov["base_url"] or not prov["model"]:
        return []
    frames_dir = course_dir / "ocr_frames"
    try:
        return _extract_ocr_subtitles_inner(
            media_path, course_dir, cfg, prov, frames_dir,
            progress_cb, should_cancel, workers, interval, speech_spans,
        )
    finally:
        shutil.rmtree(frames_dir, ignore_errors=True)


def _extract_ocr_subtitles_inner(
    media_path: Path,
    course_dir: Path,
    cfg: dict[str, Any],
    prov: dict[str, Any],
    frames_dir: Path,
    progress_cb: Callable[[float, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    workers: int = 6,
    interval: float = SAMPLE_INTERVAL,
    speech_spans: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    duration = probe_duration(media_path)
    # B5 result cache: the whole vision pass is keyed on media content +
    # provider/model/sampling params; a re-generate with unchanged settings
    # skips every vision call. The band is derived from the media itself, so
    # "auto" is a sufficient key — no need to pay for detection before the
    # lookup.
    cache_key = None
    if cfg.get("cache_enabled"):
        try:
            from pipeline import cache as cache_mod
            cache_key = cache_mod.make_key(media_path, {
                "kind": "ocr", "provider": prov.get("base_url", ""),
                "model": prov.get("model", ""),
                "band": "auto", "fallback": FALLBACK_CROP,
                "interval": interval,
                "threshold": float(cfg.get("ocr_scene_threshold") or 0.12),
            })
            hit = cache_mod.load("ocr", cache_key, duration=duration or 0.0)
            if hit is not None:
                if progress_cb:
                    progress_cb(1.0, f"OCR 缓存命中，{len(hit)} 条字幕")
                return [dict(c) for c in hit]
        except Exception:  # noqa: BLE001 — cache must never break OCR
            cache_key = None

    # locate the caption strip from the pixels; nothing to configure by hand
    band = detect_caption_band(media_path, duration or 0.0, progress_cb)
    if progress_cb:
        if band:
            progress_cb(0.03, "字幕区域已定位：裁切画面 "
                             f"{band[0] * 100:.0f}% 以下（检测到字幕行在 "
                             f"{band[0] * 100:.0f}%–{(band[0] + band[1]) * 100:.0f}%）")
        else:
            progress_cb(0.03, "未识别到稳定字幕带，回退画面底部 "
                             f"{FALLBACK_CROP * 100:.0f}%")

    # scene detection: caption-band changes in ONE ffmpeg pass
    scene_threshold = float(cfg.get("ocr_scene_threshold") or 0.12)
    max_frames = effective_frame_budget(duration or 0.0, cfg.get("ocr_max_frames"))
    min_change_gap = float(cfg.get("ocr_min_change_gap") or MIN_CHANGE_GAP)
    change_times: list[float] = []
    try:
        change_times = detect_caption_changes(
            media_path, course_dir, threshold=scene_threshold, band=band,
            progress_cb=progress_cb, should_cancel=should_cancel,
            duration=duration or 0.0)
    except PipelineCancelled:
        raise
    except Exception:  # noqa: BLE001 — scene detection is best-effort
        change_times = []
    sample_times = plan_sample_times_v2(
        duration or 0.0, interval, speech_spans, change_times,
        max_frames=max_frames, min_change_gap=min_change_gap)
    # 抽帧方式与线程数来自配置（DEFAULT_CONFIG 兜底为最快档，用户指定）
    _mode = (cfg.get("ocr_extract_mode") or "single_pass").strip()
    _threads = max(1, min(8, int(cfg.get("ocr_extract_threads") or 4)))
    frames = extract_frames(media_path, course_dir,
                            interval=interval, progress_cb=progress_cb,
                            should_cancel=should_cancel,
                            speech_spans=speech_spans,
                            band=band,
                            sample_times=sample_times,
                            mode=_mode,
                            threads=_threads)
    if not frames:
        return []

    results: list[tuple[float, str]] = []
    if should_cancel and should_cancel():
        return []

    # concurrent OCR: frames are independent; 6 workers cut wall time ~6x
    # vs serial while staying polite to the relay.
    import concurrent.futures as _futures

    def _ocr_one(entry: tuple[int, Path]) -> tuple[int, str]:
        i, frame = entry
        t = sample_times[i] if i < len(sample_times) else (i + 0.5) * interval
        # several OCR models selected: walk them in order
        if len([m for m in (cfg.get("vision_models") or []) if m]) > 1:
            from pipeline.lesson import ocr_with_failover
            for attempt in range(3):
                try:
                    return (i, ocr_with_failover(cfg, frame))
                except RuntimeError as exc:
                    if attempt == 2:
                        return (i, "")
                    _time_module.sleep(1.0)
                except Exception:
                    if attempt == 2:
                        return (i, "")
                    _time_module.sleep(1.0 * (attempt + 1))
        text = ""
        for attempt in range(3):
            try:
                with httpx.Client(timeout=httpx.Timeout(connect=15, read=90, write=30, pool=15)) as client:
                    text = ocr_frame(client, prov, frame)
                from pipeline.lesson import note_model_result
                note_model_result(prov.get("id", ""), prov.get("model", ""), True)
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    from pipeline.lesson import note_model_result
                    note_model_result(prov.get("id", ""), prov.get("model", ""), False, str(exc)[:160])
                    return (i, "")
                _time_module.sleep(1.0 * (attempt + 1))
        return (i, text)

    done_count = 0
    refusal_dropped = 0
    # filename carries the sample index (extract_frames skips failed seeks),
    # so timestamps stay aligned even when some frames are missing
    entries: list[tuple[int, Path]] = []
    for frame in frames:
        m = re.match(r"f(\d+)\.jpg$", frame.name)
        if m:
            entries.append((int(m.group(1)), frame))
    with _futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_ocr_one, e): e[0] for e in entries}
        for fut in _futures.as_completed(futures):
            i, text = fut.result()
            if text and is_model_refusal(text):
                refusal_dropped += 1
                text = ""            # model talk is not on-screen text
            t = sample_times[i] if i < len(sample_times) else (i + 0.5) * interval
            results.append((t, text))
            done_count += 1
            if progress_cb and done_count % 5 == 0:
                # 0.57 -> 0.90: continues straight after frame extraction
                progress_cb(0.57 + 0.33 * done_count / len(entries),
                            f"OCR 识别 {done_count}/{len(entries)} 帧…")
    if progress_cb and entries:
        progress_cb(0.9, f"OCR 完成 {len(entries)} 帧")
    results.sort(key=lambda x: x[0])

    # cue merging: with ASR-guided sampling the gaps between probes vary, so
    # merge on each pair's actual spacing instead of a fixed interval; real
    # scene-change times snap cue boundaries when available
    cues = merge_cues(results, _median_gap(results) or interval,
                      change_times=change_times or None)
    cues = merge_fragments(cues)
    for c in cues:
        c["source"] = OCR_PREFIX
    # T36: one API-call record for the course log detail (frame times, model)
    log_list = cfg.get("_call_log")
    if isinstance(log_list, list):
        log_list.append({
            "stage": "ocr", "model": prov.get("model", ""),
            "frames": len(entries), "cues": len(cues),
            "refusals": refusal_dropped,
            "band": list(band) if band else "fallback",
            "frame_times": [round(t, 1) for t in sample_times],
        })
    # B5: store the vision result in the cache (best-effort)
    if cache_key:
        try:
            from pipeline import cache as cache_mod
            cache_mod.store("ocr", cache_key, cues, duration=duration or 0.0,
                            provider=prov.get("base_url", ""),
                            model=prov.get("model", ""))
        except Exception:  # noqa: BLE001
            pass
    if progress_cb:
        note = f"（丢弃 {refusal_dropped} 条模型拒绝/元话语）" if refusal_dropped else ""
        progress_cb(0.95, f"OCR 提取 {len(cues)} 条字幕{note}")
    return cues
