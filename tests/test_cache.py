"""T34 (B5) channel result cache — unit tests on synthetic data.

The cache directory is monkeypatched to a tmp dir; no ffmpeg, no network.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pipeline import cache as cache_mod


@pytest.fixture()
def cache_dir(tmp_path: Path, monkeypatch) -> Path:
    d = tmp_path / "cache"
    monkeypatch.setattr(cache_mod, "CACHE_DIR", d)
    return d


def _media(tmp_path: Path, content: bytes = b"fake video bytes") -> Path:
    p = tmp_path / "media.mp4"
    p.write_bytes(content)
    return p


SEGMENTS = [{"start": 0.0, "end": 2.0, "text": "hello", "lang": "en"}]


def test_make_key_is_content_and_param_sensitive(tmp_path: Path):
    m = _media(tmp_path)
    m2 = tmp_path / "media2.mp4"
    m2.write_bytes(b"different bytes")
    k1 = cache_mod.make_key(m, {"model": "m1"})
    k2 = cache_mod.make_key(m, {"model": "m1"})
    k3 = cache_mod.make_key(m, {"model": "m2"})
    k4 = cache_mod.make_key(m2, {"model": "m1"})
    k5 = cache_mod.make_key(m)                      # no params
    assert k1 == k2                                 # stable
    assert k1 != k3                                 # param-sensitive
    assert k1 != k4                                 # media-sensitive
    assert k1 != k5                                 # params change the key
    # dict key order must not matter (sort_keys)
    assert cache_mod.make_key(m, {"a": 1, "b": 2}) == cache_mod.make_key(m, {"b": 2, "a": 1})


def test_store_load_roundtrip(cache_dir: Path, tmp_path: Path):
    m = _media(tmp_path)
    key = cache_mod.make_key(m, {"kind": "ocr"})
    assert cache_mod.load("ocr", key, duration=10.0) is None   # miss before store
    cache_mod.store("ocr", key, SEGMENTS, duration=10.0, provider="http://x", model="v1")
    hit = cache_mod.load("ocr", key, duration=10.0)
    assert hit == SEGMENTS
    # entry carries diagnostics
    entry = json.loads((cache_dir / "ocr" / f"{key}.json").read_text(encoding="utf-8"))
    assert entry["provider"] == "http://x" and entry["model"] == "v1"
    assert abs(entry["duration"] - 10.0) < 1e-6
    assert "created_at" in entry


def test_load_rejects_duration_mismatch(cache_dir: Path, tmp_path: Path):
    m = _media(tmp_path)
    key = cache_mod.make_key(m, {})
    cache_mod.store("ocr", key, SEGMENTS, duration=10.0)
    assert cache_mod.load("ocr", key, duration=10.4) == SEGMENTS   # within ±0.5
    assert cache_mod.load("ocr", key, duration=11.0) is None       # outside
    assert cache_mod.load("ocr", key, duration=9.0) is None


def test_load_survives_corrupt_entry(cache_dir: Path, tmp_path: Path):
    m = _media(tmp_path)
    key = cache_mod.make_key(m, {})
    p = cache_dir / "ocr" / f"{key}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not json", encoding="utf-8")
    assert cache_mod.load("ocr", key) is None
    p.write_text(json.dumps({"payload": "not-a-list"}), encoding="utf-8")
    assert cache_mod.load("ocr", key) is None


def test_store_is_atomic_no_tmp_leftovers(cache_dir: Path, tmp_path: Path):
    m = _media(tmp_path)
    key = cache_mod.make_key(m, {})
    cache_mod.store("ocr", key, SEGMENTS)
    leftovers = list(cache_dir.rglob("*.tmp"))
    assert leftovers == []


def test_lru_evicts_oldest_first(cache_dir: Path, tmp_path: Path):
    keys = []
    for i in range(4):
        k = cache_mod.make_key(_media(tmp_path, f"bytes-{i}".encode()), {})
        cache_mod.store("asr", k, [{"start": 0.0, "end": 1.0, "text": f"s{i}"}])
        keys.append(k)
    # age them deterministically: keys[0] oldest … keys[3] newest
    now = time.time()
    for i, k in enumerate(keys):
        os.utime(cache_dir / "asr" / f"{k}.json", (now - 1000 + i, now - 1000 + i))
    total = sum(p.stat().st_size for p in (cache_dir / "asr").glob("*.json"))
    cache_mod._enforce_lru(max_bytes=total // 2)     # evict ~half
    surviving = {p.stem for p in (cache_dir / "asr").glob("*.json")}
    assert keys[3] in surviving                      # newest survives
    assert keys[0] not in surviving                  # oldest evicted first


def test_clear_removes_everything(cache_dir: Path, tmp_path: Path):
    m = _media(tmp_path)
    cache_mod.store("asr", cache_mod.make_key(m, {"a": 1}), SEGMENTS)
    cache_mod.store("ocr", cache_mod.make_key(m, {"a": 2}), SEGMENTS)
    n = cache_mod.clear()
    assert n == 2
    assert list(cache_dir.rglob("*.json")) == []
    assert cache_mod.load("asr", cache_mod.make_key(m, {"a": 1})) is None


def test_cache_never_breaks_caller(cache_dir: Path, tmp_path: Path, monkeypatch):
    # a read-only cache dir must degrade to a silent miss / silent skip
    m = _media(tmp_path)
    key = cache_mod.make_key(m, {})
    (cache_dir / "ocr").mkdir(parents=True)
    (cache_dir / "ocr" / f"{key}.json").write_text("{}", encoding="utf-8")
    os.chmod(cache_dir / "ocr", 0o555)
    try:
        assert cache_mod.load("ocr", key) is None            # unreadable → miss
        cache_mod.store("ocr", key, SEGMENTS)                # unwritable → silent
    finally:
        os.chmod(cache_dir / "ocr", 0o755)
