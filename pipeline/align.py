"""Fuse the ASR transcript with burned/embedded subtitle cues.

Dispatch by cue trust (``fuse``):
  L1 — a trusted embedded track (``embedded_trust``) IS the sentence
       timeline; ASR only fills holes;
  L2 — otherwise cues (OCR / untrusted embedded) provide the slot timeline
       and ASR sentences snap onto slots by time + text similarity, with an
       LLM arbiter for the genuinely ambiguous middle band;
  L3 — no usable cues: pure ASR, fragments already merged into sentences.

The output of every level goes through ``_finalize_results`` (lang re-derive,
dedupe, ``canonicalize_timeline``) so the A4 gate never sees raw fusion
residue.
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


def _source_weight(seg: dict[str, Any]) -> int:
    return _SOURCE_WEIGHT.get(str(seg.get("source", "")), 1)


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
            # distinct sentences overlapping. A fully-contained entry is a
            # decorative caption inside a real sentence (observed: a 1 s
            # "LOGO" frame inside a 30 s spoken sentence) -> drop it; the
            # container's span is the coverage that the gate measures.
            if cur["end"] <= prev["end"]:
                cur = None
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
    """Decide whether an embedded subtitle track may BE the sentence timeline (L1).

    Five checks, one-vote veto — any violation downgrades fusion to L2/L3
    where cues only anchor timing instead of carrying sentences:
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


def _fuse_l1_embedded(
    asr: list[dict[str, Any]],
    cues: list[dict[str, Any]],
    cfg: dict[str, Any] | None,
    media_dur: float,
) -> list[dict[str, Any]] | None:
    """L1: trusted embedded cues ARE the sentences; ASR only fills holes.

    Returns None when the cues leave more than half of the ASR sentences
    uncovered — the "trusted" track clearly doesn't match the speech, and
    the caller must fall through to L2 instead of shipping a Swiss cheese.
    """
    results: list[dict[str, Any]] = []
    for cue in cues:
        results.append({
            "start": cue["start"],
            "end": cue["end"],
            "text": cue["text"],
            "lang": cue.get("lang") or "en",
            "source": cue.get("source", "embedded"),
            "caption_translation": cue.get("caption_translation", ""),
            "uncertain": False,
        })
    # ASR 补洞: a spoken sentence with no overlap on any cue sits in a hole
    filled = 0
    for seg in asr:
        overlapped = any(
            min(seg["end"], r["end"]) - max(seg["start"], r["start"]) > 0
            for r in results
        )
        if not overlapped:
            filled += 1
            results.append({**seg, "source": "asr", "uncertain": False})
    if asr and filled > len(asr) * 0.5:
        return None                     # 补洞过半 → cues 与语音脱节，降 L2
    return results


def _fuse_l2_ocr(
    asr: list[dict[str, Any]],
    trunk: list[dict[str, Any]],
    cfg: dict[str, Any] | None,
    media_dur: float,
) -> list[dict[str, Any]]:
    """L2: cue sequence is the slot timeline; ASR sentences snap onto slots.

    Candidate slots for an ASR sentence: center within 1.5 s of the ASR
    center OR time overlap > 0.2 s; the best candidate by text similarity
    wins. Cheap text rules first (sim > 0.75 → trunk text; either side is a
    strict prefix of the other → the longer text is the true sentence);
    0.4 < sim <= 0.75 goes to the LLM arbiter; sim <= 0.4 is a weak match —
    the ASR sentence keeps its own text and timing (uncertain) and consumes
    NO slot, so decorative captions (sponsor cards, logos) can't eat real
    sentences. Matched slots always use trunk timing (the cue clock beats
    ASR's spread estimate) and are consumed so two sentences can't share one.
    """
    used: set[int] = set()
    results: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []

    for seg in asr:
        s_mid = (seg["start"] + seg["end"]) / 2
        best_i, best_sim, best_cue = None, 0.0, None
        for i, cue in enumerate(trunk):
            if i in used:
                continue
            c_mid = (cue["start"] + cue["end"]) / 2
            ov = min(seg["end"], cue["end"]) - max(seg["start"], cue["start"])
            if abs(s_mid - c_mid) > 1.5 and ov <= 0.2:
                continue
            sim = _similarity(seg["text"], cue["text"])
            if sim > best_sim:
                best_sim, best_i, best_cue = sim, i, cue
        if best_i is None or best_sim <= 0.4 or best_cue is None:
            # weak match: keep ASR's own text & timing — never swallow a slot
            results.append({**seg, "source": "asr", "uncertain": True})
            continue
        used.add(best_i)
        cue = best_cue
        asr_n, cue_n = _norm(seg["text"]), _norm(cue["text"])
        timing = {"start": cue["start"], "end": cue["end"]}
        src = cue.get("source", "OCR")
        if sim > 0.75:
            # strong agreement: caption text is human-authored, take it whole
            results.append({**seg, **timing, "text": cue["text"], "source": src,
                            "caption_translation": cue.get("caption_translation", ""),
                            "uncertain": False})
        elif asr_n and cue_n and asr_n.startswith(cue_n):
            # caption caught mid-fade / summarizes — ASR is the full sentence
            results.append({**seg, **timing, "text": seg["text"],
                            "source": "asr", "uncertain": False})
        elif cue_n and asr_n and cue_n.startswith(asr_n) and len(cue_n) > len(asr_n):
            # ASR missed the tail, the burned caption carries it
            results.append({**seg, **timing, "text": cue["text"], "source": src,
                            "caption_translation": cue.get("caption_translation", ""),
                            "uncertain": False})
        else:
            # genuinely ambiguous: hand it to the LLM arbiter (batched after
            # the loop); till then keep ASR text, flagged. NOTE: the arbiter
            # updates the result DICT OBJECT, not an index — `results` is
            # re-sorted later, which would invalidate append-time indices.
            slot = {**seg, **timing, "source": "asr", "uncertain": True}
            ambiguous.append({
                "asr": seg["text"],
                "caption": cue["text"],
                "slot": slot,
                "seg": {**seg, **timing},
                "sub_text": cue["text"],
            })
            results.append(slot)

    if ambiguous:
        _arbiter_resolve(ambiguous, results, cfg)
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
    media_dur: float = 0.0,
    embedded_trusted: bool | None = None,
) -> list[dict[str, Any]]:
    """Three-channel fusion, dispatched by how much the cue tracks can be
    trusted (each level falls through to the next when it can't deliver):

      L1 — embedded track passes ``embedded_trust``: cues ARE the sentences,
           ASR only fills the holes (> 50% holes → fall through);
      L2 — OCR/untrusted cues: cue sequence is the slot timeline, ASR snaps
           onto slots (see ``_fuse_l2_ocr``);
      L3 — no usable cues: pure ASR, fragments already merged.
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

    if embedded_trusted is None:
        embedded_trusted = embedded_trust(emb_cues, asr_count=len(asr),
                                          media_dur=media_dur)

    results: list[dict[str, Any]] | None = None
    if embedded_trusted and emb_cues:
        results = _fuse_l1_embedded(asr, emb_cues, cfg, media_dur)
    if results is None:
        trunk = ocr_cues or emb_cues
        if trunk:
            results = _fuse_l2_ocr(asr, trunk, cfg, media_dur)
        else:
            # L3: pure ASR — the transcript covers the whole audio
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
