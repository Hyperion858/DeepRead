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
import re
import shutil
import subprocess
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


def detect_caption_changes(
    media_path: Path,
    workdir: Path,
    threshold: float = SCENE_THRESHOLD,
    crop: float = 0.22,
    progress_cb: Callable[[float, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> list[float]:
    """Detect caption-band scene changes with ONE ffmpeg pass.

    Crops the bottom caption strip and asks ffmpeg's scene detector when it
    changes — each hit is a caption appearing/switching/leaving. This turns
    sampling from a blind fixed grid into "probe every stable stretch's
    midpoint": the same caption coverage with a fraction of the vision calls.

    Returns change times in seconds (sorted). Any failure (no ffmpeg, broken
    stream, user cancel) yields [] and the caller falls back to the legacy
    sampler — scene detection is an optimization, never a hard dependency.
    """
    crop = max(0.05, min(float(crop or 0.22), 0.5))
    vf = (f"crop=iw:ih*{crop:.3f}:0:ih*{1 - crop:.3f},scale=320:-2,"
          f"select='gt(scene,{max(0.01, min(threshold, 0.9)):.2f})',showinfo")
    try:
        r = subprocess.run(
            ["ffmpeg", "-i", str(media_path), "-vf", vf, "-f", "null", "-"],
            capture_output=True, timeout=1800,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    if should_cancel and should_cancel():
        raise PipelineCancelled
    # showinfo prints one line per selected frame: "... pts_time:12.345 ..."
    times: list[float] = []
    for m in re.finditer(r"pts_time:(\d+(?:\.\d+)?)", r.stderr.decode(errors="replace")):
        t = float(m.group(1))
        if t >= 0:
            times.append(t)
    return sorted(set(times))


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
    # over budget: keep every ASR anchor, fill the rest chronologically
    keep = set(asr_times)
    quota = max(0, max_frames - len(keep))
    fill = [t for t in probes if t not in keep][:quota]
    return sorted(keep | set(fill))[:max_frames]


def extract_frames(media_path: Path, workdir: Path,
                   interval: float = SAMPLE_INTERVAL,
                   progress_cb: Callable[[float, str], None] | None = None,
                   should_cancel: Callable[[], bool] | None = None,
                   speech_spans: list[dict[str, Any]] | None = None,
                   crop: float = 0.22,
                   sample_times: list[float] | None = None) -> list[Path]:
    """Extract bottom-crop frames as jpgs, one ffmpeg seek per sample time.

    ``sample_times`` comes from plan_sample_times_v2 (scene-aware) when the
    caller already planned; when omitted the legacy ASR-guided sampler is
    used. One seek per sample: decode starts at the keyframe before the
    sample time and runs forward (~one GOP), instead of decoding the whole
    30fps stream in a single pass. On low-power ARM boxes this cuts a
    760s video's extraction from minutes to well under one minute.
    """
    frames_dir = workdir / "ocr_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    # Frames left over from an earlier run would both inflate the live count
    # (it looked stuck at "380 帧") and be OCR'd if this run failed early.
    for stale in frames_dir.glob("f*.jpg"):
        try:
            stale.unlink()
        except OSError:
            pass
    if not sample_times:
        duration = probe_duration(media_path)
        sample_times = _fallback_sample_times(duration or 0.0, interval, speech_spans)
    expected = max(1, len(sample_times))
    # crop bottom 22% of the frame, full width — where douyin burns subtitles.
    import concurrent.futures as _futures

    crop = max(0.05, min(float(crop or 0.22), 0.5))
    vf = f"crop=iw:ih*{crop:.3f}:0:ih*{1 - crop:.3f},scale=960:-2"

    def _grab(i: int) -> int:
        t = sample_times[i]
        out = frames_dir / f"f{i:06d}.jpg"
        try:
            r = subprocess.run(
                ["ffmpeg", "-y", "-ss", f"{t:.3f}", "-i", str(media_path),
                 "-frames:v", "1", "-vf", vf, "-q:v", "4", str(out)],
                capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            return -1
        return i if (r.returncode == 0 and out.exists()) else -1

    ok = 0
    with _futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(_grab, i) for i in range(expected)]
        for n_done, fut in enumerate(_futures.as_completed(futs), 1):
            if fut.result() >= 0:
                ok += 1
            if progress_cb:
                progress_cb(0.01 + 0.26 * n_done / expected,
                            f"抽帧中… 已提取 {ok}/{expected} 帧")
            # a cancel here must stop the ~760 queued seeks, not just the OCR step
            if should_cancel and should_cancel():
                for f in futs:
                    f.cancel()
                raise PipelineCancelled
    if progress_cb:
        progress_cb(0.3, f"抽取 {ok} 帧")
    if expected and ok == 0:
        raise RuntimeError("抽帧失败（所有采样点均未产出帧）")
    # filename carries the sample index → plan_sample_times[i] is its true
    # timestamp; the OCR step maps f<i> back to the plan so a missing seek
    # can't shift anyone's timestamps
    return sorted(frames_dir.glob("f*.jpg"))


def clean_ocr_text(s: str) -> str:
    """Vision models sometimes wrap the caption in JSON or labels; keep just the caption."""
    s = (s or "").strip()
    if not s:
        return ""
    # {"subtitle": "..."} / {"text": "..."} wrappers
    m = re.search(r'\{\s*"?(?:subtitle|text|caption)"?\s*:\s*"((?:[^"\\]|\\.)*)"\s*\}', s, re.I)
    if m:
        s = m.group(1)
    else:
        # ```json fences, subtitle:/字幕: labels
        s = re.sub(r"^```(?:json)?\s*|```\s*$", "", s.strip(), flags=re.M | re.I).strip()
        m = re.search(r"^(?:subtitle|字幕|caption|text)\s*[:：]\s*(.+)$", s, re.S | re.I)
        if m:
            s = m.group(1).strip()
    return s.strip().strip('"').strip()


def ocr_frame(client: httpx.Client, prov: dict[str, Any], img_path: Path) -> str:
    b64 = base64.b64encode(img_path.read_bytes()).decode()
    r = client.post(
        f"{prov['base_url']}/chat/completions",
        headers={"Authorization": f"Bearer {prov['api_key']}"},
        json={
            "model": prov["model"],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "识别图中字幕文字。只输出字幕原文，没有字幕则输出空字符串，不要解释、不要标点修正。"},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ]}],
            "max_tokens": 200,
            "temperature": 0,
        },
        timeout=httpx.Timeout(connect=15, read=90, write=30, pool=15),
    )
    if r.status_code != 200:
        raise RuntimeError(f"OCR API {r.status_code}: {r.text[:200]}")
    return clean_ocr_text(r.json()["choices"][0]["message"]["content"].strip())


def _norm(s: str) -> str:
    return re.sub(r"[\s。．.,，、!！?？;；:：'\"「」『』()（）\[\]]+", "", s)


def merge_cues(frame_texts: list[tuple[float, str]], interval: float,
               min_chars: int = 1,
               change_times: list[float] | None = None) -> list[dict[str, Any]]:
    """Merge consecutive identical/overlapping captions into timed cues.

    frame_texts: [(t_seconds, text)] ordered by time. A caption that starts at
    frame k truly starts somewhere in (t_{k-1}, t_k]. With ``change_times``
    (real scene-change times from detect_caption_changes) the boundary snaps
    to the actual change near the frame; without them the half-interval
    approximation is used (start at t_k - interval/2, end at
    t_next_change + interval/2).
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
        # (a long sentence split across two frames), join instead of cut
        if (norm and cur_text is not None and last_seen is not None
                and abs(t - last_seen) <= interval + 0.01
                and _is_continuation(cur_text, text)):
            cur_text = cur_text.rstrip("。，,．.？！?!；;：:…") + text.lstrip()
            last_seen = t
            continue
        if cur_text is not None and _norm(cur_text):
            cues.append(_mk_cue(cur_text, _snap_start(cur_start), _snap_end(last_seen)))
        cur_text, cur_start, last_seen = (text if norm else None), t, t
    if cur_text is not None and _norm(cur_text):
        cues.append(_mk_cue(cur_text, _snap_start(cur_start), _snap_end(last_seen)))
    return [c for c in cues if len(_norm(c["text"])) >= min_chars]


def _mk_cue(text: str, start: float, end: float) -> dict[str, Any]:
    """One timed cue; guarantees start < end after boundary snapping."""
    if end <= start:
        end = start + 0.2
    return {"start": start, "end": end, "text": text, "lang": detect_lang(text)}


def merge_fragments(cues: list[dict[str, Any]], min_len: int = 14) -> list[dict[str, Any]]:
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
                and _is_continuation(prev["text"], c["text"])):
            prev["text"] = prev["text"].rstrip("。，,．.？！?!；;：:…") + c["text"].lstrip()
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
    crop = float(cfg.get("ocr_bottom_crop") or 0.22)
    # B5 result cache: the whole vision pass is keyed on media content +
    # provider/model/sampling params; a re-generate with unchanged settings
    # skips every vision call.
    cache_key = None
    if cfg.get("cache_enabled", True):
        try:
            from pipeline import cache as cache_mod
            cache_key = cache_mod.make_key(media_path, {
                "kind": "ocr", "provider": prov.get("base_url", ""),
                "model": prov.get("model", ""), "crop": crop,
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

    # scene detection: caption-band changes in ONE ffmpeg pass
    scene_threshold = float(cfg.get("ocr_scene_threshold") or 0.12)
    max_frames = max(10, int(cfg.get("ocr_max_frames") or MAX_FRAMES))
    min_change_gap = float(cfg.get("ocr_min_change_gap") or MIN_CHANGE_GAP)
    change_times: list[float] = []
    try:
        change_times = detect_caption_changes(
            media_path, course_dir, threshold=scene_threshold, crop=crop,
            progress_cb=progress_cb, should_cancel=should_cancel)
    except PipelineCancelled:
        raise
    except Exception:  # noqa: BLE001 — scene detection is best-effort
        change_times = []
    sample_times = plan_sample_times_v2(
        duration or 0.0, interval, speech_spans, change_times,
        max_frames=max_frames, min_change_gap=min_change_gap)
    frames = extract_frames(media_path, course_dir,
                            interval=interval, progress_cb=progress_cb,
                            should_cancel=should_cancel,
                            speech_spans=speech_spans,
                            crop=crop,
                            sample_times=sample_times)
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
            t = sample_times[i] if i < len(sample_times) else (i + 0.5) * interval
            results.append((t, text))
            done_count += 1
            if progress_cb and done_count % 5 == 0:
                progress_cb(0.3 + 0.6 * done_count / len(entries),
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
        progress_cb(0.95, f"OCR 提取 {len(cues)} 条字幕")
    return cues
