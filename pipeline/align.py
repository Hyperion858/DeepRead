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
_SOURCE_WEIGHT = {"arbitrated": 4, "subtitle": 3, "embedded": 3, "caption": 3,
                  "OCR": 2, "asr": 1}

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

# Captions lead or trail the voice by a few hundred milliseconds; word spans
# are exact speech, so trim against them padded by this much on each side.
WORD_PAD = 0.35

# A single "word" longer than this is not speech evidence — it is the
# recogniser smearing seconds of garbled street noise into one token
# (observed live: "yeahik" spanning 2.07-6.80 s). Cap every word interval
# before it is trusted for trimming; the raw values stay in the segment.
WORD_MAX_DUR = 2.0

# A caption this deeply covered by one sentence's spoken words IS that
# utterance's caption even when the wording diverges (ASR mishearings on
# noisy street audio score well below SIM_FLOOR) — hand it to the arbiter.
RESCUE_COVERAGE = 0.6

# Tighten a sentence slot to its word coverage only when the unspoken
# interior is at least this wide — below that the span and its words agree
# closely enough that tightening just churns timestamps.
WORD_TIGHTEN_MIN = 1.5

# >= BLOB_MIN_CAPTIONS unclaimed, sentence-like captions fully buried inside
# one unpaired sentence's span (± BLOB_SPAN_TOL), with at least half of them
# barely covered by the sentence's own words, mean the recogniser garbled
# the whole utterance (street noise smeared into one token string) while the
# burned captions carry the real words. The sentence is rebuilt from the
# caption sequence in one arbiter call. A single buried caption is the
# rescue path's job instead.
BLOB_MIN_CAPTIONS = 2
BLOB_COVERAGE = 0.5
BLOB_SPAN_TOL = 1.0
BLOB_SANITY = 0.3


def _speech_of(seg: dict[str, Any]) -> list[tuple[float, float]]:
    """Fine-grained speech intervals of one ASR sentence.

    Word-level spans when the recogniser returned them — each capped at
    WORD_MAX_DUR (garble blobs are not evidence of continuous speech) and
    padded by WORD_PAD; otherwise the sentence span itself. Every caller
    must tolerate an empty result by falling back to the sentence span.
    """
    spans = seg.get("speech") or []
    out = []
    for ws, we in spans:
        ws, we = float(ws), float(we)
        if we <= ws:
            continue
        we = min(we, ws + WORD_MAX_DUR)
        out.append((max(0.0, ws - WORD_PAD), we + WORD_PAD))
    if not out:
        return [(float(seg["start"]), float(seg["end"]))]
    return out


def _covered(span: tuple[float, float],
             intervals: list[tuple[float, float]]) -> float:
    """Fraction of ``span`` covered by the union of ``intervals``."""
    start, end = span
    if end <= start:
        return 0.0
    total = 0.0
    cursor = start
    for ws, we in sorted(intervals):
        lo, hi = max(cursor, ws), min(end, we)
        if hi > lo:
            total += hi - lo
            cursor = hi
    return total / (end - start)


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


_TERMINAL_RE = re.compile(r"[.。?!…]\s*$")
_COMMA_END_RE = re.compile(r"[,，、;；:：]\s*$")


def _speech_gap(prev: dict[str, Any], nxt: dict[str, Any]) -> float:
    """Silence between the last speech interval of ``prev`` and the first of
    ``nxt``.  Falls back to the sentence spans when no word data exists."""
    prev_end = max((end for _start, end in _speech_of(prev)),
                   default=float(prev["end"]))
    next_start = min((start for start, _end in _speech_of(nxt)),
                     default=float(nxt["start"]))
    return max(0.0, next_start - prev_end)


def _word_count(text: str) -> int:
    """English words or CJK characters — a rough reading-length unit."""
    return len(re.findall(
        r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*|[一-鿿]", text))


def merge_asr_fragments(segments: list[dict[str, Any]],
                        max_dur: float = 8.0,
                        max_chars: int = 240) -> list[dict[str, Any]]:
    """Merge consecutive same-language ASR fragments into readable sentences.

    ASR fragments are often split at a comma ("Don in your opinion," /
    "how much money do you make?"), which must stay one reading unit.  A
    comma is therefore *not* a sentence end; a real terminal mark or a long
    silence is.  The duration/char budgets are reading-sized, not
    subtitle-sized — subtitle wrapping happens later (if at all).
    """
    merged: list[dict[str, Any]] = []
    buf: dict[str, Any] | None = None
    for seg in segments:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        if buf is None:
            buf = dict(seg)
            continue
        same_lang = buf["lang"] == seg["lang"]
        dur = seg["end"] - buf["start"]
        gap = _speech_gap(buf, seg)
        buf_words = _word_count(buf["text"])
        combined_words = buf_words + _word_count(text)
        buf_text = buf["text"].strip()
        comma_end = bool(_COMMA_END_RE.search(buf_text))
        # A comma-ended or very short fragment is a piece of a sentence, and
        # may be joined across a slightly longer window.  Two complete
        # 6+ word ASR sentences keep the original 8 s ceiling.
        fragment_like = comma_end or min(buf_words, _word_count(text)) <= 4
        dur_limit = max(max_dur, 12.0) if fragment_like else max_dur
        can_merge = (
            same_lang
            and dur <= dur_limit
            and len(buf["text"]) + len(text) <= max_chars
            and not _TERMINAL_RE.search(buf_text)
            and gap <= 0.9
        )
        if can_merge and comma_end:
            # A comma is a clause boundary: merge across a short breath, but
            # not across a pause that is really a turn/sentence boundary.
            can_merge = gap <= 0.6 and combined_words <= 40
        if can_merge:
            joiner = "" if buf["text"].endswith(("'", "-")) else " "
            if buf["lang"] == "zh":
                joiner = ""
            buf["text"] = buf["text"].rstrip() + joiner + text
            buf["end"] = seg["end"]
            # keep every word interval of both halves — the union is the
            # merged sentence's real speech evidence
            if buf.get("speech") or seg.get("speech"):
                buf["speech"] = sorted(
                    (buf.get("speech") or []) + (seg.get("speech") or []))
        else:
            merged.append(buf)
            buf = dict(seg)
    if buf:
        merged.append(buf)
    return merged


def split_long_segment(seg: dict[str, Any], max_chars: int = 220) -> list[dict[str, Any]]:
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
    # word intervals follow the piece that contains their midpoint — they are
    # real audio evidence and must not be stretched by a proportional split
    speech = [list(map(float, w)) for w in (seg.get("speech") or [])]
    for p in pieces:
        buf_text += (" " if buf_text and seg["lang"] == "en" else "") + p
        consumed += len(p)
        if len(buf_text) >= max_chars:
            sub_end = seg["start"] + dur * consumed / total
            piece = {**seg, "start": buf_start, "end": sub_end, "text": buf_text.strip()}
            own = [w for w in speech
                   if buf_start <= (w[0] + w[1]) / 2 < sub_end]
            if own:
                piece["speech"] = own
            else:
                piece.pop("speech", None)
            out.append(piece)
            buf_text, buf_start = "", sub_end
    if buf_text.strip():
        piece = {**seg, "start": buf_start, "end": seg["end"], "text": buf_text.strip()}
        own = [w for w in speech if (w[0] + w[1]) / 2 >= buf_start]
        if own:
            piece["speech"] = own
        else:
            piece.pop("speech", None)
        out.append(piece)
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
      2. every cue is a plausible sentence (4..200 raw chars; downloaded CC
         may be as short as one word);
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
        # authored CC lines can be very short ("Yes.", "No."); burned-in OCR
        # noise that short is what the lower bound protects against
        min_len = 1 if c.get("source") == "subtitle" else 4
        if not (min_len <= len(text) <= 200):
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
        # a sidecar Chinese track already supplied a translation; a bilingual
        # cue that carries its own second line wins over it
        out.append({**sub, "text": main,
                    "caption_translation": (secondary
                                            or str(sub.get("caption_translation") or "")),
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

    Time axis — every sentence keeps the span the recogniser gave it, with
    one exception: when the engine also returned word timestamps and the
    span far outruns them (a whole utterance block merged into one
    "sentence"), the slot shrinks to the word coverage. ASR is the only
    channel that hears where speech starts and stops, so a caption may
    never stretch or shrink it. The previous code let a cue's span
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
    did not segment: it is trimmed against every sentence's WORD-LEVEL speech
    intervals (falling back to the sentence span) and emitted only if a
    meaningful remainder survives. Coverage is never thrown away, and speech
    is never overwritten.

    blobs — when one unpaired sentence's span buries >= 2 unclaimed captions
    that its own words barely cover, the recogniser garbled the whole
    utterance (noise smeared into one token string). The sentence slot is
    then REPLACED by one rebuilt line per buried caption, timed by the
    captions, in a single arbiter call; on any failure the garbled slot
    stays and the captions fall back to hole-fill.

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

    # Blob candidates: an unpaired sentence whose whole span is buried under
    # >= BLOB_MIN_CAPTIONS unclaimed, sentence-like captions that its own
    # words do NOT cover. That shape is not a mishearing (rescue handles a
    # single buried caption) — it is the recogniser smearing seconds of
    # noise into one garbled token string ("Yeah yeahik yeah real quick
    # yeah") while the burned captions carry the real words. The whole
    # sentence is rebuilt from the caption sequence after the pairwise
    # arbiter pass; the buried cues are held back from rescue meanwhile.
    blob_cases: list[dict[str, Any]] = []
    blob_sents: set[int] = set()
    blob_cues: set[int] = set()
    for i, seg in enumerate(asr):
        if i in pairs or not seg.get("speech"):
            continue
        s_start, s_end = float(seg["start"]), float(seg["end"])
        buried: list[int] = []
        for j, cue in enumerate(cues):
            if j in used or _is_decorative(cue) or not _is_sentence_like(cue["text"]):
                continue
            c_start, c_end = float(cue["start"]), float(cue["end"])
            if c_start < s_start - BLOB_SPAN_TOL or c_end > s_end + BLOB_SPAN_TOL:
                continue
            buried.append(j)
        if len(buried) < BLOB_MIN_CAPTIONS:
            continue
        uncovered = [j for j in buried
                     if _covered((float(cues[j]["start"]), float(cues[j]["end"])),
                                 _speech_of(seg)) < BLOB_COVERAGE]
        if len(uncovered) * 2 < len(buried):    # at least half must be uncovered
            continue
        blob_cases.append({"i": i, "cues": buried})
        blob_sents.add(i)
        blob_cues.update(buried)

    # Rescue: a caption that sits deep inside one sentence's spoken words is
    # that utterance's caption even when the wording diverges below SIM_FLOOR
    # (a misheard "Yeah yeahik yeah real quick yeah" against a legible
    # "can I interview you one minute very quick"). The similarity matcher
    # will never pair those; the arbiter judges them instead.
    rescued: set[int] = set()
    for j, cue in enumerate(cues):
        if (j in used or j in blob_cues or _is_decorative(cue)
                or not _is_sentence_like(cue["text"])):
            continue
        c_start, c_end = float(cue["start"]), float(cue["end"])
        if c_end - c_start < 0.8:
            continue
        best_i, best_cov = None, RESCUE_COVERAGE
        for i, seg in enumerate(asr):
            if i in blob_sents:
                continue
            cov = _covered((c_start, c_end), _speech_of(seg))
            if cov > best_cov:
                best_i, best_cov = i, cov
        if best_i is None or best_i in rescued:
            continue
        rescued.add(best_i)
        used.add(j)
        seg = asr[best_i]
        ambiguous.append({
            "asr": seg["text"],
            "caption": cue["text"],
            "slot": results[best_i],
            "seg": {**seg, "caption_translation": cue.get("caption_translation", "")},
            "sub_text": cue["text"],
            "rescue": True,
        })

    # Tighten slots whose sentence span far outruns its own words. Tencent
    # merges a whole utterance block into one sentence: StartMs..EndMs covers
    # 11 s while the words occupy 3 s. The words are the recogniser's own
    # finest audio evidence; leaving the unspoken interior on the timeline
    # would fight the hole-fill captions in canonicalize_timeline (the
    # "contained caption trims its container" rule would then pop the whole
    # sentence). Only ever shrinks, and only when the saving is substantial.
    for i, seg in enumerate(asr):
        if not seg.get("speech"):
            continue
        spans = _speech_of(seg)             # capped + padded
        lo = max(float(seg["start"]), min(ws for ws, _we in spans))
        hi = min(float(seg["end"]), max(we for _ws, we in spans))
        if hi > lo and (float(seg["end"]) - float(seg["start"])) - (hi - lo) >= WORD_TIGHTEN_MIN:
            results[i]["start"], results[i]["end"] = max(0.0, lo), hi

    if ambiguous:
        _arbiter_resolve(ambiguous, results, cfg)

    if blob_cases:
        _apply_blob_rebuild(blob_cases, asr, cues, results, used, cfg)

    # A caption may only fill a hole INSIDE the speech region — a gap between
    # spoken sentences. Cards at 0:00 and after the last sentence have no
    # audio behind them, so they are not sentences, however legible they are.
    # The REGION stays sentence-span based (coarse): a sentence that began
    # before its first word must still admit captions for the speech the
    # recogniser entirely failed to transcribe. The TRIM below is where the
    # word-level precision applies.
    speech_start = min((s["start"] for s in asr), default=0.0)
    speech_end = max((s["end"] for s in asr), default=0.0)

    for i, cue in enumerate(cues):
        if i in used or _is_decorative(cue) or not _is_sentence_like(cue["text"]):
            continue
        start, end = float(cue["start"]), float(cue["end"])
        if start < speech_start - 2.0 or end > speech_end + 2.0:
            continue
        # trim against word-level speech, not the sentence span: a sentence
        # that spans 11 s while its words occupy 3 s must not swallow the
        # captions living in its silent interior
        for s in asr:
            for w_start, w_end in _speech_of(s):
                if w_end <= start or w_start >= end:
                    continue
                if w_start - start >= end - w_end:
                    end = w_start           # speech begins before the cue ends
                else:
                    start = w_end           # speech ends before the cue starts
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
        # word-level intervals did their job in fusion; they are 10x the size
        # of the sentence and mean nothing to the reader
        seg.pop("speech", None)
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


# Small chunks keep one huge prompt (and its JSON reply) within the model's
# completion budget.  A single 65-item call at max_tokens=4000 used to die on
# reasoning models and silently leave every ambiguity unresolved.
_ARBITER_CHUNK = 20
_ARBITER_MAX_TOKENS = 8000


def _arbiter_fallback(a: dict[str, Any]) -> str:
    """Deterministic verdict when the LLM cannot answer.

    The common failure is the tail of a sentence: ASR says
    "... and eat." while the caption says "... and eat healthily".  Prefer
    the side that is a plausible completion of the other; otherwise keep ASR
    (the timeline owner) rather than inventing text.
    """
    asr = str(a.get("asr") or "").strip()
    caption = str(a.get("caption") or "").strip()
    if not caption:
        return asr
    if not asr:
        return caption
    # A rescue entry means the caption sits deep inside the ASR sentence's
    # spoken words: the recogniser heard something, the caption says what was
    # actually said.  Without an LLM verdict, the caption is the better text.
    if a.get("rescue"):
        return caption
    an, cn = _norm(asr), _norm(caption)
    if an and cn.startswith(an) and len(cn) >= len(an) + 2:
        return caption
    if an and cn and an.startswith(cn):
        return asr
    if re.search(r"[A-Za-z]", asr) and re.search(r"[A-Za-z]", caption):
        a_words = re.findall(r"[a-z0-9']+", asr.lower())
        c_words = re.findall(r"[a-z0-9']+", caption.lower())
        if (len(c_words) > len(a_words)
                and all(w in c_words for w in a_words)
                and _similarity(asr, caption) >= 0.45):
            return caption
    return asr


def _apply_arbiter_text(a: dict[str, Any], text: str) -> None:
    slot = a["slot"]
    # base = the slot AS IT IS NOW (its span may have been tightened to word
    # coverage); never resurrect the original wide sentence span from a["seg"]
    base = {key: value for key, value in slot.items() if key != "speech"}
    slot.clear()
    slot.update({
        **base,
        "text": text,
        "source": "arbitrated",
        "uncertain": False,
        "caption_translation": a["seg"].get("caption_translation", ""),
    })


def _arbiter_resolve(ambiguous: list[dict[str, Any]], results: list[dict[str, Any]],
                     cfg: dict[str, Any] | None = None) -> None:
    """Merge ASR/caption for ambiguous sentences via chunked chat calls.

    Every item ends up resolved one way or another: a valid LLM verdict wins;
    a chunk that fails (empty reply, timeout, bad JSON) falls back to
    ``_arbiter_fallback``.  A failed call must never silently leave the
    pre-arbitration ASR text in place — that is how "eat healthily" was lost.
    """
    if not cfg or not ambiguous:
        return
    try:
        from pipeline.lesson import chat_with_failover, _extract_json
    except ImportError:
        return
    llm_count = 0
    fallback_count = 0
    for offset in range(0, len(ambiguous), _ARBITER_CHUNK):
        chunk = ambiguous[offset:offset + _ARBITER_CHUNK]
        verdicts: dict[int, str] = {}
        try:
            reply, _used = chat_with_failover(
                cfg, [{"role": "user", "content": _arbiter_prompt(chunk)}],
                max_tokens=_ARBITER_MAX_TOKENS, temperature=0)
            parsed = _extract_json(reply)
            if isinstance(parsed, list):
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    try:
                        k = int(item.get("id"))
                        text = str(item.get("text") or "").strip()
                    except (ValueError, TypeError):
                        continue
                    if text and 0 <= k < len(chunk):
                        verdicts[k] = text
        except Exception:  # noqa: BLE001 — fall back per item below
            verdicts = {}

        for k, a in enumerate(chunk):
            text = verdicts.get(k, "")
            # sanity: the arbiter shouldn't invent new content. Compare with
            # BOTH sides — rescue entries exist precisely because the ASR
            # text is a mishearing, so a correct verdict may share almost
            # nothing with it while matching the caption closely.
            if text and max(_similarity(text, a["asr"]),
                            _similarity(text, a["caption"])) >= 0.3:
                _apply_arbiter_text(a, text)
                llm_count += 1
                continue
            fallback = _arbiter_fallback(a)
            if fallback and fallback != str(a["asr"]).strip():
                _apply_arbiter_text(a, fallback)
                fallback_count += 1

    stats = (cfg or {}).get("_fuse_stats")
    if isinstance(stats, dict):
        stats["arbiter_total"] = len(ambiguous)
        stats["arbiter_llm"] = llm_count
        stats["arbiter_fallback"] = fallback_count


def _blob_prompt(cases: list[dict[str, Any]],
                 asr: list[dict[str, Any]],
                 cues: list[dict[str, Any]]) -> str:
    items = []
    for k, case in enumerate(cases):
        caps = ",\n      ".join(
            json.dumps(cues[j]["text"], ensure_ascii=False) for j in case["cues"])
        items.append(
            f'{{"id": {k}, "asr": {json.dumps(asr[case["i"]]["text"], ensure_ascii=False)}, '
            f'"captions": [{caps}]}}')
    return (
        "以下是同一段视频里的语音转写句子，在嘈杂环境下整句识别成了乱码。"
        "每句附带了画面烧录字幕（按出现顺序排列），字幕才是这句话的真实内容，"
        "可能对应几条连续的短句。请按字幕顺序逐条重建话语原文。\n"
        "规则：以字幕文本为准，只修复明显的识别噪声（错听、多写、漏写的词），"
        "不要编造字幕里没有的内容；输出的 texts 必须与 captions 一一对应、条数相同。\n"
        '输出严格 JSON 数组：[{"id": 0, "texts": ["...", ...]}, ...]，不要解释。\n\n'
        "[" + ",\n".join(items) + "]"
    )


def _apply_blob_rebuild(
    cases: list[dict[str, Any]],
    asr: list[dict[str, Any]],
    cues: list[dict[str, Any]],
    results: list[dict[str, Any]],
    used: set[int],
    cfg: dict[str, Any] | None = None,
) -> None:
    """Replace garbled ASR sentences with rebuilt lines from their buried
    captions (one chat call for all cases, best-effort).

    At call time ``results`` holds exactly one slot per ASR sentence
    (index == asr index). A case that passes sanity drops its slot and
    appends one arbitrated entry per buried caption, timed by the caption;
    the captions are marked used so hole-fill cannot duplicate them. A case
    that fails keeps the original slot and leaves its captions to hole-fill.
    """
    if not cfg:
        return
    try:
        from pipeline.lesson import chat_with_failover, _extract_json
    except ImportError:
        return
    prompt = _blob_prompt(cases, asr, cues)
    try:
        with httpx.Client(timeout=httpx.Timeout(connect=15, read=120, write=30, pool=15)) as client:
            reply, _used = chat_with_failover(cfg, [{"role": "user", "content": prompt}],
                                              max_tokens=4000, temperature=0)
    except Exception:  # noqa: BLE001 — rebuild is opportunistic
        return
    try:
        parsed = _extract_json(reply)
        if not isinstance(parsed, list):
            return
        by_id: dict[int, Any] = {}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            try:
                by_id[int(item.get("id"))] = item.get("texts")
            except (ValueError, TypeError):
                continue
        drop: set[int] = set()
        rebuilt_stats = 0
        for k, case in enumerate(cases):
            texts = by_id.get(k)
            if not isinstance(texts, list):
                continue
            lines = [str(t or "").strip() for t in texts]
            if len(lines) != len(case["cues"]) or any(not t for t in lines):
                continue
            # sanity: each rebuilt line must still be recognizably its caption
            if any(_similarity(t, cues[j]["text"]) < BLOB_SANITY
                   for t, j in zip(lines, case["cues"])):
                continue
            drop.add(case["i"])
            rebuilt_stats += 1
            for t, j in zip(lines, case["cues"]):
                cue = cues[j]
                used.add(j)
                results.append({
                    "start": float(cue["start"]), "end": float(cue["end"]),
                    "text": t,
                    "lang": cue.get("lang") or "en",
                    "source": "arbitrated",
                    "caption_translation": cue.get("caption_translation", ""),
                    "uncertain": False,
                })
        if drop:
            # drop the garbled slots; keep anything appended after the
            # per-sentence block (defensive — there is none today)
            results[:] = [r for idx, r in enumerate(results)
                          if idx >= len(asr) or idx not in drop]
        stats = (cfg or {}).get("_fuse_stats")
        if isinstance(stats, dict):
            stats["blob"] = rebuilt_stats
    except Exception:  # noqa: BLE001
        return
