"""Subtitle channel: sidecar files downloaded next to the media, plus
embedded subtitle streams.

Preference order:

1. sidecar ``<stem>.<lang>.srt|vtt`` written by yt-dlp (B站 CC / YouTube
   captions), with the Chinese track attached as a free translation;
2. an embedded text subtitle stream (ffmpeg extraction).

Both return the same cue shape; ``source`` says which one produced the words.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from pipeline.transcribe import detect_lang

SIDECAR_EXTS = {".srt", ".vtt"}
_LANG_TAG = re.compile(r"^[a-z]{2,3}(?:[-_][a-z0-9]{2,8})*$", re.I)


def probe_subtitle_streams(media_path: Path) -> list[dict[str, Any]]:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-select_streams", "s",
         "-of", "json", str(media_path)],
        capture_output=True, timeout=60,
    )
    if r.returncode != 0:
        return []
    try:
        info = json.loads(r.stdout.decode())
    except ValueError:
        return []
    streams = []
    for st in info.get("streams", []):
        streams.append({
            "index": st.get("index"),
            "codec": st.get("codec_name"),
            "lang": (st.get("tags") or {}).get("language", ""),
        })
    return streams


def _norm_lang(tag: str) -> str:
    """Collapse a subtitle tag (en-US, zh-Hans, ai-zh, eng) to the language
    the study UI cares about. Unknown tags return ''."""
    tag = (tag or "").strip().lower().replace("_", "-")
    if not tag or not _LANG_TAG.match(tag):
        return ""
    parts = tag.split("-")
    if tag.startswith("zh") or "zh" in parts or tag in ("chi", "zho", "cmn"):
        return "zh"
    if tag.startswith("en") or "en" in parts or tag in ("eng",):
        return "en"
    return parts[0]


def _track_lang(cues: list[dict[str, Any]]) -> str:
    sample = " ".join(c["text"] for c in cues)[:2000]
    return detect_lang(sample) if sample.strip() else ""


def _translation_for(cue: dict[str, Any],
                     translation: list[dict[str, Any]]) -> str:
    """Best same-span Chinese cue, or ''.

    Only near-equal spans are accepted. A Chinese cue that covers two English
    cues has ~50% overlap with each; reusing its full sentence on both rows
    would show a wrong translation on the first half, so those rows are left
    for the translator instead.
    """
    start, end = cue["start"], cue["end"]
    dur = end - start
    if dur <= 0:
        return ""
    mid = (start + end) / 2
    best, best_ratio = "", 0.0
    for tr in translation:
        ts, te = tr["start"], tr["end"]
        if not (ts - 0.4 <= mid <= te + 0.4):
            continue
        overlap = min(end, te) - max(start, ts)
        if overlap <= 0:
            continue
        ratio = overlap / max(dur, te - ts)
        if ratio > best_ratio:
            best, best_ratio = tr["text"], ratio
    return best if best_ratio >= 0.6 else ""


def _attach_translations(main: list[dict[str, Any]],
                         translation: list[dict[str, Any]]) -> None:
    if not translation:
        return
    for cue in main:
        if cue.get("caption_translation"):
            continue
        text = _translation_for(cue, translation)
        if text:
            cue["caption_translation"] = text


def _sidecar_tracks(media_path: Path) -> dict[str, dict[str, Any]]:
    """Read every ``<stem>.<tag>.srt|vtt`` beside the media, grouped by lang."""
    parent = media_path.parent
    if not parent.is_dir():
        return {}
    stem = media_path.stem
    prefix = stem.lower() + "."
    tracks: dict[str, dict[str, Any]] = {}
    try:
        candidates = sorted(parent.iterdir())
    except OSError:
        return {}
    for path in candidates:
        if not path.is_file() or path.suffix.lower() not in SIDECAR_EXTS:
            continue
        name = path.name
        if not name.lower().startswith(prefix):
            continue
        tag = name[len(stem) + 1: -len(path.suffix)]
        try:
            cues = parse_srt(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        # 2 cues minimum; the character floor only rejects empty/annotation
        # files, and must stay low for Chinese (2 short lines can be < 20 chars)
        if len(cues) < 2 or sum(len(c["text"].strip()) for c in cues) < 8:
            continue
        lang = _norm_lang(tag) or _track_lang(cues)
        if not lang:
            continue
        prev = tracks.get(lang)
        # an .srt wins ties over a .vtt of the same track; otherwise keep the
        # richer file (yt-dlp can leave both behind after --convert-subs)
        rank = (len(cues), 1 if path.suffix.lower() == ".srt" else 0)
        if prev is None or rank > prev["rank"]:
            tracks[lang] = {"cues": cues, "rank": rank, "path": path}
    return tracks


def sidecar_cues(media_path: Path, main_lang: str = "en") -> list[dict[str, Any]]:
    """Cues from downloaded subtitle files, or [] when there is no usable
    ``main_lang`` track.

    A Chinese-only file is deliberately *not* promoted to the transcript: the
    course text must stay in the language the user is studying (English
    captions when available), and a Chinese line dropped into an English
    timeline would pollute fusion.  Such a file is still useful as a
    translation once a matching English track exists.
    """
    tracks = _sidecar_tracks(media_path)
    if main_lang not in tracks:
        return []
    main = [dict(c) for c in tracks[main_lang]["cues"]]
    other_lang = "zh" if main_lang != "zh" else "en"
    other = tracks.get(other_lang)
    if other:
        _attach_translations(main, other["cues"])
    for cue in main:
        cue["lang"] = main_lang
        cue["source"] = "subtitle"
        cue["subtitle_lang"] = main_lang
    return main


def display_cues(media_path: Path, main_lang: str = "en") -> list[dict[str, Any]]:
    """Bilingual cues for the player, timed by the video's own language.

    The English track drives the timeline (the video is English, and its cues
    are the spoken sentence boundaries); each English cue borrows the Chinese
    cue that overlaps it most.  When one Chinese block covers two English
    cues, both English cues carry that translation rather than being collapsed
    into a single Chinese-timed block.  A single-language download is returned
    as-is.
    """
    tracks = _sidecar_tracks(media_path)
    main = [dict(c) for c in (tracks.get(main_lang) or {}).get("cues", [])]
    other_lang = "zh" if main_lang != "zh" else "en"
    other = [dict(c) for c in (tracks.get(other_lang) or {}).get("cues", [])]
    if main:
        out: list[dict[str, Any]] = []
        for cue in main:
            start, end = cue["start"], cue["end"]
            dur = end - start
            text, best = "", 0.0
            for tr in other:
                overlap = min(end, tr["end"]) - max(start, tr["start"])
                if overlap <= 0 or dur <= 0:
                    continue
                cov = overlap / dur
                if cov > best:
                    text, best = tr["text"].strip(), cov
            out.append({
                "start": start, "end": end,
                "text": cue["text"].strip(),
                "translation": text if best >= 0.5 else "",
                "lang": main_lang,
            })
        return out
    return [{"start": c["start"], "end": c["end"], "text": c["text"],
             "translation": c.get("caption_translation", ""), "lang": main_lang}
            for c in other]


def extract_subtitle_channel(media_path: Path, course_dir: Path,
                             main_lang: str = "en") -> list[dict[str, Any]]:
    """Return [{start, end, text, lang, source}] or [] when absent.

    Sidecar files come first (no probing, no re-encoding).  Otherwise supports
    mp4 mov_text, mkv srt/ass/webvtt (ffmpeg converts to srt on extract for
    text codecs; image codecs like pgssub are skipped).
    """
    downloaded = sidecar_cues(media_path, main_lang=main_lang)
    if downloaded:
        return downloaded

    streams = probe_subtitle_streams(media_path)
    text_codecs = {"subrip", "srt", "mov_text", "webvtt", "ass", "ssa", "text"}
    stream = next((s for s in streams if s["codec"] in text_codecs), None)
    if stream is None:
        return []

    srt_path = course_dir / "embedded.srt"
    r = subprocess.run(
        ["ffmpeg", "-y", "-i", str(media_path), "-map", f"0:{stream['index']}",
         "-c:s", "srt", str(srt_path)],
        capture_output=True, timeout=300,
    )
    if r.returncode != 0 or not srt_path.exists():
        return []
    lines = parse_srt(srt_path.read_text(encoding="utf-8", errors="replace"))
    for ln in lines:
        ln["lang"] = ln.get("lang") or detect_lang(ln["text"])
        ln["source"] = "embedded"
    return lines


TS = re.compile(r"(\d+):(\d{2}):(\d{2})[,.](\d{3})")


def _ts_to_sec(ts: str) -> float:
    m = TS.match(ts.strip())
    if not m:
        return 0.0
    h, mi, s, ms = (int(g) for g in m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000


def parse_srt(content: str) -> list[dict[str, Any]]:
    """Parse SRT or VTT into lines; merge consecutive cues that share text continuation."""
    content = content.replace("WEBVTT", "")
    blocks = re.split(r"\n\s*\n", content)
    out: list[dict[str, Any]] = []
    for block in blocks:
        lines = [l for l in block.strip().splitlines() if l.strip()]
        if not lines:
            continue
        # drop ordinal line and anything before the timestamp line
        ts_line = next((l for l in lines if TS.search(l)), None)
        if ts_line is None:
            continue
        m = re.match(rf"\s*{TS.pattern}\s*-->\s*{TS.pattern}", ts_line)
        if not m:
            continue
        start = _ts_to_sec(m.group(0).split("-->")[0])
        end = _ts_to_sec(m.group(0).split("-->")[1])
        text_lines = lines[lines.index(ts_line) + 1:]
        # strip html-ish tags <i>, <c.xxx>, positioning inline tags
        text = re.sub(r"<[^>]+>", "", " ".join(text_lines)).strip()
        if text:
            out.append({"start": start, "end": end, "text": text, "lang": None})
    out.sort(key=lambda x: x["start"])
    return out
