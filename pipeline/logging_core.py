"""Unified structured logging for DeepRead.

One logging pipeline feeds three sinks:

* ``data/logs/<category>.jsonl`` — append-only, size-rotated JSONL
  (runtime / pipeline / action / material);
* per-course run logs — see :mod:`pipeline.runlog`;
* the console (opt-in via ``DEEPREAD_LOG_CONSOLE=1``).

Every entry is a JSON object with a stable schema::

    {
      "id": "ab12...", "ts": "2026-11-30T12:34:56.789+08:00",
      "category": "action", "level": "info", "message": "...",
      "course_id": "...", "user_id": "...", "username": "...",
      "request_id": "...", "ip": "...", "stage": "...",
      "progress": 0.42, "run_id": "...", "detail": "..."
    }

The module is deliberately dependency-free (stdlib only) so pipeline
modules can use the ``deepread`` logger without importing the web app.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

RUNTIME = "runtime"      # pipeline internals, API errors, downloads
ACTION = "action"        # user operations (audit)
PIPELINE = "pipeline"    # course generation lifecycle
MATERIAL = "material"    # material lifecycle: import/download/rename/delete

CATEGORIES: tuple[str, ...] = (RUNTIME, PIPELINE, ACTION, MATERIAL)
CATEGORY_LABELS = {
    RUNTIME: "运行",
    PIPELINE: "生成",
    ACTION: "操作",
    MATERIAL: "素材",
    "runlog": "课程日志",
}

LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30,
          "error": 40, "critical": 50}
LEVEL_NAMES = {10: "debug", 20: "info", 30: "warn", 40: "error", 50: "error"}

# 5 MB per file, current + 5 archives (.1 newest … .5 oldest). Override with
# DEEPREAD_LOG_MAX_BYTES / DEEPREAD_LOG_KEEP for a different disk budget.
def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


MAX_BYTES = _env_int("DEEPREAD_LOG_MAX_BYTES", 5 * 1024 * 1024)
KEEP = _env_int("DEEPREAD_LOG_KEEP", 5)

_DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_STATE: dict[str, Any] = {"data_dir": None, "handler": None}
_CONFIG_LOCK = threading.RLock()
# Serializes appends with clear/rotate: a clear must not race a writer.
_IO_LOCK = threading.RLock()
_LOGGER_NAME = "deepread"

# Query URLs / headers carry credentials; never persist them verbatim.
_URL_SECRET = re.compile(
    r"(?i)([?&](?:token|access_token|refresh_token|api_key|apikey|key|secret|"
    r"signature|sig|password|passwd|expires|expire|auth)=)([^&\s#]+)")
_BEARER = re.compile(r"(?i)(authorization:\s*bearer\s+)\S+")
_KV_SECRET = re.compile(
    r"(?i)((?:\"?(?:api[_-]?key|secret[_-]?key|secret|password|token)\"?\s*[:=]\s*\"?))"
    r"([^\"\s,;}]+)")


def _now() -> str:
    """Local ISO-8601 with milliseconds; sortable and human-readable."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def redact(text: str) -> str:
    """Mask credentials in URLs and ``key=value`` fragments."""
    if not text:
        return text
    text = _URL_SECRET.sub(r"\1***", text)
    text = _BEARER.sub(r"\1***", text)
    text = _KV_SECRET.sub(r"\1***", text)
    return text


def _cap_detail(value: Any, limit: int = 20_000) -> Any:
    """Serialize-by-size cap with an explicit truncation marker."""
    if value is None or value == "":
        return value
    if isinstance(value, str):
        value = redact(value)
        if len(value) > limit:
            return value[:limit] + f"…[截断 {len(value) - limit} 字符]"
        return value
    try:
        blob = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return {"_error": "detail not serializable"}
    if len(blob) > 200_000:
        return {"_truncated": True, "_preview": blob[:2000]}
    return value


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _entry_from_record(record: logging.LogRecord) -> dict[str, Any]:
    category = getattr(record, "category", None)
    if category not in CATEGORIES:
        category = RUNTIME
    level = getattr(record, "level_name", None) or LEVEL_NAMES.get(
        record.levelno, "info")
    entry: dict[str, Any] = {
        "id": uuid.uuid4().hex[:12],
        "ts": getattr(record, "ts", None) or _now(),
        "category": category,
        "level": level,
        "message": redact(record.getMessage()),
    }
    for key in ("course_id", "user_id", "username", "request_id", "ip",
                "stage", "run_id", "method", "path", "actor"):
        value = getattr(record, key, None)
        if value not in (None, ""):
            entry[key] = value
    for key in ("progress", "duration_ms", "status_code"):
        value = getattr(record, key, None)
        if value is not None:
            entry[key] = value
    detail = getattr(record, "detail", None)
    if detail not in (None, ""):
        entry["detail"] = _cap_detail(detail)
    if record.exc_info:
        try:
            entry["exc"] = logging.Formatter().formatException(record.exc_info)
        except Exception:
            entry["exc"] = "exception (unformattable)"
    return entry


class JsonlHandler(logging.Handler):
    """Append entries to ``<data_dir>/logs/<category>.jsonl`` with rotation."""

    def __init__(self, data_dir: Path, *, max_bytes: int = MAX_BYTES,
                 keep: int = KEEP) -> None:
        super().__init__()
        self.data_dir = Path(data_dir)
        self.max_bytes = max_bytes
        self.keep = keep
        self._fallback_at = 0.0

    def _log_dir(self) -> Path:
        d = self.data_dir / "logs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _rotate(self, path: Path, line_len: int) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size <= 0 or size + line_len <= self.max_bytes:
            return
        # .keep is overwritten by .keep-1, so delete it first on platforms
        # where os.replace refuses to overwrite? (POSIX/Windows both allow it)
        for i in range(self.keep - 1, 0, -1):
            older = path.with_name(f"{path.name}.{i + 1}")
            newer = path.with_name(f"{path.name}.{i}")
            if newer.exists():
                try:
                    os.replace(newer, older)
                except OSError:
                    pass
        try:
            os.replace(path, path.with_name(f"{path.name}.1"))
        except OSError:
            pass

    def _fallback(self, exc: BaseException) -> None:
        """Never recurse into logging; rate-limit the stderr complaint."""
        import time
        now = time.monotonic()
        if now - self._fallback_at < 30:
            return
        self._fallback_at = now
        try:
            sys.stderr.write(f"[deepread.logging] write failed: {exc!r}\n")
            sys.stderr.flush()
        except Exception:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = _entry_from_record(record)
            cat = entry["category"]
            line = json.dumps(entry, ensure_ascii=False,
                              default=_json_default) + "\n"
            raw = line.encode("utf-8")
            path = self._log_dir() / f"{cat}.jsonl"
            self.acquire()
            try:
                with _IO_LOCK:
                    self._rotate(path, len(raw))
                    with path.open("ab") as fh:
                        fh.write(raw)
            finally:
                self.release()
        except Exception as exc:  # noqa: BLE001 — logging must never break the app
            self._fallback(exc)


def configure(data_dir: Path | None = None, *, level: str = "info",
              console: bool | None = None) -> logging.Logger:
    """(Re)configure the ``deepread`` logger for ``data_dir``."""
    target = Path(data_dir) if data_dir is not None else _DEFAULT_DATA_DIR
    with _CONFIG_LOCK:
        logger = logging.getLogger(_LOGGER_NAME)
        logger.setLevel(LEVELS.get(level.lower(), 20))
        logger.propagate = False
        if _STATE["data_dir"] == target and _STATE["handler"] is not None:
            return logger
        for handler in list(logger.handlers):
            if isinstance(handler, JsonlHandler):
                logger.removeHandler(handler)
                handler.close()
        handler = JsonlHandler(target)
        logger.addHandler(handler)
        _STATE["data_dir"] = target
        _STATE["handler"] = handler

        if console is None:
            console = os.environ.get("DEEPREAD_LOG_CONSOLE", "") in ("1", "true", "yes")
        if console and not any(isinstance(h, logging.StreamHandler)
                               and not isinstance(h, JsonlHandler)
                               for h in logger.handlers):
            sh = logging.StreamHandler()
            sh.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)-5s %(message)s"))
            logger.addHandler(sh)
        return logger


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a child of the configured ``deepread`` logger."""
    if not name or name == _LOGGER_NAME:
        return logging.getLogger(_LOGGER_NAME)
    if name.startswith(_LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{_LOGGER_NAME}.{name}")


def log_event(category: str, message: str, *, data_dir: Path | None = None,
              course_id: str = "", detail: Any = "", level: str = "info",
              **extra: Any) -> None:
    """Append one structured entry. Thread-safe; never raises."""
    try:
        if category not in CATEGORIES:
            category = RUNTIME
        if data_dir is not None and _STATE["data_dir"] != Path(data_dir):
            configure(data_dir)
        elif _STATE["data_dir"] is None:
            configure(None)
        logger = logging.getLogger(_LOGGER_NAME)
        level_name = "warn" if level in ("warning", "warn") else level
        level_name = str(level_name).lower()
        if level_name not in ("debug", "info", "warn", "error"):
            level_name = "info"
        level_no = LEVELS.get(level_name, 20)
        payload = {"category": category, "level_name": level_name}
        if course_id:
            payload["course_id"] = course_id
        if detail not in (None, ""):
            payload["detail"] = detail
        for key, value in extra.items():
            if value not in (None, ""):
                payload[key] = value
        logger.log(level_no, message, extra=payload)
    except Exception as exc:  # noqa: BLE001 — logging must never break the app
        try:
            sys.stderr.write(f"[deepread.logging] log_event failed: {exc!r}\n")
        except Exception:
            pass


# ---------------------------------------------------------------- reading

def _iter_lines_reverse(path: Path, block: int = 64 * 1024) -> Iterator[str]:
    """Yield lines newest-first without loading the whole file.

    Used by the query API so tailing a 5 MB file does not allocate 5 MB for
    every page request.
    """
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        buf = b""
        while pos > 0:
            step = min(block, pos)
            pos -= step
            fh.seek(pos)
            chunk = fh.read(step)
            buf = chunk + buf
            parts = buf.split(b"\n")
            buf = parts[0]
            for raw in reversed(parts[1:]):
                if raw:
                    yield raw.decode("utf-8", "replace")
        if buf:
            yield buf.decode("utf-8", "replace")


def _entry_matches(entry: dict[str, Any], *, keyword: str, level: str,
                   since: str, until: str, course_id: str,
                   user_id: str) -> bool:
    if level and entry.get("level") != level:
        return False
    if since and str(entry.get("ts", "")) < since:
        return False
    if until and str(entry.get("ts", "")) > until:
        return False
    if course_id and entry.get("course_id") != course_id:
        return False
    if user_id and entry.get("user_id") != user_id:
        return False
    if keyword and keyword not in json.dumps(entry, ensure_ascii=False).lower():
        return False
    return True


def query_logs(data_dir: Path, categories: list[str], keyword: str = "",
               limit: int = 300, level: str = "", *, since: str = "",
               until: str = "", course_id: str = "", user_id: str = "",
               before_ts: str = "", before_id: str = "",
               ) -> list[dict[str, Any]]:
    """Query logs across categories, newest first.

    ``before_ts``/``before_id`` implement a stable cursor: pass the last
    entry's fields to fetch the next older page.
    """
    d = Path(data_dir) / "logs"
    out: list[dict[str, Any]] = []
    kw = (keyword or "").lower()
    cursor = (before_ts, before_id) if before_ts else None
    wanted = max(1, int(limit))
    for cat in categories:
        if cat not in CATEGORIES:
            continue
        path = d / f"{cat}.jsonl"
        if not path.exists():
            continue
        found = 0
        try:
            for line in _iter_lines_reverse(path):
                if found >= wanted:
                    break
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if not isinstance(entry, dict):
                    continue
                if not _entry_matches(entry, keyword=kw, level=level,
                                      since=since, until=until,
                                      course_id=course_id, user_id=user_id):
                    continue
                entry["category"] = cat
                if cursor is not None:
                    key = (str(entry.get("ts", "")), str(entry.get("id", "")))
                    if key >= cursor:
                        continue
                out.append(entry)
                found += 1
        except OSError:
            continue
    out.sort(key=lambda e: (str(e.get("ts", "")), str(e.get("id", ""))),
             reverse=True)
    return out[:wanted]


def query_logs_page(data_dir: Path, categories: list[str], keyword: str = "",
                    limit: int = 200, level: str = "", *, since: str = "",
                    until: str = "", course_id: str = "", user_id: str = "",
                    before_ts: str = "", before_id: str = "",
                    ) -> dict[str, Any]:
    """Paginated variant: returns ``{"entries", "next"}``."""
    limit = max(1, min(int(limit), 1000))
    entries = query_logs(
        data_dir, categories, keyword=keyword, limit=limit + 1, level=level,
        since=since, until=until, course_id=course_id, user_id=user_id,
        before_ts=before_ts, before_id=before_id)
    has_more = len(entries) > limit
    entries = entries[:limit]
    next_cursor = None
    if has_more and entries:
        last = entries[-1]
        next_cursor = {"before_ts": last.get("ts", ""), "before_id": last.get("id", "")}
    return {"entries": entries, "next": next_cursor}


def list_log_files(data_dir: Path, category: str) -> list[dict[str, Any]]:
    """Current file + rotated archives, newest first."""
    if category not in CATEGORIES:
        return []
    path = Path(data_dir) / "logs" / f"{category}.jsonl"
    names = [path.name] + [f"{path.name}.{i}" for i in range(1, KEEP + 1)]
    files: list[dict[str, Any]] = []
    for i, name in enumerate(names):
        p = path.with_name(name)
        if not p.exists():
            continue
        try:
            stat = p.stat()
        except OSError:
            continue
        files.append({
            "name": name,
            "index": i,
            "current": i == 0,
            "size": stat.st_size,
            "mtime": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(
                timespec="seconds"),
        })
    return files


def clear_logs(data_dir: Path, categories: list[str], *,
               include_archives: bool = True) -> dict[str, Any]:
    """Truncate current files and (optionally) delete rotated archives."""
    d = Path(data_dir) / "logs"
    cleared: list[str] = []
    removed = 0
    with _IO_LOCK:
        for cat in categories:
            if cat not in CATEGORIES:
                continue
            path = d / f"{cat}.jsonl"
            if path.exists():
                try:
                    path.write_text("", encoding="utf-8")
                    cleared.append(cat)
                except OSError:
                    pass
            if include_archives:
                for archive in d.glob(f"{cat}.jsonl.*"):
                    try:
                        archive.unlink()
                        removed += 1
                    except OSError:
                        pass
    return {"cleared": cleared, "removed_archives": removed}


def read_log_tail(data_dir: Path, categories: list[str],
                  offsets: dict[str, int], *, limit: int = 200) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Read bytes appended since ``offsets[category]`` (live tail / SSE).

    Rotation is detected by a shrunken file; a rotated file restarts at 0.
    """
    d = Path(data_dir) / "logs"
    out: list[dict[str, Any]] = []
    new_offsets = dict(offsets)
    for cat in categories:
        if cat not in CATEGORIES:
            continue
        path = d / f"{cat}.jsonl"
        if not path.exists():
            new_offsets[cat] = 0
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        start = int(offsets.get(cat, 0) or 0)
        if start > size:
            start = 0
        try:
            with path.open("rb") as fh:
                fh.seek(start)
                data = fh.read()
        except OSError:
            continue
        last_nl = data.rfind(b"\n")
        if last_nl < 0:
            # an incomplete trailing line: wait for the writer to finish it
            new_offsets[cat] = start
            continue
        complete = data[:last_nl + 1]
        new_offsets[cat] = start + len(complete)
        for raw in complete.splitlines():
            if not raw:
                continue
            try:
                entry = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                continue
            if isinstance(entry, dict):
                entry["category"] = cat
                out.append(entry)
    out.sort(key=lambda e: (str(e.get("ts", "")), str(e.get("id", ""))))
    return out, new_offsets


def file_end_offsets(data_dir: Path, categories: list[str]) -> dict[str, int]:
    """Byte offsets at current EOF, used to start a live tail without replay."""
    d = Path(data_dir) / "logs"
    offsets: dict[str, int] = {}
    for cat in categories:
        path = d / f"{cat}.jsonl"
        try:
            offsets[cat] = path.stat().st_size if path.exists() else 0
        except OSError:
            offsets[cat] = 0
    return offsets
