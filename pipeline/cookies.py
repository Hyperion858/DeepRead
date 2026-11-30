"""Per-platform login cookies for link imports.

One Netscape ``cookies.txt`` per platform under ``data/cookies/``.  The API
never returns cookie values: callers only see counts, domains and a
``has_login`` flag.  ``yt-dlp`` receives the matching file via ``--cookies``;
the Douyin signed-API client receives a ``Cookie`` header.

Accepted paste formats (detected automatically):

* Netscape ``cookies.txt`` (tabs, ``# Netscape HTTP Cookie File`` header);
* JSON exported by Cookie-Editor / EditThisCookie (array or ``{"cookies":[]}``);
* a raw ``name=value; name2=value2`` ``Cookie`` header.

Cookies are filtered to the platform's own domains, so pasting a full browser
export never stores unrelated sites.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# platform id -> metadata.  ``domains`` is used both to validate a pasted file
# and to decide which saved cookie applies to a URL.  ``login`` lists the
# cookie names that actually carry a logged-in session; their absence is a
# warning, not a hard failure (public subtitles still work without login).
PLATFORMS: dict[str, dict[str, Any]] = {
    "douyin": {
        "label": "抖音",
        "domains": ("douyin.com", "iesdouyin.com"),
        "login": ("sessionid", "sessionid_ss", "sid_tt"),
        "hint": "公开视频不登录也能下载；登录后可减少风控失败。",
    },
    "bilibili": {
        "label": "B站",
        "domains": ("bilibili.com", "b23.tv"),
        "login": ("SESSDATA",),
        "hint": "B站 CC 字幕（含双语字幕）需要登录态 SESSDATA。",
    },
    "youtube": {
        "label": "YouTube",
        "domains": ("youtube.com", "youtu.be", "google.com"),
        "login": ("SID", "LOGIN_INFO", "SAPISID"),
        "hint": "YouTube 字幕/会员视频通常需要登录态 cookies。",
    },
}

MAX_TEXT_BYTES = 512 * 1024
MAX_COOKIES = 2000

_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_LOCK = threading.Lock()


def configure(data_dir: Path | str) -> None:
    """Point storage at the app's data directory (tests call this too)."""
    global _DATA_DIR
    _DATA_DIR = Path(data_dir)


def _dir() -> Path:
    return _DATA_DIR / "cookies"


def _path(platform: str) -> Path:
    return _dir() / f"{platform}.txt"


def _primary_domain(platform: str) -> str:
    return "." + PLATFORMS[platform]["domains"][0]


def _domain_platform(domain: str) -> str:
    """Which platform owns this cookie domain ('' when unrelated)."""
    host = (domain or "").strip().lstrip(".").lower().split(":")[0]
    if not host:
        return ""
    for pid, meta in PLATFORMS.items():
        for root in meta["domains"]:
            if host == root or host.endswith("." + root):
                return pid
    return ""


def platform_for_url(url: str) -> str:
    """Platform id for a media URL; '' for anything else (Vimeo, direct mp4…)."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    if not host:
        return ""
    if host == "b23.tv" or host == "bilibili.com" or host.endswith(".bilibili.com"):
        return "bilibili"
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        return "youtube"
    if host == "douyin.com" or host.endswith(".douyin.com"):
        return "douyin"
    return ""


# ---------------------------------------------------------------- parsing

def _row(domain: str, path: str, secure: bool, expires: float,
         name: str, value: str, include_sub: bool | None = None) -> dict[str, Any] | None:
    name = (name or "").strip()
    value = "" if value is None else str(value)
    if not name or "\t" in name or "\n" in name or "\r" in name:
        return None
    if "\t" in value or "\n" in value or "\r" in value:
        return None
    domain = (domain or "").strip()
    if not domain:
        return None
    path = (path or "/").strip() or "/"
    if not path.startswith("/"):
        path = "/"
    try:
        exp = float(expires or 0)
    except (TypeError, ValueError):
        exp = 0.0
    if exp < 0:
        exp = 0.0
    return {
        "domain": domain,
        "include_sub": (domain.startswith(".") if include_sub is None
                        else bool(include_sub)),
        "path": path,
        "secure": bool(secure),
        "expires": exp,
        "name": name,
        "value": value,
    }


def _parse_netscape(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        raw = line.strip()
        # Browser exports mark HttpOnly cookies with a "#HttpOnly_" prefix;
        # B站's SESSDATA is one of them, so dropping it would lose the session.
        if raw[:10].lower() == "#httponly_":
            raw = raw[10:]
        if not raw or raw.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) < 7:
            continue
        domain, include_sub, path, secure, expires, name, value = parts[:7]
        row = _row(
            domain, path, str(secure).strip().upper() == "TRUE",
            expires, name, value,
            include_sub=str(include_sub).strip().upper() == "TRUE",
        )
        if row:
            rows.append(row)
    return rows


def _parse_json(text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = data.get("cookies") or []
    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for c in data:
        if not isinstance(c, dict):
            continue
        exp = c.get("expirationDate", c.get("expires", c.get("expiry", 0)))
        row = _row(
            str(c.get("domain") or ""),
            str(c.get("path") or "/"),
            bool(c.get("secure", True)),
            exp or 0,
            str(c.get("name") or ""),
            "" if c.get("value") is None else str(c.get("value")),
        )
        if row:
            rows.append(row)
    return rows


def _parse_header(text: str, platform: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    domain = _primary_domain(platform)
    for chunk in re.split(r"[;\n\r]+", text):
        chunk = chunk.strip()
        if not chunk or chunk.startswith("#"):
            continue
        if chunk.lower().startswith("cookie:"):
            chunk = chunk[7:].strip()
        if "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        row = _row(domain, "/", True, 0, name, value, include_sub=True)
        if row:
            rows.append(row)
    return rows


def parse(text: str, platform: str) -> list[dict[str, Any]]:
    """Parse any supported paste format into cookies owned by ``platform``.

    Rows for other domains are dropped; a file with no matching cookie is an
    error (pasting Gmail cookies for B站 must not silently "succeed").
    """
    text = (text or "").strip()
    if not text:
        return []
    if len(text.encode("utf-8", errors="ignore")) > MAX_TEXT_BYTES:
        raise ValueError("Cookie 内容过大（上限 512KB）")

    stripped = text.lstrip("﻿ \t\r\n")
    rows: list[dict[str, Any]] = []
    if stripped.startswith("[") or stripped.startswith("{"):
        rows = _parse_json(stripped)
    if not rows and "\t" in stripped:
        rows = _parse_netscape(stripped)
    if not rows:
        rows = _parse_header(stripped, platform)

    owned = []
    for row in rows:
        if _domain_platform(row["domain"]) != platform:
            continue
        if not row["value"]:
            continue
        # Normalize to a domain cookie: the API/download hosts are subdomains
        # (api.bilibili.com, www.youtube.com, www.douyin.com), so a host-only
        # cookie for the bare domain would never be sent.
        if not row["domain"].startswith("."):
            row["domain"] = "." + row["domain"]
        row["include_sub"] = True
        owned.append(row)

    # last one wins for the same identity — browser exports can contain
    # duplicates across container versions
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in owned:
        by_key[(row["domain"].lower(), row["path"], row["name"])] = row
    return list(by_key.values())[:MAX_COOKIES]


def _has_login(platform: str, rows: list[dict[str, Any]]) -> bool:
    names = set(PLATFORMS[platform]["login"])
    return any(row["name"] in names for row in rows)


def warnings_for(platform: str, rows: list[dict[str, Any]]) -> list[str]:
    if rows and not _has_login(platform, rows):
        names = " / ".join(PLATFORMS[platform]["login"])
        return [f"未检测到登录态 cookie（{names}），可能仍无法下载需要登录的字幕或视频。"]
    return []


# ---------------------------------------------------------------- storage

def _canonical(rows: list[dict[str, Any]]) -> str:
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated by DeepRead — edit through the 导入设置 page, not by hand.",
        "",
    ]
    for row in rows:
        domain = row["domain"]
        include_sub = bool(row["include_sub"] or domain.startswith("."))
        if include_sub and not domain.startswith("."):
            domain = "." + domain
        lines.append("\t".join([
            domain,
            "TRUE" if include_sub else "FALSE",
            row["path"] or "/",
            "TRUE" if row["secure"] else "FALSE",
            str(int(row["expires"] or 0)),
            row["name"],
            row["value"],
        ]))
    return "\n".join(lines) + "\n"


def _read_rows(platform: str) -> list[dict[str, Any]]:
    p = _path(platform)
    if not p.exists():
        return []
    try:
        return _parse_netscape(p.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []


def status(platform: str) -> dict[str, Any]:
    meta = PLATFORMS[platform]
    p = _path(platform)
    rows = _read_rows(platform)
    updated = ""
    size = 0
    if p.exists():
        try:
            st = p.stat()
            size = st.st_size
            updated = datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat()
        except OSError:
            pass
    return {
        "platform": platform,
        "label": meta["label"],
        "hint": meta["hint"],
        "login_names": list(meta["login"]),
        "configured": bool(rows),
        "count": len(rows),
        "has_login": _has_login(platform, rows) if rows else False,
        "domains": sorted({r["domain"].lstrip(".") for r in rows}),
        "updated_at": updated,
        "bytes": size,
        "warnings": warnings_for(platform, rows) if rows else [],
    }


def status_all() -> list[dict[str, Any]]:
    return [status(pid) for pid in PLATFORMS]


def save(platform: str, text: str) -> dict[str, Any]:
    """Validate, normalize and atomically replace the platform's cookie file."""
    if platform not in PLATFORMS:
        raise ValueError("未知平台")
    rows = parse(text, platform)
    if not rows:
        raise ValueError(
            "未识别到该平台的 Cookie：请确认复制的是 cookies.txt / JSON，且包含 "
            + "、".join(PLATFORMS[platform]["domains"][:2]) + " 的 cookie")
    with _LOCK:
        _dir().mkdir(parents=True, exist_ok=True)
        path = _path(platform)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_canonical(rows), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    st = status(platform)
    return st


def delete(platform: str) -> bool:
    if platform not in PLATFORMS:
        raise ValueError("未知平台")
    with _LOCK:
        p = _path(platform)
        existed = p.exists()
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        return existed


def header_for(platform: str) -> str:
    """``name=value; …`` Cookie header for the platform's saved cookies."""
    rows = _read_rows(platform)
    return "; ".join(f"{r['name']}={r['value']}" for r in rows)


def ytdlp_cookie_args(url: str) -> list[str]:
    """yt-dlp cookie arguments for this URL.

    A per-platform file wins; the legacy single ``data/cookies.txt`` is still
    honoured so existing installs keep working.
    """
    pid = platform_for_url(url)
    if pid:
        p = _path(pid)
        try:
            if p.exists() and p.stat().st_size > 0:
                return ["--cookies", str(p)]
        except OSError:
            pass
    legacy = _DATA_DIR / "cookies.txt"
    try:
        if legacy.exists() and legacy.stat().st_size > 0:
            return ["--cookies", str(legacy)]
    except OSError:
        pass
    return []
