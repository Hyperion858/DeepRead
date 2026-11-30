"""Per-course run logs with first-class run history.

Layout under ``data/courses/<cid>/``::

    runlog.jsonl                 active run
    runlog-<run_id>.jsonl        archived previous runs
    runs.json                    index: run_id, file, status, timestamps

A run id gives every run a stable identity to read, download and delete, and
avoids copying a file on every rotation. ``seq`` is the 1-based line number
inside a run; it is cached in memory and seeded once from the last line, so
appending never scans the whole file per entry.
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from pipeline.logging_core import _cap_detail, _now, redact

_SAFE_RUN = re.compile(r"^[A-Za-z0-9_.-]+$")


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            import time
            time.sleep(0.02 * (attempt + 1))


def _first_line(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.readline()
    except OSError:
        return ""


def _last_line(path: Path, block: int = 16 * 1024) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size == 0:
                return ""
            start = max(0, size - block)
            fh.seek(start)
            data = fh.read()
        lines = [ln for ln in data.split(b"\n") if ln]
        return lines[-1].decode("utf-8", "replace") if lines else ""
    except OSError:
        return ""


def _parse_line(line: str) -> dict[str, Any] | None:
    try:
        entry = json.loads(line)
    except Exception:
        return None
    return entry if isinstance(entry, dict) else None


def _count_lines(path: Path) -> int:
    try:
        with path.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


class RunLogStore:
    def __init__(self, courses_dir: Callable[[], Path], *, keep: int = 20) -> None:
        self._courses_dir = courses_dir
        self.keep = max(1, int(keep))
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._tail: dict[str, dict[str, Any]] = {}

    # ---------------------------------------------------------------- paths

    def _dir(self, cid: str) -> Path:
        return Path(self._courses_dir()) / cid

    def _active_path(self, cid: str) -> Path:
        return self._dir(cid) / "runlog.jsonl"

    def _index_path(self, cid: str) -> Path:
        return self._dir(cid) / "runs.json"

    def _archive_path(self, cid: str, run_id: str) -> Path:
        return self._dir(cid) / f"runlog-{run_id}.jsonl"

    def _lock(self, cid: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._locks.get(cid)
            if lock is None:
                lock = threading.RLock()
                self._locks[cid] = lock
            return lock

    # ---------------------------------------------------------------- index

    def _load_index(self, cid: str) -> list[dict[str, Any]]:
        data = _read_json(self._index_path(cid), {}) or {}
        runs = data.get("runs") if isinstance(data, dict) else data
        if not isinstance(runs, list):
            return []
        return [r for r in runs if isinstance(r, dict) and r.get("run_id")]

    def _save_index(self, cid: str, runs: list[dict[str, Any]]) -> None:
        # newest first, stable, de-duplicated by run_id
        seen: set[str] = set()
        clean: list[dict[str, Any]] = []
        for run in sorted(runs, key=lambda r: str(r.get("started_at", "")),
                          reverse=True):
            rid = str(run.get("run_id") or "")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            clean.append(run)
        _write_json(self._index_path(cid), {"runs": clean})

    def _index_entry(self, cid: str, run_id: str) -> dict[str, Any] | None:
        for run in self._load_index(cid):
            if run.get("run_id") == run_id:
                return run
        return None

    # ---------------------------------------------------------------- lifecycle

    def start(self, cid: str) -> str:
        """Archive the active run (if any) and begin a new one."""
        with self._lock(cid):
            self._archive_active(cid)
            run_id = (datetime.now().strftime("%Y%m%d%H%M%S")
                      + "-" + uuid.uuid4().hex[:6])
            index = self._load_index(cid)
            index.append({
                "run_id": run_id,
                "file": "runlog.jsonl",
                "status": "running",
                "started_at": _now(),
                "ended_at": "",
                "entries": 0,
            })
            self._save_index(cid, index)
            self._active[cid] = {"run_id": run_id, "seq": 0}
            self._tail.pop(cid, None)
            self._prune(cid, index)
            return run_id

    def _archive_active(self, cid: str) -> None:
        path = self._active_path(cid)
        if not path.exists():
            # A stale "running" index entry with no file was interrupted.
            index = self._load_index(cid)
            changed = False
            for run in index:
                if run.get("status") == "running":
                    run["status"] = "interrupted"
                    run["ended_at"] = run.get("ended_at") or _now()
                    changed = True
            if changed:
                self._save_index(cid, index)
            return
        try:
            if path.stat().st_size == 0:
                path.unlink(missing_ok=True)
                index = self._load_index(cid)
                changed = False
                for run in index:
                    if run.get("status") == "running":
                        run["status"] = "interrupted"
                        run["ended_at"] = run.get("ended_at") or _now()
                        changed = True
                if changed:
                    self._save_index(cid, index)
                return
        except OSError:
            return
        first = _parse_line(_first_line(path)) or {}
        last = _parse_line(_last_line(path)) or {}
        index = self._load_index(cid)
        run_id = str(first.get("run_id") or "")
        if not run_id:
            for run in index:
                if run.get("status") == "running":
                    run_id = str(run.get("run_id") or "")
                    break
        if not run_id:
            run_id = (datetime.now().strftime("%Y%m%d%H%M%S")
                      + "-" + uuid.uuid4().hex[:6])
        if not _SAFE_RUN.match(run_id):
            run_id = (datetime.now().strftime("%Y%m%d%H%M%S")
                      + "-" + uuid.uuid4().hex[:6])
        archive = self._archive_path(cid, run_id)
        if archive.exists():
            archive = self._dir(cid) / f"runlog-{run_id}-{uuid.uuid4().hex[:4]}.jsonl"
        try:
            os.replace(path, archive)
        except OSError:
            return
        entries = _count_lines(archive)
        found = False
        for run in index:
            if run.get("run_id") == run_id:
                run["file"] = archive.name
                run["entries"] = entries
                run["ended_at"] = run.get("ended_at") or last.get("ts") or _now()
                if run.get("status") == "running":
                    run["status"] = "interrupted"
                found = True
                break
        if not found:
            index.append({
                "run_id": run_id,
                "file": archive.name,
                "status": "interrupted",
                "started_at": first.get("ts") or _now(),
                "ended_at": last.get("ts") or _now(),
                "entries": entries,
            })
        self._save_index(cid, index)
        self._active.pop(cid, None)
        self._tail.pop(cid, None)

    def finish(self, cid: str, status: str = "ready") -> None:
        """Mark the active run finished; safe to call multiple times."""
        with self._lock(cid):
            # Startup's interrupted-course sweep calls set_stage() for every
            # stuck course; do not create an empty run just to mark it done.
            if (cid not in self._active and not self._active_path(cid).exists()
                    and not self._load_index(cid)):
                return
            state = self._ensure_active(cid)
            run_id = state["run_id"]
            index = self._load_index(cid)
            found = False
            for run in index:
                if run.get("run_id") == run_id:
                    run["status"] = status
                    run["ended_at"] = _now()
                    run["entries"] = max(int(run.get("entries") or 0),
                                         int(state.get("seq") or 0))
                    found = True
                    break
            if not found:
                index.append({
                    "run_id": run_id,
                    "file": "runlog.jsonl",
                    "status": status,
                    "started_at": _now(),
                    "ended_at": _now(),
                    "entries": int(state.get("seq") or 0),
                })
            self._save_index(cid, index)
            state["finished"] = True

    def _ensure_active(self, cid: str) -> dict[str, Any]:
        state = self._active.get(cid)
        if state is not None:
            return state
        index = self._load_index(cid)
        running = next((r for r in index if r.get("status") == "running"), None)
        path = self._active_path(cid)
        last = _parse_line(_last_line(path)) or {} if path.exists() else {}
        run_id = (str(last.get("run_id") or "")
                  or str((running or {}).get("run_id") or "")
                  or (datetime.now().strftime("%Y%m%d%H%M%S")
                      + "-" + uuid.uuid4().hex[:6]))
        seq = int(last.get("seq") or 0)
        state = {"run_id": run_id, "seq": seq}
        self._active[cid] = state
        existing = next((r for r in index if r.get("run_id") == run_id), None)
        if existing is None:
            index.append({
                "run_id": run_id,
                "file": "runlog.jsonl",
                "status": "running",
                "started_at": last.get("ts") or _now(),
                "ended_at": "",
                "entries": seq,
            })
            self._save_index(cid, index)
        elif existing.get("status") != "running":
            # A finished run is still the active file until the next start();
            # reading it must not resurrect "running".
            state["finished"] = True
        return state

    def current_run_id(self, cid: str) -> str:
        with self._lock(cid):
            return str(self._ensure_active(cid)["run_id"])

    # ---------------------------------------------------------------- append

    def append(self, cid: str, entry: dict[str, Any]) -> dict[str, Any] | None:
        """Append one entry, assigning ``seq``, ``run_id``, ``id`` and ``ts``."""
        try:
            with self._lock(cid):
                state = self._ensure_active(cid)
                state["seq"] = int(state.get("seq") or 0) + 1
                record = dict(entry)
                record["seq"] = state["seq"]
                record["run_id"] = state["run_id"]
                record.setdefault("id", uuid.uuid4().hex[:12])
                record.setdefault("ts", _now())
                record.setdefault("level", "info")
                if "message" in record:
                    record["message"] = redact(str(record["message"]))
                if "detail" in record:
                    record["detail"] = _cap_detail(record["detail"])
                line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
                path = self._active_path(cid)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                return record
        except Exception as exc:  # noqa: BLE001 — logging must never break the pipeline
            try:
                import sys
                sys.stderr.write(f"[deepread.runlog] append failed: {exc!r}\n")
            except Exception:
                pass
            return None

    # ---------------------------------------------------------------- read

    def _resolve_path(self, cid: str, run_id: str | None) -> tuple[Path, str]:
        if not run_id or run_id in ("current", "active"):
            return self._active_path(cid), self.current_run_id(cid)
        if not _SAFE_RUN.match(run_id):
            return self._active_path(cid), self.current_run_id(cid)
        run = self._index_entry(cid, run_id)
        if run and run.get("file"):
            name = str(run["file"])
            if _SAFE_RUN.match(name):
                return self._dir(cid) / name, run_id
        path = self._archive_path(cid, run_id)
        if path.exists():
            return path, run_id
        return self._active_path(cid), run_id

    def path_for(self, cid: str, run_id: str | None = None) -> tuple[Path, str]:
        """Public wrapper used by the download endpoint."""
        with self._lock(cid):
            return self._resolve_path(cid, run_id)

    def read(self, cid: str, run_id: str | None = None, after: int = 0,
             limit: int = 500) -> dict[str, Any]:
        path, resolved = self._resolve_path(cid, run_id)
        entries: list[dict[str, Any]] = []
        last_seq = int(after or 0)
        if path.exists():
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        entry = _parse_line(line)
                        if entry is None:
                            continue
                        seq = int(entry.get("seq") or 0)
                        if seq <= last_seq:
                            continue
                        entries.append(entry)
                        last_seq = max(last_seq, seq)
                        if len(entries) >= max(1, int(limit)):
                            break
            except OSError:
                pass
        if not entries:
            last_seq = int(after or 0)
        return {"entries": entries, "last_seq": last_seq, "run_id": resolved}

    def read_new(self, cid: str, after: int = 0, limit: int = 200) -> dict[str, Any]:
        """Incremental read for SSE: seek to the last known byte offset."""
        with self._lock(cid):
            state = self._ensure_active(cid)
            path = self._active_path(cid)
            run_id = str(state["run_id"])
            cache = self._tail.get(cid)
            use_cache = (cache is not None
                         and cache.get("run_id") == run_id
                         and int(cache.get("seq") or 0) == int(after or 0)
                         and path.exists())
            if not use_cache:
                result = self.read(cid, run_id, after=after, limit=limit)
                # If the initial read hit the limit, start the next seek at 0
                # and filter by seq; seeking to EOF would silently skip the
                # rest of the backlog.
                backlog = len(result.get("entries") or []) >= max(1, int(limit))
                self._tail[cid] = {
                    "run_id": run_id,
                    "seq": result["last_seq"],
                    "offset": 0 if backlog else (
                        path.stat().st_size if path.exists() else 0),
                }
                return result
            start = int(cache.get("offset") or 0)
            try:
                size = path.stat().st_size
            except OSError:
                return {"entries": [], "last_seq": after, "run_id": run_id}
            if start > size:  # rotated underneath us
                start = 0
            try:
                with path.open("rb") as fh:
                    fh.seek(start)
                    data = fh.read()
            except OSError:
                return {"entries": [], "last_seq": after, "run_id": run_id}
            line_end = data.rfind(b"\n")
            if line_end < 0:
                return {"entries": [], "last_seq": after, "run_id": run_id}
            complete = data[:line_end + 1]
            entries: list[dict[str, Any]] = []
            last_seq = int(after or 0)
            cursor = start
            for raw in complete.splitlines(keepends=True):
                cursor += len(raw)
                if not raw.strip():
                    continue
                entry = _parse_line(raw.decode("utf-8", "replace"))
                if entry is None:
                    continue
                seq = int(entry.get("seq") or 0)
                if seq <= last_seq:
                    continue
                entries.append(entry)
                last_seq = max(last_seq, seq)
                if len(entries) >= max(1, int(limit)):
                    break
            self._tail[cid] = {
                "run_id": run_id,
                "seq": last_seq,
                "offset": cursor if entries else start + len(complete),
            }
            return {"entries": entries, "last_seq": last_seq, "run_id": run_id}

    def list_runs(self, cid: str) -> list[dict[str, Any]]:
        with self._lock(cid):
            state = self._ensure_active(cid)
            index = self._load_index(cid)
            current = str(state["run_id"])
            for run in index:
                run["current"] = run.get("run_id") == current
                file = run.get("file") or ""
                path = self._dir(cid) / file if _SAFE_RUN.match(str(file)) else None
                try:
                    run["size"] = path.stat().st_size if path and path.exists() else 0
                except OSError:
                    run["size"] = 0
            return sorted(index, key=lambda r: str(r.get("started_at", "")),
                          reverse=True)

    # ---------------------------------------------------------------- retention

    def _prune(self, cid: str, index: list[dict[str, Any]]) -> None:
        """Keep the newest ``keep`` runs; never delete the active file."""
        active = self._active_path(cid)
        ordered = sorted(index, key=lambda r: str(r.get("started_at", "")),
                         reverse=True)
        keep_ids = {str(r.get("run_id")) for r in ordered[:self.keep]}
        changed = False
        for run in ordered[self.keep:]:
            name = str(run.get("file") or "")
            path = self._dir(cid) / name if _SAFE_RUN.match(name) else None
            if path and path.exists() and path != active:
                try:
                    path.unlink()
                except OSError:
                    pass
            changed = True
        if changed:
            kept = [r for r in index if str(r.get("run_id")) in keep_ids]
            self._save_index(cid, kept)
