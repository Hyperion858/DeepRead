"""Fuse the ASR transcript with burned/embedded subtitle cues.

One rule, stated once: **the audio owns the timeline, the captions own the
words.** ASR decides where each sentence starts and ends (only the audio
hears the pauses), so no caption may stretch, shrink or delete a sentence.
Captions — an authored embedded track or burned-in subtitles read by OCR —
decide the wording, but only where they demonstrably agree with the audio
(see ``_fuse_asr_anchored``); captions that no sentence claims may fill
holes in the audio, never overlap it.

The output goes through ``_finalize_results`` (lang re-derive, dedupe,
``canonicalize_timeline``) so the A4 gate never sees raw fusion residue.
"""
from __future__ import annotations

import json
import math
import re
from difflib import SequenceMatcher
from typing import Any

import httpx

from pipeline.transcribe import detect_lang


def _norm(text: str) -> str:
    """Lowercase, strip punctuation/whitespace — for fuzzy comparison."""
    return re.sub(r"[\s\W_]+", "", text.lower())


def _similarity(a: str, b: str) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


# fusion output authority, highest first (arbitrated = LLM-merged final text)
_SOURCE_WEIGHT = {"arbitrated": 4, "embedded": 3, "caption": 3, "OCR": 2, "asr": 1}

# A caption with no ASR sentence may fill a hole in the audio, but a hole
# that wide is a silence, not a missed line: past this the caption is an
# intertitle and stays out of the transcript.
HOLE_MAX_GAP = 15.0

# How far a caption may sit from the sentence it transcribes and still be
# that sentence. Burned subtitles lead or trail the voice as a matter of
# course — the line appears before it is spoken, or lingers after — so this
# has to be generous. The old matcher gated candidates on |Δmid| <= 1.5 s,
# which silently dropped every lagged caption: the sentence then kept the
# recogniser's wording and the cue was left to "fill a hole" instead.
LAG_WINDOW = 8.0

# Alignment scoring. A pair must beat "skip both sides", so MATCH_COST is the
# price of claiming a match; PROXIMITY_WEIGHT only breaks ties between equally
# similar candidates, and never enough to make a distant weak match win.
MATCH_COST = 0.18
PROXIMITY_WEIGHT = 0.12
SIM_WEIGHT = 0.85

# Below this the cue and the sentence are about different things; the cue
# stays unclaimed so it may still fill a genuine hole in the audio.
SIM_FLOOR = 0.4


def _source_weight(seg: dict[str, Any]) -> int:
    return _SOURCE_WEIGHT.get(str(seg.get("source", "")), 1)


def _is_sentence_like(text: str) -> bool:
    """A caption that carries speech rather than an overlay.

    Two Latin words or three CJK characters, punctuation ignored. Reads like
    a low bar, but burned captions on Douyin share the screen with channel
    handles, "点击关注" cards and OCR slogans, and those must not become
    sentences.
    """
    raw = (text or "").strip()
    if not raw:
        return False
    if any("\u4e00" <= ch <= "\u9fff" for ch in raw):
        return len(_norm(raw)) >= 3
    words = [w for w in re.split(r"\s+", raw) if w.strip(".,!?;:'\"")]
    return len(words) >= 2 and len(_norm(raw)) >= 6


def _is_decorative(seg: dict[str, Any]) -> bool:
    """Tiny AND brief — the shape of a logo / sponsor card, not an utterance."""
    try:
        dur = float(seg.get("end", 0)) - float(seg.get("start", 0))
    except (TypeError, ValueError):
        return True
    return not _is_sentence_like(str(seg.get("text") or "")) and dur < 1.5


def canonicalize_timeline(
    segments: list[dict[str, Any]], overlap_tol: float = 0.25
) -> list[dict[str, Any]]:
    """Force the fused timeline into its canonical form (last line of defense
    before the A4 gate; observed live failures: a borrowed caption end
    swallowing the next ASR sentence, and a 0:00 title/orphan caption
    duplicating the first spoken sentence).

    Steps:
      * drop non-finite / degenerate entries, clamp negative starts;
      * stable sort by (start, end);
      * overlaps > overlap_tol are resolved pairwise against the previous
        kept entry:
          - similar texts (> 0.6) = the SAME sentence reported by two
            channels -> keep the more authoritative one (source weight, then
            text length) and merge the covered span;
          - distinct sentences -> an entry fully contained in the previous
            one is a decorative caption (logo/title) inside a real sentence
            and is dropped (trimming the container would gut coverage);
            a partial overlap trims the boundary of the shorter-text entry
            (source weight as tie-break); an entry trimmed below 0.2 s of
            duration is dropped entirely.

    The result is guaranteed to pass the overlap part of ``validate_timeline``.
    """
    clean: list[dict[str, Any]] = []
    for seg in segments:
        try:
            start = float(seg.get("start", 0) or 0)
            end = float(seg.get("end", 0) or 0)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        start = max(start, 0.0)
        if end <= start:
            continue
        clean.append({**seg, "start": start, "end": end})
    clean.sort(key=lambda s: (s["start"], s["end"]))

    out: list[dict[str, Any]] = []
    for seg in clean:
        cur: dict[str, Any] | None = seg
        while cur is not None:
            if not out:
                out.append(cur)
                break
            prev = out[-1]
            if cur["start"] >= prev["end"] - overlap_tol:
                out.append(cur)
                break
            if _similarity(prev["text"], cur["text"]) > 0.6:
                # same sentence from two channels: keep the better one and
                # merge the covered span (keeps coverage, kills the dupe)
                prev_key = (_source_weight(prev), len(_norm(prev["text"])))
                cur_key = (_source_weight(cur), len(_norm(cur["text"])))
                better = cur if cur_key > prev_key else prev
                cur = {
                    **better,
                    "start": min(prev["start"], cur["start"]),
                    "end": max(prev["end"], cur["end"]),
                }
                out.pop()           # re-compare the merged entry vs the new tail
                continue
            # distinct sentences overlapping. A fully-contained entry is
            # dropped ONLY when it looks like a decorative overlay (logo,
            # sponsor card): tiny text, on screen for a moment. A real
            # sentence inside a longer container means the container is a
            # fused blob — the specific span is the trustworthy one, so the
            # container is trimmed back and the sentence keeps its place.
            # (Live regression: a 15 s caption blob swallowed four ASR
            # sentences, including the sentence the user was looking for.)
            if cur["end"] <= prev["end"]:
                if _is_decorative(cur):
                    cur = None
                    break
                trimmed = {**prev, "end": cur["start"]}
                if trimmed["end"] - trimmed["start"] < 0.2:
                    out.pop()       # container was decoration itself
                    continue        # re-compare cur against the new tail
                out[-1] = trimmed
                out.append(cur)
                break
            # partial overlap: trim the boundary of the shorter-text entry
            # (weight as tie-break) — keep the better/longer text
            prev_key = (len(_norm(prev["text"])), _source_weight(prev))
            cur_key = (len(_norm(cur["text"])), _source_weight(cur))
            if cur_key < prev_key:
                cur = {**cur, "start": prev["end"]}
                if cur["end"] - cur["start"] < 0.2:
                    cur = None       # fully swallowed -> drop
                else:
                    out.append(cur)
                    break
            else:
                trimmed = {**prev, "end": min(prev["end"], cur["start"])}
                if trimmed["end"] - trimmed["start"] < 0.2:
                    out.pop()        # prev fully swallowed -> compare vs out[-2]
                    continue
                out[-1] = trimmed
                out.append(cur)
                break
    return out


def merge_asr_fragments(segments: list[dict[str, Any]], max_dur: float = 8.0, max_chars: int = 200) -> list[dict[str, Any]]:
    """Merge consecutive same-language ASR fragments into readable sentences.

    Heuristics: break after terminal punctuation; otherwise pack until
    duration/char limits. Language switches always force a break.
    """
    merged: list[dict[str, Any]] = []
    buf: dict[str, Any] | None = None
    for seg in segments:
        text = seg["text"]
        if buf is None:
            buf = dict(seg)
            continue
        same_lang = buf["lang"] == seg["lang"]
        dur = seg["end"] - buf["start"]
        can_merge = (
            same_lang
            and dur <= max_dur
            and len(buf["text"]) + len(text) <= max_chars
            and not re.search(r"[.。?!?!，,]$", buf["text"].strip())
        )
        if can_merge:
            joiner = "" if buf["text"].endswith(("'", "-")) else " "
            if buf["lang"] == "zh":
                joiner = ""
            buf["text"] = buf["text"] + joiner + text
            buf["end"] = seg["end"]
        else:
            merged.append(buf)
            buf = dict(seg)
    if buf:
        merged.append(buf)
    return merged


def split_long_segment(seg: dict[str, Any], max_chars: int = 120) -> list[dict[str, Any]]:
    """Split very long segments (e.g. plain-text fallback covering minutes)
    into roughly even sub-segments so the reading pane stays usable."""
    text = seg["text"]
    if len(text) <= max_chars:
        return [seg]
    # split on sentence punctuation, then repack
    pieces = re.split(r"(?<=[.。?!?!])\s*", text)
    pieces = [p for p in pieces if p.strip()]
    out: list[dict[str, Any]] = []
    dur = seg["end"] - seg["start"]
    total = sum(len(p) for p in pieces) or 1
    t = seg["start"]
    buf_text = ""
    buf_start = t
    consumed = 0
    for p in pieces:
        buf_text += (" " if buf_text and seg["lang"] == "en" else "") + p
        consumed += len(p)
        if len(buf_text) >= max_chars:
            sub_end = seg["start"] + dur * consumed / total
            out.append({**seg, "start": buf_start, "end": sub_end, "text": buf_text.strip()})
            buf_text, buf_start = "", sub_end
    if buf_text.strip():
        out.append({**seg, "start": buf_start, "end": seg["end"], "text": buf_text.strip()})
    return out


def embedded_trust(
    cues: list[dict[str, Any]],
    asr_count: int = 0,
    media_dur: float = 0.0,
) -> bool:
    """Is this embedded track a real subtitle track, or just a few stray cues?

    Used for ONE decision now: whether the track is good enough to skip the
    OCR channel and save every vision call. It does not promote the track to
    "the sentence timeline" — the audio owns that, always.

    Five checks, one-vote veto — any violation means the track is not a
    faithful transcription of the speech:
      1. timestamps legal: finite, 0 <= start < end, starts ascending;
      2. every cue is a plausible sentence (4..200 raw chars);
      3. enough cues to cover the speech: >= max(3, 0.15 * asr sentence count);
      4. language consistent (>= 90% of cues share one language);
      5. time coverage >= 50% of the media (union of cue spans).
    """
    if not cues:
        return False
    prev_start = -1.0
    spans: list[tuple[float, float]] = []
    for c in cues:
        try:
            s = float(c.get("start", 0) or 0)
            e = float(c.get("end", 0) or 0)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(s) and math.isfinite(e)):
            return False
        if s < 0 or e <= s:
            return False
        if s < prev_start - 1e-6:      # a subtitle track is ordered
            return False
        prev_start = s
        spans.append((s, e))
        text = str(c.get("text") or "").strip()
        if not (4 <= len(text) <= 200):
            return False
    if len(cues) < max(3, int(asr_count * 0.15)):
        return False
    langs = [detect_lang(str(c.get("text") or "")) for c in cues
             if _norm(str(c.get("text") or ""))]
    if langs:
        best = max(langs.count(x) for x in set(langs))
        if best / len(langs) < 0.9:
            return False
    if media_dur and media_dur > 0:
        covered, prev_end = 0.0, 0.0
        for s, e in spans:             # spans are already start-ascending
            covered += max(0.0, e - max(s, prev_end))
            prev_end = max(prev_end, e)
        if covered / media_dur < 0.5:
            return False
    return True


def _prep_cues(cues: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize raw caption cues for fusion: split bilingual burned-in
    captions into (main, secondary); the secondary doubles as the free
    translation so the translate step can skip the LLM."""
    out: list[dict[str, Any]] = []
    for sub in cues or []:
        main, secondary = _split_bilingual(str(sub.get("text") or ""))
        if not _norm(main):
            continue
        out.append({**sub, "text": main, "caption_translation": secondary,
                    "lang": detect_lang(main)})
    return out


def _split_bilingual(text: str) -> tuple[str, str]:
    """Split a bilingual caption into (main_text, secondary_text).

    Douyin vlogs burn EN+ZH two-line subtitles; the two languages must be
    separated for study (main) and free translation (secondary). Runs of the
    same script are grouped; the dominant script is the main text, everything
    of the other script joins the secondary text. Either side may be empty.
    """
    runs: list[tuple[str, str]] = []   # (lang, text)
    cur_lang, cur = None, ""
    for ch in text:
        lang = "zh" if "一" <= ch <= "鿿" else ("en" if (ch.isascii() and ch.isalpha()) else None)
        if lang is None:            # punctuation/space stays with current run
            cur += ch
            continue
        if lang != cur_lang:
            if cur_lang and cur.strip():
                runs.append((cur_lang, cur))
            cur_lang, cur = lang, ""
        cur += ch
    if cur_lang and cur.strip():
        runs.append((cur_lang, cur))
    if not runs:
        return text.strip(), ""
    # dominant language = most text overall; keep ALL its runs in order
    # (English often gets split by the Chinese translation line)
    totals: dict[str, int] = {}
    for lang, run in runs:
        totals[lang] = totals.get(lang, 0) + len(run.strip())
    best_lang = max(totals, key=totals.get)
    main = " ".join(run.strip() for lang, run in runs if lang == best_lang)
    secondary = " ".join(run.strip() for lang, run in runs if lang != best_lang)
    return main, secondary


def _align_cues(
    asr: list[dict[str, Any]],
    cues: list[dict[str, Any]],
) -> tuple[dict[int, tuple[int, float]], float]:
    """Monotone global alignment of ASR sentences to caption cues.

    Both streams arrive in playback order, so a caption can only belong to a
    sentence at or after the sentence its predecessor belonged to. That single
    constraint is what makes this robust to captions that lead or trail the
    voice: the *order* is still right when the timestamps are not. A
    Needleman–Wunsch style DP over the similarity matrix enforces it, and lets
    either side skip freely — one row per sentence the captions missed, one
    column per cue that is a logo, a title card or simply not speech.

    The old code did the opposite: for each sentence it greedily took the most
    similar unused cue inside a ±1.5 s window. A caption 2 s out of step fell
    outside the window (dropped), and a cue that resembled two sentences was
    grabbed by whichever sentence came first (robbing the second).

    Returns ``{asr_index: (cue_index, similarity)}`` plus the median
    ``cue_mid - asr_mid`` of the matched pairs, i.e. the track's observed
    drift. 203 sentences x 41 cues is 8k cells, so this costs microseconds on
    the N1.
    """
    if not asr or not cues:
        return {}, 0.0

    n, m = len(asr), len(cues)
    mid = [(float(s["start"]) + float(s["end"])) / 2 for s in asr]
    cmid = [(float(c["start"]) + float(c["end"])) / 2 for c in cues]
    spans = [(float(s["start"]), float(s["end"])) for s in asr]
    cspans = [(float(c["start"]), float(c["end"])) for c in cues]

    # score(i, j) for the pairs geometry allows; everything else is -inf
    score: dict[tuple[int, int], tuple[float, float]] = {}
    for i in range(n):
        s_start, s_end = spans[i]
        for j in range(m):
            c_start, c_end = cspans[j]
            dt = cmid[j] - mid[i]
            overlaps = min(s_end, c_end) > max(s_start, c_start)
            if not overlaps and abs(dt) > LAG_WINDOW:
                continue                    # too far apart to be the same line
            sim = _similarity(asr[i]["text"], cues[j]["text"])
            if sim <= SIM_FLOOR:
                continue
            prox = max(0.0, 1.0 - abs(dt) / LAG_WINDOW)
            value = sim * SIM_WEIGHT + PROXIMITY_WEIGHT * prox - MATCH_COST
            if value > 0:                   # must beat skipping both sides
                score[(i, j)] = (value, sim)

    # dp[i][j] = best total score using the first i sentences and j cues
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            best = max(dp[i - 1][j], dp[i][j - 1])
            edge = score.get((i - 1, j - 1))
            if edge is not None:
                best = max(best, dp[i - 1][j - 1] + edge[0])
            dp[i][j] = best

    pairs: dict[int, tuple[int, float]] = {}
    i, j = n, m
    while i > 0 and j > 0:
        edge = score.get((i - 1, j - 1))
        if edge is not None and abs(dp[i][j] - (dp[i - 1][j - 1] + edge[0])) < 1e-9:
            pairs[i - 1] = (j - 1, edge[1])
            i, j = i - 1, j - 1
        elif dp[i - 1][j] >= dp[i][j - 1]:
            i -= 1
        else:
            j -= 1

    drift = sorted(cmid[j] - mid[i] for i, (j, _sim) in pairs.items())
    median_drift = drift[len(drift) // 2] if drift else 0.0
    return pairs, median_drift


def _fuse_asr_anchored(
    asr: list[dict[str, Any]],
    cues: list[dict[str, Any]],
    cfg: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """The one fusion path: the AUDIO owns the timeline, the CAPTIONS own the words.

    Time axis — every sentence keeps the span the recogniser gave it. ASR is
    the only channel that hears where speech starts and stops, so a caption
    may never stretch or shrink it. The previous code let a cue's span
    overwrite the ASR span; a 15.27 s caption blob then swallowed the four
    ASR sentences sitting inside it (they were dropped as "contained"), which
    is how a sentence the recogniser had transcribed perfectly — "I worked
    for the national union of students" — vanished from the transcript.

    Text — a caption overrides the recogniser only when the two are
    demonstrably about the same sentence:
      sim > 0.75        both agree            -> take the caption wording
      caption ⊃ asr     ASR stopped early     -> take the caption
      asr ⊃ caption     caption is cut off    -> keep the ASR
      0.4 < sim <= 0.75 genuinely ambiguous   -> LLM arbiter decides
      sim <= 0.4        different sentences   -> keep ASR, flag uncertain,
                                                 leave the cue unclaimed
    A burned-in caption is machine-read pixels, so it is only trusted as far
    as it agrees; an authored subtitle track earns the same test rather than
    a blanket promotion.

    holes — a caption no ASR sentence claims may fill audio the recogniser
    did not segment: it is trimmed against every ASR span and emitted only if
    a meaningful remainder survives. Coverage is never thrown away, and
    speech is never overwritten.

    Which cue belongs to which sentence is decided once, globally, by
    ``_align_cues`` — order-aware and tolerant of a track that runs ahead of
    or behind the audio. Matching used to be per-sentence and greedy inside a
    ±1.5 s window, which is exactly what lost the lagged captions.
    """
    results: list[dict[str, Any]] = []
    used: set[int] = set()
    ambiguous: list[dict[str, Any]] = []

    pairs, drift = _align_cues(asr, cues)
    if cfg is not None:
        # out-parameter for the caller's log line — not a config value
        cfg["_fuse_stats"] = {
            "sentences": len(asr),
            "cues": len(cues),
            "matched": len(pairs),
            "drift": round(drift, 2),
            "uncertain": 0,
        }

    for i, seg in enumerate(asr):
        slot = {**seg, "source": "asr", "uncertain": True}
        results.append(slot)
        hit = pairs.get(i)
        if hit is None:
            continue                    # no caption speaks about this line
        best_i, best_sim = hit
        used.add(best_i)
        cue = cues[best_i]
        asr_n, cue_n = _norm(seg["text"]), _norm(cue["text"])
        adopt = {
            "text": cue["text"],
            "source": cue.get("source", "OCR"),
            "uncertain": False,
            "caption_translation": cue.get("caption_translation", ""),
        }
        if best_sim > 0.75:
            slot.update(adopt)
        elif cue_n and asr_n and cue_n.startswith(asr_n) and len(cue_n) > len(asr_n):
            slot.update(adopt)          # recogniser stopped early, caption is whole
        elif asr_n and cue_n and asr_n.startswith(cue_n):
            slot["uncertain"] = False   # caption is cut off, the ASR is whole
        else:
            ambiguous.append({
                "asr": seg["text"],
                "caption": cue["text"],
                "slot": slot,
                "seg": {**seg, "caption_translation": cue.get("caption_translation", "")},
                "sub_text": cue["text"],
            })

    if ambiguous:
        _arbiter_resolve(ambiguous, results, cfg)

    offsets = [(s["start"], s["end"]) for s in asr]
    # A caption may only fill a hole INSIDE the speech region — a gap between
    # spoken sentences. Cards at 0:00 and after the last sentence have no
    # audio behind them, so they are not sentences, however legible they are.
    speech_start = min((s["start"] for s in asr), default=0.0)
    speech_end = max((s["end"] for s in asr), default=0.0)
    for i, cue in enumerate(cues):
        if i in used or _is_decorative(cue) or not _is_sentence_like(cue["text"]):
            continue
        start, end = float(cue["start"]), float(cue["end"])
        if start < speech_start - 2.0 or end > speech_end + 2.0:
            continue
        for s_start, s_end in offsets:
            if s_end <= start or s_start >= end:
                continue
            if s_start - start >= end - s_end:
                end = s_start           # speech begins before the cue ends
            else:
                start = s_end           # speech ends before the cue starts
        if end - start < 0.8 or end - start > HOLE_MAX_GAP:
            continue
        results.append({
            "start": start, "end": end, "text": cue["text"],
            "lang": cue.get("lang") or "en",
            "source": cue.get("source", "OCR"),
            "caption_translation": cue.get("caption_translation", ""),
            "uncertain": True,
        })
    stats = (cfg or {}).get("_fuse_stats")
    if isinstance(stats, dict):
        stats["uncertain"] = sum(1 for r in results if r.get("uncertain"))
    return results


def _finalize_results(
    results: list[dict[str, Any]],
    cfg: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Common tail for every fusion level: promote caption translations,
    re-derive language from the final text, dedupe identical time+text
    pairs, then canonicalize (sorted + overlaps resolved) so the A4 gate
    never sees raw fusion residue."""
    for seg in results:
        ct = seg.pop("caption_translation", "") or ""
        if ct and not seg.get("translation"):
            seg["translation"] = ct
        seg["lang"] = detect_lang(seg["text"])
    results.sort(key=lambda x: x["start"])
    # defensive dedupe: identical time+text pairs would render as doubled
    # subtitle lines; any residue from the best-effort merge paths is junk
    seen: set[tuple[float, float, str]] = set()
    deduped: list[dict[str, Any]] = []
    for seg in results:
        key = (round(seg["start"], 2), round(seg["end"], 2), _norm(seg["text"]))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(seg)
    return canonicalize_timeline(deduped)


def fuse(
    asr_segments: list[dict[str, Any]],
    embedded: list[dict[str, Any]] | None,
    ocr: list[dict[str, Any]] | None,
    cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Fuse the transcript with whatever caption track exists.

    There is exactly ONE path. The old three-level dispatch (trusted embedded
    → L1, OCR → L2, nothing → L3) made the caption track the sentence
    timeline in two of the three levels, and each level dropped text in its
    own way: L1 emitted every cue, L2 emitted one row per ASR segment and
    silently deleted the rest. One invariant is easy to hold and impossible
    to get asymmetrically wrong — the audio owns the timeline, the captions
    own the words (see ``_fuse_asr_anchored``).
    """
    # normalize + merge ASR fragments first
    asr = merge_asr_fragments(asr_segments or [])
    asr = [s for s in (split_long_segment(s) for s in asr) for s in s]

    emb_cues = _prep_cues(embedded)
    ocr_cues = _prep_cues(ocr)

    # caption-only path: no ASR at all, cues ARE the timeline (accurate times)
    if not asr:
        results = []
        for sub in (emb_cues or ocr_cues):
            if _norm(sub["text"]):
                results.append({
                    "start": sub["start"],
                    "end": sub["end"],
                    "text": sub["text"],
                    "lang": sub.get("lang") or "en",
                    "source": sub.get("source", "embedded"),
                    "caption_translation": sub.get("caption_translation", ""),
                    "uncertain": False,
                })
        return _finalize_results(results, cfg)

    # an authored subtitle track outranks machine-read pixels; the similarity
    # gate in the fusion decides per sentence whether it is believable
    cues = emb_cues or ocr_cues
    if cues:
        results = _fuse_asr_anchored(asr, cues, cfg)
    else:
        results = [{**s, "source": "asr", "uncertain": False} for s in asr]
    return _finalize_results(results, cfg)


def _arbiter_prompt(ambiguous: list[dict[str, Any]]) -> str:
    items = []
    for k, a in enumerate(ambiguous):
        items.append(f'{{"id": {k}, "asr": {json.dumps(a["asr"], ensure_ascii=False)}, '
                     f'"caption": {json.dumps(a["caption"], ensure_ascii=False)}}}')
    return (
        "以下是同一段视频里两路识别结果不一致的句子。asr 是语音转写（完整但同音词易错），"
        "caption 是画面烧录字幕（人工定稿但可能残缺/截断）。请逐条给出最可能的原始文本。\n"
        "规则：两者高度重合时合并出最通顺的原文；caption 是 asr 的截断时取 asr；"
        "asr 明显漏词时以 caption 为准补全；无法判断时取更完整、更符合语境的那个。\n"
        '输出严格 JSON 数组：[{"id": 0, "text": "..."}, ...]，不要解释。\n\n'
        "[" + ",\n".join(items) + "]"
    )


def _arbiter_resolve(ambiguous: list[dict[str, Any]], results: list[dict[str, Any]],
                     cfg: dict[str, Any] | None = None) -> None:
    """Merge ASR/caption for ambiguous sentences via one chat call (best-effort)."""
    if not cfg:
        return
    try:
        from pipeline.lesson import chat_with_failover, _extract_json
    except ImportError:
        return
    prompt = _arbiter_prompt(ambiguous)
    try:
        with httpx.Client(timeout=httpx.Timeout(connect=15, read=120, write=30, pool=15)) as client:
            reply, _used = chat_with_failover(cfg, [{"role": "user", "content": prompt}],
                                              max_tokens=4000, temperature=0)
    except Exception:  # noqa: BLE001 — arbiter is opportunistic; keep pre-arbitration text
        return
    try:
        parsed = _extract_json(reply)
        if not isinstance(parsed, list):
            return
        for item in parsed:
            try:
                k = int(item.get("id"))
                text = str(item.get("text") or "").strip()
            except (ValueError, TypeError, AttributeError):
                continue
            if not text or k < 0 or k >= len(ambiguous):
                continue
            a = ambiguous[k]
            merged = _similarity(text, a["asr"])
            if merged >= 0.3:   # sanity: the arbiter shouldn't invent new content
                slot = a["slot"]
                slot.clear()
                slot.update({
                    **a["seg"],
                    "text": text,
                    "source": "arbitrated",
                    "uncertain": False,
                })
    except Exception:  # noqa: BLE001
        return
