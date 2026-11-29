"""B5 result cache for expensive pipeline channel calls (ASR / OCR).

Layout: data/cache/<kind>/<sha256>.json — one JSON entry per call, keyed on
the media bytes plus every parameter that changes the result (provider,
model, engine, sampling settings). A regenerate with unchanged inputs skips
the whole vision/ASR pass; changed settings (or changed media) simply miss.

Entries carry created_at / provider / model / duration for diagnostics; the
directory is LRU-trimmed to a global byte budget (oldest mtime first —
``load`` touches files so real usage, not creation order, drives eviction).
Every function is best-effort: any failure degrades to "no cache" and never
breaks the pipeline.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

# LRU budget across ALL cache kinds; eviction trims the oldest entries first
MAX_TOTAL_BYTES = 200 * 1024 * 1024

# resolved lazily relative to this file so tests can monkeypatch it
CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "cache"


def _kind_dir(kind: str) -> Path:
    return Path(CACHE_DIR) / kind


def _entry_path(kind: str, key: str) -> Path:
    return _kind_dir(kind) / f"{key}.json"


def make_key(media_path: Path, params: dict[str, Any] | None = None) -> str:
    """Stable cache key: sha256 over the media bytes + the call parameters
    (JSON, sort_keys, so dict order never changes the key)."""
    h = hashlib.sha256()
    with open(media_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    if params:
        h.update(json.dumps(params, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def load(kind: str, key: str, duration: float = 0.0) -> list[dict[str, Any]] | None:
    """Return the cached payload when present AND duration-compatible.

    The duration check (±0.5 s) is a cheap integrity guard: the key already
    hashes the media bytes, so a mismatch means the entry was written against
    a differently-probed media file — safer to miss than to reuse. A hit
    touches the file's mtime so the LRU eviction measures real usage.
    """
    p = _entry_path(kind, key)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — missing/corrupt entry = cache miss
        return None
    if not isinstance(data, dict) or not isinstance(data.get("payload"), list):
        return None
    try:
        if duration and abs(float(data.get("duration") or 0) - float(duration)) > 0.5:
            return None
    except (TypeError, ValueError):
        return None
    try:
        os.utime(p, None)
    except OSError:
        pass
    return data["payload"]


def store(kind: str, key: str, payload: list[dict[str, Any]],
          duration: float = 0.0, provider: str = "", model: str = "") -> None:
    """Write one entry atomically (tmp file + os.replace), then LRU-trim."""
    p = _entry_path(kind, key)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "created_at": time.time(),
            "provider": provider,
            "model": model,
            "duration": float(duration or 0.0),
            "payload": payload,
        }
        tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        _enforce_lru()
    except Exception:  # noqa: BLE001 — cache must never break the pipeline
        pass


def _enforce_lru(max_bytes: int = MAX_TOTAL_BYTES) -> None:
    """Trim the cache to ``max_bytes`` by deleting oldest-mtime entries first."""
    try:
        files = [p for p in Path(CACHE_DIR).rglob("*.json") if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total <= max_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files:
            if total <= max_bytes:
                break
            try:
                total -= p.stat().st_size
                p.unlink()
            except OSError:
                pass
    except OSError:
        pass


def clear() -> int:
    """Drop every cache entry (settings page / diagnostics). Returns the count."""
    n = 0
    try:
        for p in Path(CACHE_DIR).rglob("*.json"):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    except OSError:
        pass
    return n
