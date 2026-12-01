"""DeepRead — English intensive-reading study platform.

FastAPI backend: course library, upload, generation pipeline orchestration,
progress persistence, media streaming with Range support.

Config model: multiple API providers (name + base_url + api_key); each role
('asr' = transcription, 'chat' = translations & lesson generation) points at
one provider.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import auth
import db
from pipeline.lesson import generate_lesson
from pipeline.transcribe import (
    transcribe,
    PipelineCancelled,
    probe_duration,
    sanitize_segments,
    normalize_media_duration,
    validate_timeline,
)
from pipeline.align import fuse
from pipeline import backup as backup_mod
from pipeline import cookies as cookies_mod
from pipeline import health as health_mod
from pipeline import logging_core
from pipeline.runlog import RunLogStore

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"


def log_event(category: str, message: str, **kw) -> None:
    logging_core.log_event(category, message, data_dir=DATA_DIR, **kw)


def _audit(request: Request, category: str, message: str, **kw) -> None:
    """Write an audit entry with the actor attached.

    The old action log only said *what* happened; in a multi-user install the
    first follow-up question is always *who*.  Pull the identity from the auth
    middleware's ``request.state`` so every call site gets it for free.
    """
    try:
        user = _user(request) or {}
    except Exception:
        user = {}
    log_event(
        category, message,
        user_id=user.get("id", ""),
        username=user.get("username", ""),
        ip=_client_ip(request),
        request_id=getattr(request.state, "request_id", ""),
        **kw,
    )

MATERIALS_DIR = DATA_DIR / "materials"  # material-centric storage: materials/<mid>/...
COURSES_DIR = DATA_DIR / "courses"
APP_DIR = BASE_DIR / "app"
CONFIG_PATH = DATA_DIR / "config.json"

ALLOWED_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB


def _copy_upload_limited(src, dest: Path) -> None:
    written = 0
    with dest.open("wb") as fh:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "文件超过 2GB 上限")
            fh.write(chunk)

for d in (DATA_DIR, MATERIALS_DIR, COURSES_DIR):
    d.mkdir(parents=True, exist_ok=True)

# Unified logging: one handler writes data/logs/*.jsonl for every pipeline
# module that uses logging.getLogger("deepread.…"). Console output stays
# opt-in (DEEPREAD_LOG_CONSOLE=1), so container stdout is unchanged by default.
logging_core.configure(DATA_DIR)
try:
    _RUNLOG_KEEP_ENV = max(1, int(os.environ.get("DEEPREAD_RUNLOG_KEEP", "20")))
except (TypeError, ValueError):
    _RUNLOG_KEEP_ENV = 20
RUNLOG = RunLogStore(lambda: COURSES_DIR, keep=_RUNLOG_KEEP_ENV)

health_mod.configure(DATA_DIR / "model_health.json")
cookies_mod.configure(DATA_DIR)

# auth database (users / sessions / ownership / grants) + first-run admin
db.init_db()
auth.bootstrap_admin()

app = FastAPI(title="DeepRead")


# ---------------------------------------------------------------- auth middleware

_PUBLIC_PATHS = {"/", "/api/auth/login"}
_PUBLIC_PREFIXES = ("/static/",)
# Whole route groups reserved for the admin role. Centralised here so no
# endpoint can accidentally omit the check.
_ADMIN_PREFIXES = ("/api/config", "/api/backups", "/api/logs", "/api/admin",
                   "/api/cookies")


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    request.state.request_id = uuid.uuid4().hex[:12]
    request.state.started_at = time.monotonic()
    path = request.url.path

    async def _observe():
        """Attach the request id and persist 5xx / very slow requests."""
        response = await call_next(request)
        elapsed = int((time.monotonic() - request.state.started_at) * 1000)
        response.headers["X-Request-ID"] = request.state.request_id
        user = getattr(request.state, "user", None) or {}
        if response.status_code >= 500:
            log_event("runtime", f"HTTP {response.status_code} {request.method} {path}",
                      level="error", duration_ms=elapsed,
                      request_id=request.state.request_id,
                      user_id=user.get("id", ""),
                      username=user.get("username", ""),
                      ip=_client_ip(request),
                      method=request.method, path=path,
                      status_code=response.status_code)
        elif elapsed >= 5000:
            log_event("runtime", f"慢请求 {elapsed}ms {request.method} {path}",
                      level="warn", duration_ms=elapsed,
                      request_id=request.state.request_id,
                      user_id=user.get("id", ""),
                      username=user.get("username", ""),
                      ip=_client_ip(request),
                      method=request.method, path=path,
                      status_code=response.status_code)
        return response

    if path in _PUBLIC_PATHS or path.startswith(_PUBLIC_PREFIXES):
        return await _observe()
    # Signed media URLs (for ASR engines to download audio in filetrans mode):
    # the HMAC token IS the credential — there is no session cookie on an
    # external request through Tailscale Funnel. Token validity is checked
    # inside the handler.
    if path.startswith("/media/") and path.endswith("/audio.mp3"):
        return await _observe()
    token = request.cookies.get(auth.COOKIE_NAME, "")
    user = db.session_user(auth._token_hash(token)) if token else None
    if not user:
        return JSONResponse({"detail": "请先登录"}, status_code=401)
    if user.get("disabled"):
        return JSONResponse({"detail": "账号已被禁用"}, status_code=403)
    if path.startswith(_ADMIN_PREFIXES) and user.get("role") != "admin":
        return JSONResponse({"detail": "仅管理员可执行此操作"}, status_code=403)
    request.state.user = user
    return await _observe()


@app.exception_handler(Exception)
async def unhandled_exception(request: Request, exc: Exception):
    """Last-resort 500 handler: persist the traceback before answering.

    Uvicorn prints it to stdout, but that stream is not queryable from the
    admin log page and is lost on container replacement. This is the one place
    that guarantees a stack trace lands in ``runtime.jsonl``.
    """
    user = getattr(request.state, "user", None) or {}
    log_event(
        "runtime", f"未处理异常: {type(exc).__name__}",
        level="error",
        detail=traceback.format_exc(),
        request_id=getattr(request.state, "request_id", ""),
        user_id=user.get("id", ""),
        username=user.get("username", ""),
        ip=_client_ip(request),
        method=request.method,
        path=request.url.path,
    )
    return JSONResponse({"detail": "服务器内部错误"}, status_code=500)


def _user(request: Request) -> dict[str, Any]:
    return getattr(request.state, "user", None) or auth.current_user(request)


def _admin(request: Request) -> dict[str, Any]:
    u = _user(request)
    if u.get("role") != "admin":
        raise HTTPException(403, "仅管理员可执行此操作")
    return u


def _require_permission(request: Request, perm: str) -> dict[str, Any]:
    """Feature gate for normal users: per-user override > global default."""
    u = _user(request)
    if not auth.has_permission(u, perm):
        label = auth.PERMISSION_LABELS.get(perm, perm)
        raise HTTPException(403, f"没有「{label}」权限，请联系管理员")
    return u


def _owned_material_ids(user_id: str) -> set[str]:
    """Material ids uploaded by this user (one DB query per request)."""
    return set(db.owned_material_ids(user_id))


def _owns_course(uid: str, cid: str) -> bool:
    """True when uid uploaded the material this course was built from.

    Kept separate from `_can_manage_course` because `auth.can_view_course`
    needs exactly this half: visibility must survive the grant row being
    deleted, while admin-ness is already handled inside auth.
    """
    meta = read_json(course_dir(cid) / "meta.json", {}) or {}
    mid = meta.get("material_id") or ""
    return bool(mid) and db.material_owner(mid) == uid


def _can_manage_course(user: dict[str, Any], cid: str) -> bool:
    """Manage = delete / regenerate / cancel / share. Admin, or the owner of
    the material the course was built from. Viewers (grants) may only study."""
    if auth.is_admin(user):
        return True
    return _owns_course(user["id"], cid)


# let auth decide "can this user see the course" without importing server
auth.set_course_owner(_owns_course)


# ---------------------------------------------------------------- API: auth

# In-process login rate limiting: per "username + client IP" failure counter
# over a sliding window. Single-process uvicorn (no multi-worker), so a plain
# dict guarded by a lock is sufficient — no external dependency needed.
LOGIN_FAIL_LIMIT = 5          # consecutive failures allowed per window
LOGIN_FAIL_WINDOW = 15 * 60   # sliding window in seconds
_login_failures: dict[str, list[float]] = {}
_login_failures_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    """Best-effort client IP (respects the reverse-proxy header first)."""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _login_key(request: Request, username: str) -> str:
    return f"{username}|{_client_ip(request)}"


def _login_failure_count(key: str) -> int:
    """Prune expired entries and return the current failure count."""
    now = time.monotonic()
    with _login_failures_lock:
        recent = [t for t in _login_failures.get(key, [])
                  if now - t < LOGIN_FAIL_WINDOW]
        if recent:
            _login_failures[key] = recent
        else:
            _login_failures.pop(key, None)
        return len(recent)


def _record_login_failure(key: str) -> int:
    now = time.monotonic()
    with _login_failures_lock:
        recent = [t for t in _login_failures.get(key, [])
                  if now - t < LOGIN_FAIL_WINDOW]
        recent.append(now)
        _login_failures[key] = recent
        return len(recent)


def _clear_login_failures(key: str) -> None:
    with _login_failures_lock:
        _login_failures.pop(key, None)


def _enforce_login_rate(key: str) -> None:
    """Reject the attempt with 429 once the failure budget is exhausted."""
    if _login_failure_count(key) < LOGIN_FAIL_LIMIT:
        return
    now = time.monotonic()
    with _login_failures_lock:
        stamps = _login_failures.get(key, [])
        retry_after = max(1, int(LOGIN_FAIL_WINDOW - (now - stamps[0]))) if stamps else 1
    raise HTTPException(
        429,
        "登录失败次数过多，请稍后再试",
        headers={"Retry-After": str(retry_after)},
    )


@app.post("/api/auth/login")
async def login(request: Request):
    body = await request.json()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    key = _login_key(request, username)
    try:
        _enforce_login_rate(key)
    except HTTPException:
        log_event("action", "登录被限流", level="warn",
                  username=username, ip=_client_ip(request),
                  request_id=getattr(request.state, "request_id", ""))
        raise
    user = db.get_user_by_name(username)
    if not user or not auth.verify_password(password, user["password_hash"]):
        _record_login_failure(key)
        log_event("action", "登录失败：用户名或密码错误",
                  level="warn", username=username, ip=_client_ip(request),
                  request_id=getattr(request.state, "request_id", ""))
        raise HTTPException(401, "用户名或密码错误")
    if user.get("disabled"):
        _record_login_failure(key)
        log_event("action", "登录失败：账号已被禁用",
                  level="warn", username=username, ip=_client_ip(request),
                  request_id=getattr(request.state, "request_id", ""))
        raise HTTPException(403, "账号已被禁用")
    _clear_login_failures(key)
    resp = JSONResponse({"ok": True, "user": {
        "id": user["id"], "username": user["username"],
        "role": user["role"],
    }})
    auth.issue_login(resp, user["id"])
    log_event("action", "登录成功",
              user_id=user["id"], username=user["username"],
              ip=_client_ip(request),
              request_id=getattr(request.state, "request_id", ""))
    return resp


@app.post("/api/auth/logout")
def logout(request: Request):
    token = request.cookies.get(auth.COOKIE_NAME, "")
    if token:
        db.delete_session(auth._token_hash(token))
    resp = JSONResponse({"ok": True})
    auth.clear_login(resp)
    return resp


@app.get("/api/auth/me")
def me(request: Request):
    u = _user(request)
    return {"id": u["id"], "username": u["username"], "role": u["role"]}


# ---------------------------------------------------------------- API: admin

@app.get("/api/users")
def list_all_users(request: Request):
    """All accounts for the course share picker (any logged-in user may read).

    Only id/username/disabled — no hashes, no roles, no email. The owner uses
    this to tick who to share a course with instead of typing usernames blind.
    """
    _user(request)
    users = [{"id": u["id"], "username": u["username"],
              "disabled": bool(u.get("disabled"))}
             for u in db.list_users()]
    users.sort(key=lambda u: u["username"])
    return {"users": users}


@app.get("/api/admin/users")
def admin_list_users(request: Request):
    _admin(request)
    users = db.list_users()
    # the bootstrap admin (env-configurable, default Jeffrey) must never be
    # demoted/deleted from the UI
    builtin = auth.admin_username()
    for u in users:
        u["builtin_admin"] = u.get("username") == builtin
    return users


@app.post("/api/admin/users")
async def admin_create_user(request: Request):
    _admin(request)
    body = await request.json()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    role = body.get("role") if body.get("role") in ("admin", "user") else "user"
    if not username or not password:
        raise HTTPException(400, "用户名和密码不能为空")
    if db.get_user_by_name(username):
        raise HTTPException(409, "用户名已存在")
    user = db.create_user(username, auth.hash_password(password), role)
    _audit(request, "action", f"创建用户「{username}」({role})")
    return {k: user[k] for k in ("id", "username", "role", "disabled")}


@app.put("/api/admin/users/{uid}")
async def admin_update_user(uid: str, request: Request):
    _admin(request)
    target = db.get_user(uid)
    if not target:
        raise HTTPException(404, "用户不存在")
    body = await request.json()
    if "disabled" in body:
        db.set_user_disabled(uid, bool(body["disabled"]))
        if body["disabled"]:
            db.delete_sessions_for_user(uid)  # kick out immediately
    if "role" in body:
        role = body["role"]
        if role not in ("admin", "user"):
            raise HTTPException(400, "角色无效")
        if target["username"] == auth.admin_username() and role != "admin":
            raise HTTPException(400, "不能降级内置管理员")
        db.set_user_role(uid, role)
    if body.get("password"):
        db.set_user_password(uid, auth.hash_password(body["password"]))
        db.delete_sessions_for_user(uid)
    _audit(request, "action", f"更新用户「{target['username']}」")
    return {"ok": True}


@app.delete("/api/admin/users/{uid}")
def admin_delete_user(uid: str, request: Request):
    _admin(request)
    target = db.get_user(uid)
    if not target:
        raise HTTPException(404, "用户不存在")
    if target["username"] == auth.admin_username():
        raise HTTPException(400, "不能删除内置管理员")
    db.delete_user(uid)
    _audit(request, "action", f"删除用户「{target['username']}」")
    return {"ok": True}


@app.get("/api/admin/courses/{cid}/grants")
def admin_get_grants(cid: str, request: Request):
    _admin(request)
    return {"grantees": db.course_grantees(cid)}


@app.post("/api/admin/courses/{cid}/grants")
async def admin_grant_course(cid: str, request: Request):
    _admin(request)
    if not course_dir(cid).exists():
        raise HTTPException(404, "课程不存在")
    body = await request.json()
    uid = body.get("user_id", "")
    if not db.get_user(uid):
        raise HTTPException(404, "用户不存在")
    db.grant_course(cid, uid)
    _audit(request, "action", f"分配课程「{cid}」给用户", course_id=cid)
    return {"ok": True}


@app.delete("/api/admin/courses/{cid}/grants/{uid}")
def admin_revoke_course(cid: str, uid: str, request: Request):
    _admin(request)
    db.revoke_course(cid, uid)
    _audit(request, "action", f"撤销课程「{cid}」的用户授权", course_id=cid)
    return {"ok": True}


def _permission_defaults() -> dict[str, bool]:
    return {perm: db.get_setting(setting, "1") == "1"
            for perm, setting in auth.PERMISSIONS.items()}


def _clean_permission_overrides(raw: Any) -> dict[str, bool]:
    """Keep only known keys with real true/false values (null clears)."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, bool] = {}
    for key, value in raw.items():
        if key in auth.PERMISSIONS and isinstance(value, bool):
            out[key] = value
    return out


@app.get("/api/admin/settings")
def admin_get_settings(request: Request):
    _admin(request)
    defaults = _permission_defaults()
    return {**defaults, "allow_user_generate": defaults["generate"]}


@app.put("/api/admin/settings")
async def admin_put_settings(request: Request):
    _admin(request)
    body = await request.json()
    for perm, setting in auth.PERMISSIONS.items():
        if perm in body:
            db.set_setting(setting, "1" if body[perm] else "0")
        elif setting in body:   # legacy key, e.g. allow_user_generate
            db.set_setting(setting, "1" if body[setting] else "0")
    _audit(request, "action", "更新默认权限：" + ", ".join(
        f"{auth.PERMISSION_LABELS[k]}={'允许' if v else '禁止'}"
        for k, v in _permission_defaults().items()))
    return {"ok": True, "defaults": _permission_defaults()}


@app.get("/api/admin/permissions")
def admin_get_permissions(request: Request):
    _admin(request)
    users = []
    for u in db.list_users():
        users.append({
            "id": u["id"], "username": u["username"], "role": u["role"],
            "disabled": bool(u.get("disabled")),
            "permissions": auth.permission_overrides(u),
        })
    return {
        "defaults": _permission_defaults(),
        "labels": auth.PERMISSION_LABELS,
        "users": users,
    }


@app.put("/api/admin/permissions")
async def admin_put_permissions(request: Request):
    admin = _admin(request)
    body = await request.json()
    defaults = body.get("defaults")
    if isinstance(defaults, dict):
        for perm, setting in auth.PERMISSIONS.items():
            if perm in defaults:
                db.set_setting(setting, "1" if defaults[perm] else "0")
    users = body.get("users")
    if isinstance(users, dict):
        for uid, raw in users.items():
            target = db.get_user(uid)
            if not target:
                continue
            if target.get("role") == "admin" and uid != admin["id"]:
                continue        # admin rights are role-based; no point storing
            current = auth.permission_overrides(target)
            for perm, value in (raw or {}).items():
                if perm not in auth.PERMISSIONS:
                    continue
                if value is None:
                    current.pop(perm, None)
                elif isinstance(value, bool):
                    current[perm] = value
            db.set_user_permissions(uid, _clean_permission_overrides(current))
    _audit(request, "action", "更新用户权限")
    return {"ok": True, "defaults": _permission_defaults()}


# ---------------------------------------------------------------- config

DEFAULT_CONFIG: dict[str, Any] = {
    "providers": [],      # [{id, name, base_url, api_key}]
    "asr_provider": "",   # provider id used for transcription
    "chat_provider": "",  # provider id used for chat
    "asr_model": "",
    "chat_model": "",
    "vision_provider": "",
    "vision_model": "",
    # multi-select model lists, tried in this order (first = primary).
    # The list is the only failover source — there is no extra "auto switch".
    "chat_models": [],
    "asr_models": [],
    "vision_models": [],
    # global model pool: {provider_id: [models]} — which models of which
    # provider are available at all; the per-role lists pick from this pool
    "global_models": {},
    # last fetched provider catalog: {provider_id: [models]}. Browsing only —
    # a fetch replaces this list but never touches global_models, so the user
    # decides which entries to add.
    "model_catalog": {},
    # pipeline tuning
    "ocr_workers": 8,             # concurrent OCR frame recognitions (API-bound; 8 saves ~2 min vs 6)
    "ocr_interval": 1.0,          # silent-stretch sweep interval in seconds
    "asr_workers": 4,             # concurrent ASR segment transcriptions
    "translate_workers": 3,       # concurrent translation batches
    # ASR 提交方式没有可代入的默认值：腾讯云必须在「转写设置」页显式选择
    # "segmented"（本地切段直传）或 "filetrans"（整段 URL 交厂商识别）。
    # 空串 = 未配置，生成课程会报错并点名这一项。键本身要留在 DEFAULT_CONFIG，
    # 因为 load_config 只保留已知键，删掉会让用户已存的值被静默丢弃。
    "asr_mode": "",
    # OCR 场景采样（B3）：底部字幕带 scene 检测阈值与采样预算
    "ocr_scene_threshold": 0.12,  # ffmpeg scene 变化检测阈值（0~1，越小越敏感）
    "ocr_max_frames": 80,         # 单次任务最多识别的帧数
    "ocr_min_change_gap": 0.8,    # 相邻字幕变化点最小间隔（秒），更近的变化被合并
    # OCR 抽帧方式（默认取最快档，用户 2026-11-29 明确指定）：
    #   single_pass = 完整解码一遍、在每个采样点精确出帧。总解码量比逐帧 seek
    #                 还少（逐帧 seek 每次都要从关键帧解到目标点），且单进程
    #                 跑满多核；N1 实测 12:40 竖屏视频从 30+ 分钟降到约 5 分钟。
    #   seek        = 旧方式：每个采样点单独起 ffmpeg 精确 seek，保留为回退。
    "ocr_extract_mode": "single_pass",
    "ocr_extract_threads": 4,     # 抽帧 ffmpeg 单进程解码线程数（N1 四核，4=跑满）
    # 中间产物缓存（B5）：ASR/OCR 结果按媒体内容哈希落盘复用
    "cache_enabled": False,
    # 公网回调域名（如 Tailscale Funnel 地址）— filetrans 模式下厂商从这里
    # 下载音频（带签名临时 token，无需登录态）
    "public_base_url": "",
    # backup settings
    "backup_enabled": True,
    "backup_time": "04:00",   # local time HH:MM
    "backup_keep": 3,         # max archives to retain
    "backup_include_media": True,  # include media files in backup archives
}


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        # Merge stored keys FIRST, regardless of whether providers is non-empty:
        # when the user clears every provider (providers: []) the file still
        # holds all other settings, and skipping the merge here used to reset
        # them to defaults on the next load.
        cfg.update({k: v for k, v in stored.items() if k in DEFAULT_CONFIG})
        # keep the effective single model in sync with the multi-select list
        for role in ("chat", "asr", "vision"):
            if not cfg.get(f"{role}_model") and cfg.get(f"{role}_models"):
                cfg[f"{role}_model"] = cfg[f"{role}_models"][0]
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    # atomic write with a unique temp name: concurrent config saves must not
    # clobber each other's partial file (same pattern as write_json below)
    tmp = CONFIG_PATH.with_suffix(
        CONFIG_PATH.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    _atomic_replace(tmp, CONFIG_PATH)


def get_provider_cfg(cfg: dict[str, Any], group: str) -> dict[str, Any]:
    """Resolve connection settings for a role ('asr'/'chat').

    Besides {base_url, api_key} this carries the provider kind and its
    signed-credential fields, so callers (e.g. the generate guards) can
    validate tencent / doubao providers that have no base_url at all.
    """
    pid = cfg.get(f"{group}_provider")
    prov = next((p for p in cfg.get("providers", []) if p.get("id") == pid), None)
    if prov is None and cfg.get("providers"):
        prov = cfg["providers"][0]
    if prov is None:
        return {"base_url": "", "api_key": "", "kind": "openai"}
    return {
        "base_url": prov.get("base_url", ""),
        "api_key": prov.get("api_key", ""),
        "kind": prov.get("kind") or "openai",
        "secret_id": prov.get("secret_id", ""),
        "secret_key": prov.get("secret_key", ""),
        "app_id": prov.get("app_id", ""),
        "region": prov.get("region", ""),
    }


def _ensure_asr_provider_ready(cfg: dict[str, Any]) -> None:
    """Generation guard: the resolved ASR provider must have usable credentials.

    tencent needs SecretId/SecretKey, doubao needs an API Key, everything
    else speaks the OpenAI-compatible path and needs a base_url.
    """
    ap = get_provider_cfg(cfg, "asr")
    kind = ap.get("kind") or "openai"
    if kind == "tencent":
        if not (ap.get("secret_id") and ap.get("secret_key")):
            raise HTTPException(400, "转写 provider 未配置（腾讯云需 SecretId / SecretKey）")
        # The engine pool lives in global_models[pid] and is referenced by the
        # ASR role (asr_models), same as models. No default is substituted: the
        # engine decides whether the free monthly grant applies or the account
        # is billed, so an empty selection is an error that names the setting.
        _engines = ([m for m in (cfg.get("asr_models") or []) if m]
                    or ([cfg["asr_model"]] if cfg.get("asr_model") else []))
        if not _engines:
            raise HTTPException(
                400, "腾讯云识别引擎未配置：请到「模型配置」页为该腾讯云 API 勾选识别引擎，"
                     "再到「转写设置」页为「语音转写」选择至少一个")
        if not str(ap.get("region") or "").strip():
            raise HTTPException(400, "腾讯云地域未配置：请到「设置 → API」里选择地域")
    elif kind == "doubao":
        if not ap.get("api_key"):
            raise HTTPException(400, "转写 provider 未配置（豆包需 API Key）")
    elif not ap.get("base_url"):
        raise HTTPException(400, "转写 provider 未配置")


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def _merge_secret(incoming: Any, prev_value: str) -> str:
    """Keep, clear or overwrite a stored secret.

    None (field absent)  -> keep
    ""                   -> clear
    exactly the masked form we handed out -> keep (user did not edit it)
    anything else        -> overwrite
    """
    if incoming is None:
        return prev_value
    if incoming == "":
        return ""
    if prev_value and incoming == mask_key(prev_value):
        return prev_value
    return str(incoming)


def _masked_config(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(cfg)
    masked_providers = []
    for p in cfg.get("providers", []):
        item = {**p, "api_key": mask_key(p.get("api_key", ""))}
        if item.get("secret_key"):      # Tencent credential — never leave the box
            item["secret_key"] = mask_key(item["secret_key"])
        masked_providers.append(item)
    out["providers"] = masked_providers
    # capability tags for every model the user has already selected, so the UI
    # can label them on load without re-fetching the provider's model list
    from pipeline.model_kind import classify_many
    known: set[str] = set()
    for k in ("chat_models", "asr_models", "vision_models"):
        known.update(m for m in (cfg.get(k) or []) if m)
    for ms in (cfg.get("global_models") or {}).values():
        known.update(m for m in (ms or []) if m)
    # persisted browse-only catalogs too: the model page labels them after a
    # reload without asking the provider again
    for ms in (cfg.get("model_catalog") or {}).values():
        known.update(m for m in (ms or []) if m)
    out["model_caps"] = classify_many(sorted(known))
    # models that recently failed real calls, so the UI can flag them
    out["model_health"] = health_mod.snapshot()
    return out


# ---------------------------------------------------------------- course store

class JobState:
    """In-memory pipeline job state."""

    def __init__(self, stage_lock: str = "") -> None:
        self.lock = threading.Lock()
        self.cancelled = False
        self.stage_lock = stage_lock  # material id this job is generating from


JOBS: dict[str, JobState] = {}
JOBS_LOCK = threading.RLock()  # guards check-then-act on the job registry
# Courses deleted while their pipeline was still running.  The directory is
# kept until the thread exits (then removed in run_pipeline's finally), and
# all list/status reads hide it meanwhile.  Without this, set_stage recreated
# the deleted directory and the "cancelled" course reappeared minutes later.
_DELETED_COURSES: set[str] = set()

# Fine-grained per-course locks for the status.json read-modify-write cycle
# in set_stage (concurrent progress callbacks from OCR/ASR worker threads
# used to race on the shared status file). Same pattern as JOBS_LOCK.
_COURSE_LOCKS: dict[str, threading.Lock] = {}
_COURSE_LOCKS_GUARD = threading.Lock()


def _course_lock(cid: str) -> threading.Lock:
    with _COURSE_LOCKS_GUARD:
        lock = _COURSE_LOCKS.get(cid)
        if lock is None:
            lock = threading.Lock()
            _COURSE_LOCKS[cid] = lock
        return lock


def course_dir(cid: str) -> Path:
    return COURSES_DIR / cid


# ---- per-course runlog -----------------------------------------------------
# See pipeline/runlog.py: runlog.jsonl is the active run, runlog-<run_id>.jsonl
# are archived runs, and runs.json indexes them. seq is cached in memory.


def rotate_runlog(cid: str) -> str:
    """Archive the previous run and start a new one; returns the new run id."""
    try:
        return RUNLOG.start(cid)
    except Exception:  # noqa: BLE001 — logging must never break the pipeline
        return ""


def append_runlog(cid: str, entry: dict[str, Any]) -> None:
    """Append one entry to the active run (seq/run_id/ts assigned)."""
    RUNLOG.append(cid, entry)


def _calibration_path(cid: str, uid: str) -> Path:
    """Per-user calibration file: corrections stay private to each learner."""
    return course_dir(cid) / f"calibration_{uid}.json"


def _load_calibration(cid: str, uid: str) -> dict[str, Any]:
    return read_json(_calibration_path(cid, uid), {}) or {}


# ---- deleted sentences (course-wide, not per user) -------------------------
# This file is the single source of truth for hidden sentences. It is kept at
# course level so every learner sees the same list, and every entry carries a
# snapshot (text/start/end) so the restore dialog can show what was removed
# even after the lesson is regenerated. Deleting never touches lesson.json.
_DELETED_LOCK = threading.Lock()


def _deleted_path(cid: str) -> Path:
    return course_dir(cid) / "deleted_sentences.json"


def _load_deleted(cid: str) -> list[dict[str, Any]]:
    data = read_json(_deleted_path(cid), {}) or {}
    items = data.get("items")
    return items if isinstance(items, list) else []


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _atomic_replace(tmp: Path, path: Path) -> None:
    """os.replace with a short retry: on Windows, two concurrent replaces to
    the same destination can transiently fail with WinError 5 while the target
    is being swapped. Linux (the deploy target) never hits this."""
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.02 * (attempt + 1))


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # unique temp name per write: a fixed ".tmp" let two threads writing the
    # same target clobber each other's file between write and replace
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    _atomic_replace(tmp, path)


def new_course_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]


def _cleanup_course_intermediates(cid: str) -> None:
    """Delete regenerable pipeline intermediates once a course succeeded.

    Both directories are rebuilt from media.mp4 by ffmpeg on every (re)generate:
    - audio/      full.wav + segmented wav/mp3 parts (extract_audio in transcribe)
    - ocr_frames/ sampled frames f*.jpg (ocr.py); the recognized text already
      persists in source.json, so no model re-runs are needed to rebuild
    Never touches media.mp4, source.json, lesson.json, meta.json etc.
    """
    for name in ("audio", "ocr_frames"):
        shutil.rmtree(course_dir(cid) / name, ignore_errors=True)


def _sweep_stale_intermediates(max_age_days: int = 7) -> None:
    """T35: reclaim intermediates from dead runs at pipeline startup.

    Courses stuck in error/cancelled keep their audio/ + ocr_frames/ (the
    success path's _cleanup_course_intermediates never ran). After
    ``max_age_days`` they are regenerable junk — sweep them. NEVER touches
    media/, source.json, lesson.json, meta.json, gate_debug.json (the
    permanent record a failure diagnosis may still need).
    """
    cutoff = time.time() - max_age_days * 86400
    try:
        candidates = list(COURSES_DIR.iterdir())
    except OSError:
        return
    for d in candidates:
        if not d.is_dir():
            continue
        try:
            status = read_json(d / "status.json", {}) or {}
        except Exception:  # noqa: BLE001 — sweep is best-effort
            continue
        if status.get("stage") not in ("error", "cancelled"):
            continue
        try:
            updated = datetime.fromisoformat(str(status.get("updated_at") or ""))
            if updated.timestamp() > cutoff:
                continue
        except (ValueError, TypeError):
            continue
        for name in ("audio", "ocr_frames"):
            shutil.rmtree(d / name, ignore_errors=True)


def _capped_detail(detail: Any, limit: int = 200_000) -> Any:
    """Cap a runlog detail payload: a serialized payload above ``limit`` bytes
    is replaced by a truncation marker + preview, so one chatty entry can't
    bloat the JSONL log (and the frontend that renders it)."""
    try:
        blob = json.dumps(detail, ensure_ascii=False, default=str)
    except Exception:
        return {"_error": "detail not serializable"}
    if len(blob.encode("utf-8", "replace")) <= limit:
        return detail
    return {"_truncated": True, "_preview": blob[:2000]}


def set_stage(cid: str, stage: str, detail: str = "", progress: float | None = None,
              runlog: bool = True) -> None:
    """Update status.json (and, unless ``runlog=False``, the course runlog).

    Two kinds of writes go through here:

    * **milestones** — a stage starts/ends, a channel is skipped, an error is
      raised. ``runlog=True`` (default), always logged.
    * **in-stage ticks** — percentages coming from worker threads. Those pass
      ``runlog=False`` here and go through :func:`runlog_progress` instead, so
      the log gets real-time feedback without one line per worker callback.
    """
    # A course deleted mid-run must stay dead: never recreate its status.json.
    # The terminal "cancelled" write (from run_pipeline's handler) is a no-op
    # too — the directory is removed by the thread's finally block.
    if cid in _DELETED_COURSES:
        if stage != "cancelled":
            raise PipelineCancelled()
        return
    # serialize the read-modify-write on status.json: worker threads emit
    # progress callbacks concurrently and a torn update used to lose fields
    with _course_lock(cid):
        status = read_json(course_dir(cid) / "status.json", {}) or {}
        # disk-level kill switch: a cancelled status halts any further stage
        # writes (covers the restart-wipes-JOBS case where in-memory cancel
        # flags vanish)
        if status.get("stage") in ("cancelled",) and stage not in ("cancelled",):
            raise PipelineCancelled()
        new_progress = (round(max(0.0, min(1.0, progress)), 3)
                        if progress is not None else status.get("progress"))
        # A repeated heartbeat with the same stage/detail/percentage is not
        # new information; skip the full status.json rewrite. Milestones and
        # real progress changes still write immediately (tests rely on it).
        if not (status.get("stage") == stage and status.get("detail") == detail
                and new_progress == status.get("progress")):
            status.update({
                "stage": stage,
                "detail": detail,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "progress": new_progress,
            })
            write_json(course_dir(cid) / "status.json", status)
    if runlog:
        # per-course runlog: every stage transition lands here too (separate
        # lock — the course lock is not reentrant and is already held above)
        append_runlog(cid, {
            "stage": stage,
            "message": detail or stage,
            "detail": detail,
            "progress": status.get("progress"),
            "level": "error" if stage == "error" else ("warn" if stage == "cancelled" else "info"),
        })
    if stage in ("ready", "error", "cancelled"):
        # terminal state: seal the run so the history list shows its outcome
        try:
            RUNLOG.finish(cid, stage)
        except Exception:  # noqa: BLE001 — logging must never break the pipeline
            pass
        with _RUNLOG_TICK_LOCK:
            _RUNLOG_TICK_AT.pop(cid, None)
            _RUNLOG_TICK_LAST.pop(cid, None)
            _RUNLOG_TICK_PENDING.pop(cid, None)


# In-stage progress ticks DO reach the run log — the log view streams over SSE,
# so anything faster than a human can read is invisible on screen while still
# costing disk. 1.5s per course keeps the log feeling live without one line per
# worker callback (a 80-frame OCR pass would otherwise add 80 lines).
RUNLOG_TICK_MIN_GAP = 1.5
# A tick whose overall progress barely moved is noise, not news: 抽帧 advances
# ~0.002 per frame and the caption-band scan ~0.01 per heartbeat, so the 1.5s
# gate alone still printed a line every ~2s for minutes (30+ lines for one
# extraction pass). The log only records ticks that moved the bar by at least
# RUNLOG_TICK_STEP (or a stage change); the panel keeps every tick.
RUNLOG_TICK_STEP = 0.02
_RUNLOG_TICK_LOCK = threading.Lock()
_RUNLOG_TICK_AT: dict[str, float] = {}
# (cid) -> (stage, pct) of the last tick the log actually accepted.
_RUNLOG_TICK_LAST: dict[str, tuple[str, float]] = {}
# A tick suppressed by the rate limit is kept here (latest wins) and flushed
# right before the next tick that passes the gate. Dropping it entirely used
# to leave the log's last line BEHIND the live panel: the panel showed
# "字幕区域已定位…" while the log still read "已采样 11/12 帧".
# (cid) -> (timestamp, entry); a stale pending entry is discarded instead of
# flushed so old state can never leak into a much later run.
_RUNLOG_TICK_PENDING: dict[str, tuple[float, dict[str, Any]]] = {}


def runlog_progress(cid: str, stage: str, msg: str,
                    progress: float | None = None, level: str = "info") -> None:
    """Append one in-stage progress line, rate-limited per course.

    Two gates, cheapest first: a step gate (the bar must have moved
    RUNLOG_TICK_STEP since the last *logged* tick, or the stage changed) and
    the 1.5s time gate. Step-gated ticks are dropped, not deferred — they are
    noise by definition; time-gated ticks still go through the pending flush.
    """
    if not (msg or "").strip():
        return
    now = time.time()
    with _RUNLOG_TICK_LOCK:
        last = _RUNLOG_TICK_LAST.get(cid)
        if (last and last[0] == stage and progress is not None
                and abs(progress - last[1]) < RUNLOG_TICK_STEP):
            return
        _RUNLOG_TICK_LAST[cid] = (stage, progress if progress is not None
                                  else (last[1] if last else 0.0))
        if now - _RUNLOG_TICK_AT.get(cid, 0.0) < RUNLOG_TICK_MIN_GAP:
            _RUNLOG_TICK_PENDING[cid] = (now, {
                "stage": stage, "level": level, "message": msg,
                "detail": msg, "progress": progress,
            })
            return
        _RUNLOG_TICK_AT[cid] = now
        pending = _RUNLOG_TICK_PENDING.pop(cid, None)
    if (pending and now - pending[0] <= RUNLOG_TICK_MIN_GAP * 2
            and pending[1].get("message") != msg):
        append_runlog(cid, pending[1])
    append_runlog(cid, {
        "stage": stage, "level": level, "message": msg,
        "detail": msg, "progress": progress,
    })


def _progress_pair(cid: str, stage: str, lo: float, span: float) -> Callable[[float, str], None]:
    """Build a ``progress_cb`` for a pipeline stage.

    One callback, two sinks: the live panel (status.json bar + detail, every
    tick) and the run log (rate-limited, see ``runlog_progress``).
    """
    def cb(p: float, msg: str) -> None:
        pct = lo + span * p
        # panel first: a cancelled run raises here, before the log line is added
        set_stage(cid, stage, msg, pct, runlog=False)
        runlog_progress(cid, stage, msg, pct)
    return cb


def _fmt_dur(seconds: float) -> str:
    """9分11秒 / 42秒 — the unit a human reads faster than 551.0s."""
    total = int(round(float(seconds or 0)))
    if total < 60:
        return f"{total}秒"
    return f"{total // 60}分{total % 60:02d}秒"


def run_pipeline(cid: str, timeout_sec: int = 7200, channels: set[str] | None = None) -> None:
    """Background pipeline with a hard watchdog: if it hasn't finished in
    timeout_sec, mark the course errored so a hung API call can't stall forever.

    channels: subset of {"embedded", "ocr", "asr"} — which text channels to run.
    All requested channels run, then results are fused (best text wins per
    sentence, cross-checked across channels for accuracy). Default: all three.
    """
    import time as _time

    channels = channels or {"embedded", "ocr", "asr"}
    job = JOBS.get(cid)
    cdir = course_dir(cid)
    meta = read_json(cdir / "meta.json", {}) or {}
    media_path = Path(meta.get("media_path", ""))
    started = _time.time()
    _result: dict[str, Any] = {"done": False}
    # new run -> archive the previous run's per-course log; the run id makes
    # every archived run addressable by the API/UI
    _run_id = rotate_runlog(cid)
    if _run_id:
        try:
            _st = read_json(cdir / "status.json", {}) or {}
            _st["run_id"] = _run_id
            write_json(cdir / "status.json", _st)
        except Exception:  # noqa: BLE001 — best-effort marker
            pass
    # T35: dead runs (error/cancelled, older than 7 days) still hold their
    # audio/ + ocr_frames/ — sweep them once per run, never per course
    _sweep_stale_intermediates()

    def _watchdog() -> None:
        while not _result["done"] and _time.time() - started < timeout_sec:
            _time.sleep(20)
        if not _result["done"] and cid in JOBS:
            job = JOBS.get(cid)
            if job:
                job.cancelled = True
            status = read_json(cdir / "status.json", {}) or {}
            if status.get("stage") not in ("ready", "error", "cancelled"):
                set_stage(cid, "error", f"流水线超时（{timeout_sec // 60} 分钟），已中止")

    watchdog = threading.Thread(target=_watchdog, daemon=True)
    watchdog.start()
    try:
        try:
            cfg = load_config()
            # T36: every model call in this run appends a summary record here;
            # the fused-log entry carries it as detail for the course log UI
            cfg["_call_log"] = []

            # A2: normalize A/V stream duration mismatch BEFORE anything reads
            # the media clock. An mp4 muxed with a longer audio stream made
            # every derived timeline drift past the real picture (observed:
            # 1481 s of "timeline" on a 760 s video).
            set_stage(cid, "preparing", "校验媒体 A/V 时长一致性…", 0.02)
            try:
                norm_dur = normalize_media_duration(media_path)
            except Exception as norm_exc:  # noqa: BLE001 — best-effort guard
                set_stage(cid, "preparing", f"媒体时长校验失败: {norm_exc}", 0.02)
                norm_dur = 0.0
            if norm_dur > 0:
                # re-read before writing: the title may have been renamed in the
                # UI while this run was setting up, and `meta` is the snapshot
                # taken at the top of run_pipeline (writing it back would undo
                # that rename)
                meta["duration"] = norm_dur
                fresh_meta = read_json(cdir / "meta.json", {}) or meta
                fresh_meta["duration"] = norm_dur
                write_json(cdir / "meta.json", fresh_meta)
                set_stage(cid, "preparing",
                          f"媒体时长 {_fmt_dur(norm_dur)}，A/V 时长一致", 0.03)

            embedded_lines: list[dict[str, Any]] = []
            ocr_lines: list[dict[str, Any]] = []
            asr_segments: list[dict[str, Any]] = []

            n_steps = len(channels) + 1
            step = 0

            def _bump(msg: str, base: float) -> None:
                set_stage(cid, f"channels", msg, base)

            # 1. embedded subtitle track
            if "embedded" in channels:
                step += 1
                set_stage(cid, "subtitles", "提取内嵌字幕轨…", 0.05)
                embedded_lines = extract_subtitle_channel(media_path, cdir)
                if not embedded_lines:
                    set_stage(cid, "subtitles", "无字幕轨（可到「导入设置」配置 cookies 下载 CC 字幕）", 0.08)
                else:
                    _src = ("下载字幕" if embedded_lines[0].get("source") == "subtitle"
                            else "内嵌字幕轨")
                    set_stage(cid, "subtitles",
                              f"{_src} {len(embedded_lines)} 条", 0.08)

            # 2. ASR first: the transcript is the timeline backbone, and the
            # OCR sampling below is guided by where speech actually is
            # filetrans / Doubao need the engine to fetch the audio itself:
            # build a signed, expiring media URL against the configured
            # public host (token IS the credential — no session involved)
            audio_url = ""
            _ap = get_provider_cfg(cfg, "asr")
            _kind = _ap.get("kind") or "openai"
            # 提交方式没有默认值。腾讯云的「切段直传」和「整段 URL 识别」在
            # 成本、并发、失败行为上都不同，替用户选一个等于替他做决定 ——
            # 缺了就报错并点名这一项，让他去设置页显式选一次。
            _mode = str(cfg.get("asr_mode") or "").strip().lower()
            if _kind == "tencent" and _mode not in ("segmented", "filetrans"):
                raise RuntimeError(
                    "语音转写方式未配置：请在「转写设置」页选择「切段直传」"
                    "或「整段 URL 识别」")
            _needs_url = (_kind == "doubao") or (
                _kind == "tencent" and _mode == "filetrans")
            if "asr" in channels and _needs_url:
                _mid = str(meta.get("material_id") or "")
                _pub = str(cfg.get("public_base_url") or "").strip().rstrip("/")
                if _mid and _pub:
                    _exp = int(time.time()) + 3600
                    audio_url = (f"{_pub}/media/{_mid}/audio.mp3"
                                 f"?token={_media_token(_mid, _exp)}&e={_exp}")
                elif _ap.get("kind") == "doubao":
                    raise RuntimeError(
                        "豆包录音文件识别需要公网回调域名：请在「转写设置」页配置"
                        "公网回调域名（如 Tailscale Funnel 地址）")
                else:
                    # 腾讯云选了整段 URL 却没填域名：不再静默降级，否则用户
                    # 以为自己用的是 URL 模式，实际跑的是切段
                    raise RuntimeError(
                        "已选择「整段 URL 识别」但未配置公网回调域名："
                        "请在「转写设置」页填写公网回调域名（如 Tailscale Funnel 地址）")
            if "asr" in channels:
                step += 1
                # name what is about to run: "which engine/region is this using"
                # is the first question when the stage sits here for minutes
                _ap = get_provider_cfg(cfg, "asr")
                _kind = _ap.get("kind") or "openai"
                if _kind == "tencent":
                    _engines = ([m for m in (cfg.get("asr_models") or []) if m]
                                or ([cfg["asr_model"]] if cfg.get("asr_model") else []))
                    _eng_head = _engines[0] if _engines else "?"
                    _eng_more = f" 等{len(_engines)}个引擎" if len(_engines) > 1 else ""
                    _asr_label = (f"腾讯云 · {_eng_head}{_eng_more}"
                                  f" · {_ap.get('region') or '?'}")
                elif _kind == "doubao":
                    _asr_label = "豆包"
                else:
                    _asr_label = (cfg.get("asr_model") or "").strip() or "未指定模型"
                _asr_workers = max(1, int(cfg.get("asr_workers") or 4))
                _asr_mode_label = ("整段 URL 识别" if audio_url else
                                   ("切段直传" if _kind == "tencent" else "兼容接口直传"))
                set_stage(cid, "transcribing", f"调用转写 API 中…（{_asr_label} · {_asr_mode_label} · 并发 {_asr_workers}）", 0.15)
                asr_segments = transcribe(
                    media_path,
                    cfg=cfg,
                    workdir=cdir,
                    progress_cb=_progress_pair(cid, "transcribing", 0.15, 0.55),
                    # milestones (task id, completion, failure) go through
                    # set_stage so they inherit the current percentage
                    note_cb=lambda msg: set_stage(cid, "transcribing", msg),
                    should_cancel=lambda: bool(job and job.cancelled),
                    workers=_asr_workers,
                    audio_url=audio_url,
                )
                # T36: one completion summary for the whole ASR stage
                append_runlog(cid, {
                    "stage": "transcribing", "level": "info",
                    "message": f"转写完成：{len(asr_segments)} 段",
                    "progress": 0.7,
                })

            # 3. OCR burned-in subtitles (video only) — ASR-guided sampling:
            #    one frame per spoken sentence (text cross-check) plus dense
            #    sampling in silent stretches (captions without speech).
            #    An existing embedded / downloaded subtitle track always wins:
            #    OCR would add vision cost for zero fusion value. Without a
            #    track, six ASR-aligned frames first decide whether the picture
            #    has hard captions at all; a clean video skips the expensive
            #    channel entirely.
            if "ocr" in channels and meta.get("kind") == "video":
                _embedded_src = ""
                if embedded_lines:
                    _embedded_src = ("下载字幕"
                                     if embedded_lines[0].get("source") == "subtitle"
                                     else "内嵌字幕轨")
                if _embedded_src:
                    set_stage(cid, "ocr", f"{_embedded_src}已就绪，跳过 OCR 通道", 0.72)
                    log_event("runtime", f"{_embedded_src}已就绪，跳过 OCR 通道",
                              course_id=cid)
                else:
                    set_stage(cid, "ocr", "快速检测画面硬字幕…", 0.70)
                    _has_hard_subs = True
                    try:
                        _has_hard_subs = probe_burned_in_subtitles(
                            media_path, cdir, cfg,
                            speech_spans=asr_segments,
                            should_cancel=lambda: bool(job and job.cancelled),
                        )
                    except PipelineCancelled:
                        raise
                    except Exception as probe_exc:  # noqa: BLE001
                        # Unknown is not "no": fall back to the full pass
                        # rather than silently losing captions.
                        log_event("runtime", f"画面硬字幕预检失败，改跑完整 OCR: {probe_exc}",
                                  course_id=cid, level="warn")
                    if not _has_hard_subs:
                        set_stage(cid, "ocr", "未检测到画面硬字幕，跳过 OCR 通道", 0.9)
                        log_event("runtime", "未检测到画面硬字幕，跳过 OCR 通道",
                                  course_id=cid)
                    else:
                        step += 1
                        _ocr_workers = max(1, int(cfg.get("ocr_workers") or 6))
                        _ocr_interval = max(0.5, float(cfg.get("ocr_interval") or 1.0))
                        # the configured cap can be too sparse for a long video
                        # (80 frames on 12:40 = one frame every 9.5 s); the floor
                        # is one frame per 3 s. Both numbers are logged.
                        _ocr_configured = int(cfg.get("ocr_max_frames") or 80)
                        _ocr_budget = effective_frame_budget(
                            float(meta.get("duration") or 0), _ocr_configured)
                        _ocr_budget_note = (
                            f"预算 {_ocr_budget} 帧"
                            + (f"（配置 {_ocr_configured} 帧，按片长补到每 3s 一帧）"
                               if _ocr_budget > _ocr_configured else "")
                        )
                        set_stage(cid, "ocr",
                                  f"检测到画面硬字幕，OCR 识别中…（{_ocr_budget_note}"
                                  f" · 并发 {_ocr_workers}"
                                  f" · 静音段每 {_ocr_interval:.1f}s 一帧）", 0.72)
                        try:
                            ocr_lines = extract_ocr_subtitles(
                                media_path, cdir, cfg,
                                progress_cb=_progress_pair(cid, "ocr", 0.72, 0.18),
                                should_cancel=lambda: bool(job and job.cancelled),
                                workers=_ocr_workers,
                                interval=_ocr_interval,
                                speech_spans=asr_segments,
                            )
                        except Exception as ocr_exc:  # noqa: BLE001 — OCR is best-effort
                            set_stage(cid, "ocr", f"OCR 失败: {ocr_exc}", 0.9)
                            ocr_lines = []
                        append_runlog(cid, {
                            "stage": "ocr", "level": "info",
                            "message": f"OCR 完成：{len(ocr_lines)} 条字幕",
                            "progress": 0.9,
                        })

            # 4. fusion: the audio owns the timeline, the captions own the
            #    words (pipeline/align.py::_fuse_asr_anchored). Embedded track
            #    beats OCR when it exists, so only one cue set is passed in.
            log_event("runtime", f"通道结果：字幕轨 {len(embedded_lines)} 条 / OCR {len(ocr_lines)} 条 / ASR {len(asr_segments)} 段",
                      course_id=cid)
            set_stage(cid, "aligning", f"融合 {len(embedded_lines) + len(ocr_lines)} 条字幕 + {len(asr_segments)} 段转写…", 0.9)
            segments = fuse(asr_segments, embedded_lines, ocr_lines, cfg=cfg)
            # alignment stats: how many cues actually spoke to a sentence, and
            # how far the caption track drifts from the audio. A large drift
            # is the first thing to look at when captions "didn't help".
            _fuse = cfg.get("_fuse_stats") or {}
            _lag_note = ""
            if _fuse.get("cues"):
                _lag_note = (f"，字幕匹配 {_fuse.get('matched', 0)}/{_fuse['cues']} 条"
                             f"，相对音频中位偏差 {float(_fuse.get('drift') or 0):+.1f}s")
                log_event("runtime",
                          f"融合对齐：{_fuse.get('matched', 0)}/{_fuse['cues']} 条字幕对上句子，"
                          f"中位偏差 {float(_fuse.get('drift') or 0):+.1f}s，"
                          f"未确定 {_fuse.get('uncertain', 0)} 句",
                          course_id=cid)
            if _fuse.get("arbiter_total"):
                log_event("runtime",
                          f"歧义仲裁：共 {_fuse['arbiter_total']} 句，"
                          f"LLM 判定 {_fuse.get('arbiter_llm', 0)} 句，"
                          f"规则兜底 {_fuse.get('arbiter_fallback', 0)} 句",
                          course_id=cid)
            # T36: fused summary carries the channel output + per-call API
            # records as structured detail (frontend renders it in a dialog)
            append_runlog(cid, {
                "stage": "fused", "level": "info",
                "message": (f"融合完成：{len(segments)} 句"
                            f"（字幕轨 {len(embedded_lines)} / OCR {len(ocr_lines)} / ASR {len(asr_segments)}"
                            f"{_lag_note}）"),
                "detail": _capped_detail({
                    "embedded": embedded_lines,
                    "ocr": ocr_lines,
                    "asr": [{"start": s.get("start"), "end": s.get("end"), "text": s.get("text")}
                            for s in asr_segments],
                    "fuse": _fuse,
                    "api_calls": cfg.get("_call_log") or [],
                }),
                "progress": 0.9,
            })

            # final timeline guard: the fused segments must sit on the real
            # media clock. Never trust sum-of-durations here — overlapping
            # sentences once inflated meta.duration to ~2x the real length
            # (observed: 1481 s "duration" for a 12:40 video).
            media_dur = probe_duration(media_path) or float(meta.get("duration") or 0)
            segments = sanitize_segments(segments, media_dur)

            # A4 end-to-end gate: the LAST check before anything touches disk.
            # A broken timeline (negative starts, over-length sentences,
            # collapsed/overlapping order, sentences not covering the detected
            # speech) fails the course loudly instead of shipping garbage to
            # the UI. speech_spans keeps vlogs with long silent B-roll from
            # being judged against the whole runtime.
            gate_ok, gate_reason = validate_timeline(
                segments, media_dur, speech_spans=asr_segments)
            if not gate_ok:
                # permanent failure evidence: the violating fused timeline plus
                # every channel's raw input, so a live failure can be diagnosed
                # without re-running ASR. Lives in the course dir -> removed
                # together with the course.
                try:
                    write_json(cdir / "gate_debug.json", {
                        "reason": gate_reason,
                        "media_duration": media_dur,
                        "channels": sorted(channels),
                        "fused": segments,
                        "channel_inputs": {
                            "asr": asr_segments,
                            "embedded": embedded_lines,
                            "ocr": ocr_lines,
                        },
                    })
                except Exception:  # noqa: BLE001 — the dump must not mask the gate error
                    pass
                raise RuntimeError(f"时间戳终检未通过，课程不落盘: {gate_reason}")
            write_json(cdir / "source.json", {"segments": segments})

            # 3. lesson generation
            lesson = generate_lesson(
                segments,
                cfg=cfg,
                progress_cb=_progress_pair(cid, "generating", 0.92, 0.07),
                should_cancel=lambda: bool(job and job.cancelled),
            )
            write_json(cdir / "lesson.json", lesson)
            # a freshly generated lesson has new sentence ids; old deletions
            # would point at the wrong rows, so a regenerate resets the list
            with _DELETED_LOCK:
                write_json(_deleted_path(cid), {"items": []})

            # keep the probed media duration — it is the playback clock the
            # frontend uses; summing sentence durations double-counts overlaps
            if media_dur <= 0:
                media_dur = sum((s.get("end", 0) - s.get("start", 0)) for s in segments)
            # re-read meta instead of writing the snapshot loaded before the
            # run: a rename issued while generating must survive the write
            fresh_meta = read_json(cdir / "meta.json", {}) or meta
            if media_dur > 0:
                fresh_meta["duration"] = media_dur
            write_json(cdir / "meta.json", fresh_meta)
            set_stage(cid, "ready", "课程生成完成", 1.0)
            # success is a terminal state: reclaim the regenerable intermediates
            # (audio/ + ocr_frames/, 300-400MB per course)
            _cleanup_course_intermediates(cid)
            log_event("pipeline", f"课程生成完成", course_id=cid,
                      run_id=_run_id,
                      detail=f"通道: {sorted(channels)}, 句子数: {len(segments)}")
        except PipelineCancelled:
            prog = (read_json(cdir / "status.json", {}) or {}).get("progress", 0)
            set_stage(cid, "cancelled", "任务已取消", prog)
            log_event("pipeline", "课程生成被取消", course_id=cid, run_id=_run_id,
                      level="warn")
        except Exception as exc:  # noqa: BLE001 — surface any pipeline failure to the UI
            set_stage(cid, "error", f"{type(exc).__name__}: {exc}")
            log_event("pipeline", f"课程生成失败: {type(exc).__name__}", course_id=cid,
                      run_id=_run_id,
                      detail=traceback.format_exc(), level="error")
    finally:
        _result["done"] = True
        with JOBS_LOCK:
            if cid in _DELETED_COURSES:
                # deferred delete requested while this run was alive
                _DELETED_COURSES.discard(cid)
                shutil.rmtree(course_dir(cid), ignore_errors=True)
                db.delete_course_grants(cid)
            JOBS.pop(cid, None)


from pipeline.subtitles import display_cues, extract_subtitle_channel  # noqa: E402
from pipeline.ocr import (  # noqa: E402
    effective_frame_budget, extract_ocr_subtitles,
    probe_burned_in_subtitles,
)
from pipeline import fetcher  # noqa: E402


# ---------------------------------------------------------------- API: config

@app.get("/api/config")
def get_config():
    return _masked_config(load_config())


# ---------------------------------------------------------------- platform cookies
# Admin-only through _ADMIN_PREFIXES.  Values are write-only: the status
# endpoint returns counts/domains/timestamps, never a cookie value.

@app.get("/api/cookies")
def list_cookies():
    return {"platforms": cookies_mod.status_all()}


@app.put("/api/cookies/{platform}")
async def save_cookie(platform: str, request: Request):
    if platform not in cookies_mod.PLATFORMS:
        raise HTTPException(404, "未知平台")
    try:
        body = await request.json()
    except Exception:
        body = {}
    text = body.get("text") or body.get("content") or ""
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "请粘贴 Cookie 内容")
    try:
        st = cookies_mod.save(platform, text)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # audit only metadata — never the cookie value itself
    _audit(request, "action", f"更新 {st['label']} Cookies（{st['count']} 条）")
    return {"ok": True, "status": st}


@app.delete("/api/cookies/{platform}")
def delete_cookie(platform: str, request: Request):
    if platform not in cookies_mod.PLATFORMS:
        raise HTTPException(404, "未知平台")
    label = cookies_mod.PLATFORMS[platform]["label"]
    existed = cookies_mod.delete(platform)
    if existed:
        _audit(request, "action", f"清除 {label} Cookies")
    return {"ok": True, "deleted": existed}


# Which provider kinds a role can actually drive. chat / vision always go
# through the OpenAI-compatible /chat/completions path (groq speaks it too, it
# is only *documented* as an ASR provider); asr additionally supports the two
# cloud channels that read the signed credentials and ignore the model name.
OPENAI_COMPATIBLE_KINDS = frozenset({"openai", "groq"})
ROLE_KINDS: dict[str, frozenset[str]] = {
    "chat": OPENAI_COMPATIBLE_KINDS,
    "vision": OPENAI_COMPATIBLE_KINDS,
    "asr": OPENAI_COMPATIBLE_KINDS | {"tencent", "doubao"},
}
ROLE_LABEL = {"chat": "翻译与精讲", "asr": "语音转写", "vision": "画面字幕 OCR"}


def _pick_role_provider(providers: list[dict[str, Any]], role: str) -> str:
    """First provider in list order whose kind the role can use ("" if none)."""
    kinds = ROLE_KINDS[role]
    return next((p["id"] for p in providers
                 if (p.get("kind") or "openai") in kinds), "")


@app.put("/api/config")
async def put_config(request: Request):
    body = await request.json()
    cfg = load_config()
    if isinstance(body.get("providers"), list):
        stored = {p["id"]: p for p in cfg.get("providers", [])}
        incoming = []
        for p in body["providers"]:
            pid = p.get("id") or uuid.uuid4().hex[:8]
            kind = p.get("kind") or "openai"
            prev = stored.get(pid, {})
            entry: dict[str, Any] = {
                "id": pid,
                "name": p.get("name", "未命名"),
                "base_url": p.get("base_url", ""),
                # absent = keep, "" = clear, our own masked form = keep
                "api_key": _merge_secret(p.get("api_key"), prev.get("api_key", "")),
            }
            # Signed-credential kinds carry dedicated fields instead of a
            # bearer base_url; the secrets obey the same keep/clear/overwrite
            # rules as api_key, so a blank value really clears it.
            if kind == "tencent":
                entry["kind"] = "tencent"
                entry["base_url"] = ""
                entry["secret_id"] = _merge_secret(
                    p.get("secret_id"), prev.get("secret_id", ""))
                entry["secret_key"] = _merge_secret(
                    p.get("secret_key"), prev.get("secret_key", ""))
                # absent = keep, "" = clear — the same contract as api_key.
                # The old `p.get(f) or prev.get(f)` fallback resurrected a
                # stored value, so a saved value could never be un-set.
                # `engine` is not part of a provider: engines are a multi-select
                # pool in global_models, referenced by asr_models.
                for f in ("app_id", "region"):
                    if f in p:
                        entry[f] = str(p[f] or "").strip()
                    else:
                        entry[f] = prev.get(f, "")
            elif kind == "doubao":
                entry["kind"] = "doubao"
                entry["base_url"] = ""      # endpoint is fixed in doubao_asr
                entry["app_id"] = p.get("app_id") or prev.get("app_id", "")
            elif kind == "groq":
                # Groq is OpenAI-compatible; keep the kind so the UI card survives
                # round-trips. The Base URL is NOT filled in for the user — same
                # absent=keep / ""=clear contract as the tencent fields below.
                entry["kind"] = "groq"
                if "base_url" in p:
                    entry["base_url"] = str(p["base_url"] or "").strip()
                else:
                    entry["base_url"] = prev.get("base_url", "")
            else:
                entry["kind"] = "openai"
            incoming.append(entry)
        cfg["providers"] = incoming
        live_ids = {p["id"] for p in incoming}
        # Repair every role pick whose provider is gone — vision was never
        # repaired before, and picking by kind (not by position) means a chat
        # role never lands on the tencent entry that was added last.
        for role in ("chat", "asr", "vision"):
            key = f"{role}_provider"
            requested = body.get(key) if key in body else (cfg.get(key) or "")
            if requested in live_ids:
                cfg[key] = requested
                continue
            if key in body and requested:
                # the caller just named a provider that is not in the list it
                # is sending: make it pick again instead of silently guessing
                raise HTTPException(
                    400, f"「{ROLE_LABEL[role]}」所选提供商已不存在，请重新选择")
            cfg[key] = _pick_role_provider(incoming, role)
    # OCR 抽帧配置：值不合法就点名拒绝，绝不静默改成默认
    if "ocr_extract_mode" in body and body["ocr_extract_mode"] not in ("single_pass", "seek"):
        raise HTTPException(400, "抽帧方式只能是 单遍解码出帧（single_pass）或 逐帧 seek（seek）")
    if "ocr_extract_threads" in body:
        try:
            body["ocr_extract_threads"] = max(1, min(8, int(body["ocr_extract_threads"])))
        except (TypeError, ValueError):
            raise HTTPException(400, "抽帧解码线程数必须是 1-8 的整数")
    for k in ("asr_provider", "chat_provider", "vision_provider", "asr_model", "chat_model", "vision_model",
              "chat_models", "asr_models", "vision_models", "global_models",
              "model_catalog",
              "asr_mode", "public_base_url",
              "ocr_workers", "ocr_interval", "asr_workers", "translate_workers",
              "ocr_scene_threshold", "ocr_max_frames", "ocr_min_change_gap",
              "ocr_extract_mode", "ocr_extract_threads",
              "cache_enabled",
              "backup_enabled", "backup_time", "backup_keep", "backup_include_media"):
        if k in body:
            cfg[k] = body[k]
    # A chat / vision pick must be an OpenAI-compatible provider: a tencent or
    # doubao entry has no base_url, so every call would fail at request time.
    providers_now = cfg.get("providers") or []
    for role in ("chat", "vision"):
        key = f"{role}_provider"
        pid = cfg.get(key) or ""
        prov = next((p for p in providers_now if p.get("id") == pid), None)
        if not prov or (prov.get("kind") or "openai") in OPENAI_COMPATIBLE_KINDS:
            continue
        if key in body:                     # submitted deliberately -> refuse
            raise HTTPException(
                400,
                f"「{ROLE_LABEL[role]}」不能选用腾讯云/豆包这类语音识别提供商，"
                "请改选 OpenAI 兼容的 API")
        repaired = _pick_role_provider(providers_now, role)   # stale data: fix it
        cfg[key] = repaired
        _audit(request, "action", f"「{ROLE_LABEL[role]}」的提供商不可用，已自动改选",
               detail=f"{pid} -> {repaired or '(空)'}", level="warn")
    # keep "the first selected model" and the single-model field in sync so
    # every pipeline path (multi or single) sees the same primary
    for role in ("chat", "asr", "vision"):
        list_key, single_key = f"{role}_models", f"{role}_model"
        if isinstance(body.get(list_key), list):
            picks = [m for m in body[list_key] if m]
        else:
            picks = [m for m in (cfg.get(list_key) or []) if m]
            single = body.get(single_key)
            if single and single not in picks:
                picks.insert(0, single)     # 只给单模型的调用方：主模型进第一位
        # only prune against the pool when we actually know the pool; an empty
        # pool means "never fetched", not "nothing allowed"
        pid = cfg.get(f"{role}_provider") or ""
        pool = (cfg.get("global_models") or {}).get(pid) or []
        if pool:
            picks = [m for m in picks if m in pool]
        cfg[list_key] = picks
        cfg[single_key] = picks[0] if picks else ""
    save_config(cfg)
    changed = [k for k in body if k in DEFAULT_CONFIG]
    _audit(request, "action", "修改模型/系统配置", detail="字段: " + ", ".join(changed[:10]))
    return {"ok": True}


@app.get("/api/config/models")
async def list_models(request: Request, provider_id: str = ""):
    """Fetch the model list from a provider (default: active chat provider)."""
    import httpx

    cfg = load_config()
    pid = provider_id or cfg.get("chat_provider") or (cfg["providers"][0]["id"] if cfg.get("providers") else "")
    prov = next((p for p in cfg.get("providers", []) if p.get("id") == pid), None)
    if prov is None:
        raise HTTPException(400, "provider 不存在")
    base = (prov.get("base_url") or "").rstrip("/")
    headers = {"Authorization": f"Bearer {prov.get('api_key', '')}"}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{base}/models", headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"连接失败: {exc}")
    if r.status_code != 200:
        raise HTTPException(502, f"获取模型列表失败 HTTP {r.status_code}: {r.text[:200]}")
    # a gateway that answers 200 with an HTML error page used to blow up inside
    # r.json() and surface as an opaque 500 — say what actually came back
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001 — non-JSON body
        raise HTTPException(502, "返回内容不是 OpenAI 兼容的模型列表: " + (r.text or "")[:200])
    data = payload.get("data", []) if isinstance(payload, dict) else []
    if not isinstance(data, list):
        raise HTTPException(502, "返回内容不是 OpenAI 兼容的模型列表: " + (r.text or "")[:200])
    ids = [m.get("id") for m in data if isinstance(m, dict) and m.get("id")]
    # Persist the fetched catalog for the dropdown (works after restart /
    # offline) and replace the previous catalog wholesale. This is browsing
    # data only: the curated global_models pool is untouched — fetching must
    # not quietly "add" anything; the user ticks what they want.
    catalog = dict(cfg.get("model_catalog") or {})
    catalog[pid] = ids
    cfg["model_catalog"] = catalog
    save_config(cfg)
    _audit(request, "action", "获取模型列表", detail=f"provider={pid} models={len(ids)}")
    # tag each model with what it can do so the UI can show a capability chip
    from pipeline.model_kind import classify_many
    return {"models": ids, "caps": classify_many(ids), "catalog": ids}



@app.delete("/api/config/model_health")
async def clear_model_health(model: str = "", provider_id: str = ""):
    """Forget failed-model marks (one model, one provider, or everything)."""
    removed = health_mod.clear(model=model, provider_id=provider_id)
    return {"ok": True, "removed": removed, "model_health": health_mod.snapshot()}


@app.post("/api/config/test_provider")
async def test_provider(request: Request):
    """Probe a single provider with the values currently being edited (unsaved ok).

    Body: {provider_id?, base_url, api_key?}. Checks reachability + auth by
    listing the provider's models; returns 200 with ok=false on failure.
    """
    import httpx

    try:
        body = await request.json()
    except Exception:
        body = {}
    base = (body.get("base_url") or "").strip().rstrip("/")
    key = (body.get("api_key") or "").strip()
    pid = body.get("provider_id") or ""

    # Tencent: verify the signed credentials instead of listing models
    if (body.get("kind") or "") == "tencent":
        from pipeline import tencent_asr
        stored = next((p for p in load_config().get("providers", []) if p.get("id") == pid), None) or {}
        sid = (body.get("secret_id") or "").strip()
        sk = (body.get("secret_key") or "").strip()
        if "*" in sid or not sid:
            sid = stored.get("secret_id", "")
        if "*" in sk or not sk:
            sk = stored.get("secret_key", "")
        if not sid or not sk:
            return {"ok": False, "detail": "请填写 SecretId 与 SecretKey"}
        region = (body.get("region") or stored.get("region") or "").strip()
        if not region:
            return {"ok": False, "detail": "请先选择地域"}
        ok, detail = await asyncio.to_thread(tencent_asr.test_connection, sid, sk, region)
        return {"ok": ok, "count": 0, "detail": detail}

    # Doubao: verify via a quota-free parameter-error probe (see doubao_asr)
    if (body.get("kind") or "") == "doubao":
        from pipeline import doubao_asr
        stored = next((p for p in load_config().get("providers", []) if p.get("id") == pid), None) or {}
        ak = (body.get("api_key") or "").strip()
        if "*" in ak or not ak:
            ak = stored.get("api_key", "")
        app_id = (body.get("app_id") or "").strip() or stored.get("app_id", "")
        ok, detail = await asyncio.to_thread(doubao_asr.test_connection, app_id, ak)
        return {"ok": ok, "count": 0, "detail": detail}

    if not base:
        return {"ok": False, "detail": "请填写 Base URL"}
    # masked / empty key -> fall back to the stored key for this provider
    if "*" in key or not key:
        stored = next((p for p in load_config().get("providers", []) if p.get("id") == pid), None)
        if stored:
            key = stored.get("api_key", "")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "detail": f"连接失败: {exc}"}
    if r.status_code != 200:
        return {"ok": False, "detail": f"HTTP {r.status_code}: {r.text[:200]}"}
    try:
        ids = [m.get("id") for m in r.json().get("data", []) if m.get("id")]
    except Exception:  # noqa: BLE001
        return {"ok": False, "detail": "返回内容不是 OpenAI 兼容的模型列表"}
    return {"ok": True, "count": len(ids), "models": ids[:20]}


@app.post("/api/config/test_model")
async def test_model(request: Request):
    """Test one specific model of one provider (saved values).

    Body: {provider_id, model, kind: chat|asr|vision}. Returns
    {ok, elapsed_ms, detail}; failure is 200 with ok=false so the run log
    can show the reason. Records a health mark either way.
    """
    import asyncio
    import base64
    import struct
    import time as _time
    import wave as _wave
    import io as _io

    import httpx

    body = await request.json()
    pid = body.get("provider_id") or ""
    model = (body.get("model") or "").strip()
    kind = body.get("kind") or "chat"
    # "auto" (or anything unknown) infers the type from the model name so the
    # test button works for ASR models too — probing an ASR model through
    # /chat/completions always returns "Model does not exist"
    if kind not in ("chat", "asr", "vision"):
        from pipeline.model_kind import classify
        info = classify(model)
        if not info["testable"]:
            return {"ok": False, "elapsed_ms": 0,
                    "detail": f"该模型属于「{info['label']}」，无法用连通性测试验证"}
        # multimodal models answer chat/completions, so probe them as chat
        kind = "asr" if info["kind"] == "asr" else (
            "vision" if info["kind"] == "vision" else "chat")
    cfg = load_config()
    prov = next((p for p in cfg.get("providers", []) if p.get("id") == pid), None)
    if prov is None:
        return {"ok": False, "elapsed_ms": 0, "detail": "provider 不存在"}
    if not model:
        return {"ok": False, "elapsed_ms": 0, "detail": "请填写模型名"}
    base = (prov.get("base_url") or "").rstrip("/")
    headers = {"Authorization": f"Bearer {prov.get('api_key', '')}"}

    def _silent_wav_b64(seconds: float = 1.0, rate: int = 16000) -> str:
        buf = _io.BytesIO()
        with _wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(b"\x00\x00" * int(rate * seconds))
        return base64.b64encode(buf.getvalue()).decode()

    from pipeline.transcribe import _native_url, mode_for_model
    asr_mode = mode_for_model(model, base)

    t0 = _time.time()
    ok, detail = False, ""
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            if kind == "asr":
                if asr_mode == "native":
                    # native ASR rejects synthetic audio (silence/tone -> HTTP 400
                    # with an empty body), so probe with a tiny real-speech clip
                    from pipeline.probe_audio import PROBE_AUDIO_B64, PROBE_FORMAT, PROBE_SAMPLE_RATE
                    r = await client.post(
                        _native_url(base),
                        headers={**headers, "Content-Type": "application/json"},
                        json={
                            "model": model,
                            "input": {"messages": [{"role": "user", "content": [
                                {"audio": f"data:audio/{PROBE_FORMAT};base64,{PROBE_AUDIO_B64}"},
                            ]}]},
                            "parameters": {"format": PROBE_FORMAT, "sample_rate": PROBE_SAMPLE_RATE},
                        },
                    )
                    ok = r.status_code == 200 and isinstance((r.json() or {}).get("output"), dict)
                    if ok:
                        has_ts = "words" in ((r.json().get("output") or {}).get("sentence") or {})
                        detail = "✓ 原生接口可用" + ("，返回逐词时间戳" if has_ts else "（无时间戳）")
                elif asr_mode == "chat":
                    wav_b64 = _silent_wav_b64()
                    r = await client.post(f"{base}/chat/completions", headers=headers, json={
                        "model": model, "max_tokens": 16,
                        "messages": [{"role": "user", "content": [
                            {"type": "input_audio", "input_audio": {"data": wav_b64, "format": "wav"}},
                            {"type": "text", "text": "转写这段音频"},
                        ]}],
                    })
                    ok = r.status_code == 200 and "choices" in (r.json() if r.status_code == 200 else {})
                else:
                    # whisper-style /audio/transcriptions. Send the real-speech
                    # clip: some providers reject pure silence, and a text-only
                    # response still proves the endpoint works.
                    from pipeline.probe_audio import (
                        PROBE_AUDIO_B64, PROBE_FORMAT, PROBE_SAMPLE_RATE,
                    )
                    import base64 as _b64
                    raw = _b64.b64decode(PROBE_AUDIO_B64)
                    r = await client.post(
                        f"{base}/audio/transcriptions", headers=headers,
                        files={"file": (f"probe.{PROBE_FORMAT}", raw, f"audio/{PROBE_FORMAT}")},
                        data={"model": model, "response_format": "json"},
                    )
                    ok = r.status_code == 200
                    if ok:
                        try:
                            txt = (r.json() or {}).get("text", "")
                        except Exception:  # noqa: BLE001
                            txt = r.text
                        detail = f"✓ 可用（返回 {len(str(txt))} 字符）"
                if not ok:
                    body_txt = r.text.strip()
                    detail = f"HTTP {r.status_code}: {body_txt[:200]}"
                    if r.status_code == 400 and body_txt in ("", "{}"):
                        detail = ("HTTP 400（空错误体）：该模型在当前工作空间不可调用。"
                                  f"当前模型 {model} 按 {asr_mode} 模式调用失败，"
                                  "请确认模型名与该业务空间地域匹配。")
                    elif r.status_code == 403:
                        detail = (f"HTTP 403：API Key 无此模型权限，或该模型的免费额度已用尽"
                                  f"（{body_txt[:150]}）")
                    elif r.status_code == 404:
                        detail = f"HTTP 404：模型不存在或未开通（{r.text[:150]}）"
            elif kind == "vision":
                # 1x1 red pixel PNG
                png = base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
                r = await client.post(f"{base}/chat/completions", headers=headers, json={
                    "model": model, "max_tokens": 8, "temperature": 0,
                    "messages": [{"role": "user", "content": [
                        {"type": "text", "text": "这张图是什么颜色？只回答一个词。"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                    ]}],
                })
                ok = r.status_code == 200 and "choices" in (r.json() if r.status_code == 200 else {})
                if not ok:
                    detail = f"HTTP {r.status_code}: {r.text[:200]}"
            else:
                r = await client.post(f"{base}/chat/completions", headers=headers, json={
                    "model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1,
                })
                ok = r.status_code == 200
                if not ok:
                    detail = f"HTTP {r.status_code}: {r.text[:200]}"
    except Exception as exc:  # noqa: BLE001
        detail = f"连接失败: {exc}"

    elapsed = int((_time.time() - t0) * 1000)
    try:
        from pipeline import health as health_mod
        health_mod.note(pid, model, ok, detail[:160] if not ok else "")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": ok, "elapsed_ms": elapsed, "detail": detail}


# ---------------------------------------------------------------- API: backup

BACKUPS_DIR = DATA_DIR / "backups"


def run_auto_backup() -> None:
    try:
        backup_mod.create_backup(DATA_DIR, BACKUPS_DIR, note="auto",
                                 include_media=bool(load_config().get("backup_include_media", True)))
        run_retention()
    except Exception:  # noqa: BLE001 — backups must never crash the app
        pass


def run_retention() -> None:
    keep = max(1, int(load_config().get("backup_keep") or 3))
    archives = sorted(BACKUPS_DIR.glob("deepread-backup-*.zip"), reverse=True)
    for old in archives[keep:]:
        old.unlink(missing_ok=True)


def _backup_scheduler() -> None:
    """Daily auto-backup thread. Sleeps in short increments; checks the wall clock."""
    last_run_date = None
    while True:
        try:
            cfg = load_config()
            if cfg.get("backup_enabled"):
                hh, mm = (cfg.get("backup_time") or "04:00").split(":")[:2]
                now = datetime.now()
                target_h, target_m = int(hh) % 24, int(mm) % 60
                if now.hour == target_h and now.minute == target_m:
                    today = now.strftime("%Y-%m-%d")
                    if last_run_date != today:
                        last_run_date = today
                        run_auto_backup()
        except Exception:  # noqa: BLE001
            pass
        threading.Event().wait(30)


@app.get("/api/backups")
def list_backups():
    return backup_mod.list_backups(BACKUPS_DIR)


@app.post("/api/backups/create")
def create_backup_now(request: Request):
    path = backup_mod.create_backup(DATA_DIR, BACKUPS_DIR, note="manual",
                                    include_media=bool(load_config().get("backup_include_media", True)))
    run_retention()
    _audit(request, "action", "手动创建备份", detail=path.name)
    return {"ok": True, "file": path.name}


@app.get("/api/backups/{name}/download")
def download_backup(name: str):
    # .zip only: a half-written ".zip.part" must never be served as a backup
    if "/" in name or "\\" in name or not name.startswith("deepread-backup-") \
            or not name.endswith(".zip"):
        raise HTTPException(400, "无效的备份名")
    path = BACKUPS_DIR / name
    if not path.exists():
        raise HTTPException(404, "备份不存在")
    return FileResponse(path, media_type="application/zip", filename=name)


@app.delete("/api/backups/{name}")
def delete_backup(name: str):
    # .zip only: deleting an in-flight ".zip.part" would corrupt that backup
    if "/" in name or "\\" in name or not name.startswith("deepread-backup-") \
            or not name.endswith(".zip"):
        raise HTTPException(400, "无效的备份名")
    path = BACKUPS_DIR / name
    if path.exists():
        path.unlink()
    return {"ok": True}


@app.post("/api/backups/restore")
async def restore_backup(request: Request):
    """Restore from an uploaded backup zip."""
    import tempfile

    form = await request.form()
    up = form.get("file")
    if up is None:
        raise HTTPException(400, "缺少备份文件")
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        shutil.copyfileobj(up.file, tmp)
        tmp_path = Path(tmp.name)
    try:
        result = backup_mod.restore_backup(DATA_DIR, tmp_path)
        _audit(request, "action", "从备份恢复数据",
               detail=f"{result.get('courses', 0)} 门课程, {result.get('materials', 0)} 个素材")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    finally:
        tmp_path.unlink(missing_ok=True)
    return result


@app.post("/api/backups/media")
async def restore_media(request: Request):
    """Attach a re-uploaded media file to a restored course.

    multipart: file=<media>, course_id=<id>
    """
    import tempfile

    form = await request.form()
    up = form.get("file")
    cid = form.get("course_id", "")
    if up is None or not cid:
        raise HTTPException(400, "缺少文件或课程 ID")
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td) / Path(up.filename or "media").name
        with tmp_path.open("wb") as fh:
            shutil.copyfileobj(up.file, fh)
        result = backup_mod.attach_media(cid, DATA_DIR, tmp_path)
    if not result.get("ok"):
        raise HTTPException(400, result.get("detail", "媒体关联失败"))
    return {"ok": True}


# ---------------------------------------------------------------- API: materials

def new_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]


def material_dir(mid: str) -> Path:
    return MATERIALS_DIR / mid


def find_media_file(mat: dict[str, Any]) -> Path | None:
    """Resolve a material's media file from its stored media_path."""
    p = mat.get("media_path", "")
    if p and Path(p).exists():
        return Path(p)
    return None


def material_payload(mat: dict[str, Any]) -> dict[str, Any]:
    media = find_media_file(mat)
    course_id = mat.get("course_id", "")
    course_stage = ""
    course_detail = ""
    if course_id:
        cstatus = read_json(COURSES_DIR / course_id / "status.json", {}) or {}
        course_stage = str(cstatus.get("stage") or "")
        course_detail = str(cstatus.get("detail") or "")
    return {
        "id": mat.get("id"),
        "title": mat.get("title", ""),
        "filename": mat.get("filename", ""),
        "source_url": mat.get("source_url", ""),
        "kind": mat.get("kind", "video"),
        # import lifecycle: downloading → ready | error (with reason)
        "status": mat.get("status", "ready"),
        "error": mat.get("error", ""),
        "duration": mat.get("duration", 0),
        "size_mb": round(media.stat().st_size / 1024 / 1024, 1) if media else 0,
        "media_exists": bool(media),
        "course_id": course_id,
        "course_stage": course_stage,
        "course_detail": course_detail,
        "created_at": mat.get("created_at", ""),
        "note": mat.get("note", ""),
        "last_channels": mat.get("last_channels", []),
        "subtitles": mat.get("subtitles", []),
        "subtitle_count": mat.get("subtitle_count", len(mat.get("subtitles") or [])),
    }


@app.get("/api/materials")
def list_materials(request: Request):
    user = _user(request)
    mine = db.owned_material_ids(user["id"])
    # Repair missing material→course links from the course side.  A material
    # could lose its link (e.g. an older duplicate course was deleted) while
    # the current course still exists; without this the library shows
    # "生成课程" for a material that already has a course.
    course_by_material: dict[str, str] = {}
    if COURSES_DIR.is_dir():
        for cdir in sorted(COURSES_DIR.iterdir(), reverse=True):
            if not cdir.is_dir() or cdir.name in _DELETED_COURSES:
                continue
            cmeta = read_json(cdir / "meta.json", {}) or {}
            cmid = str(cmeta.get("material_id") or "")
            if cmid and cmid not in course_by_material:
                course_by_material[cmid] = cdir.name
    items = []
    for mdir in sorted(MATERIALS_DIR.iterdir(), reverse=True):
        if not mdir.is_dir():
            continue
        # non-admin sees only materials they uploaded
        if auth.is_admin(user) or mdir.name in mine:
            mat = read_json(mdir / "material.json") or {}
            if mat:
                linked = str(mat.get("course_id") or "")
                if linked in _DELETED_COURSES or (
                        linked and not (COURSES_DIR / linked).exists()):
                    linked = ""
                if not linked:
                    linked = course_by_material.get(str(mat.get("id") or mdir.name), "")
                if linked != mat.get("course_id"):
                    mat["course_id"] = linked
                    write_json(mdir / "material.json", mat)
                items.append(material_payload(mat))
    return items


@app.post("/api/materials/upload")
async def material_upload(request: Request, file: UploadFile = File(...)):
    user = _require_permission(request, "import")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(400, f"不支持的文件类型: {ext}")
    mid = new_id()
    mdir = material_dir(mid)
    mdir.mkdir(parents=True)
    dest = mdir / f"media{ext}"
    try:
        _copy_upload_limited(file.file, dest)
    except Exception:
        shutil.rmtree(mdir, ignore_errors=True)
        raise
    kind = "audio" if ext in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"} else "video"
    title = Path(file.filename or mid).stem
    write_json(mdir / "material.json", {
        "id": mid,
        "title": title,
        "filename": file.filename,
        "media_path": str(dest),
        "kind": kind,
        "source_url": "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    db.set_material_owner(mid, user["id"])
    _audit(request, "material", f"上传素材「{title}」", detail=f"{file.filename} ({kind})")
    return {"id": mid, "title": title, "kind": kind}


def _valid_source_url(url: str) -> bool:
    """A downloadable link must be absolute http(s) with a host.

    Guards both entry points before anything touches the disk, so a typo like
    "not a url" can never leave a 0MB phantom material behind."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


@app.post("/api/materials/import")
async def material_import(request: Request):
    """Import a material from a share URL (douyin etc.): download only."""
    user = _require_permission(request, "import")
    body = await request.json()
    url = (body.get("url") or "").strip()
    if not url:
        raise HTTPException(400, "缺少链接")
    # validate BEFORE new_id()/mkdir(): a rejected link leaves no disk traces
    if not _valid_source_url(url):
        raise HTTPException(400, "请输入合法链接（需以 http:// 或 https:// 开头）")
    mid = new_id()
    mdir = material_dir(mid)
    mdir.mkdir(parents=True)
    write_json(mdir / "material.json", {
        "id": mid,
        "title": "正在获取视频信息…",
        "filename": "",
        "media_path": "",
        "kind": "video",
        "source_url": url,
        "status": "downloading",
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    db.set_material_owner(mid, user["id"])
    threading.Thread(target=_download_material, args=(mid, url), daemon=True).start()
    _audit(request, "material", "链接导入素材", detail=url)
    return {"id": mid, "title": url}


MATERIAL_JOBS: dict[str, JobState] = {}


def _download_material(mid: str, url: str) -> None:
    mdir = material_dir(mid)
    job = MATERIAL_JOBS.setdefault(mid, JobState())
    try:
        mat = read_json(mdir / "material.json", {}) or {}
        mat["status"] = "downloading"
        write_json(mdir / "material.json", mat)
        result = fetcher.download(url, mdir, "media",
                                  progress_cb=lambda p, msg: None,
                                  should_cancel=lambda: bool(job and job.cancelled))
        media_path = result["path"]
        subtitles = list(result.get("subtitles") or [])
        mat.update({
            "title": result["title"] or url,
            "filename": media_path.name,
            "media_path": str(media_path),
            "kind": result["kind"],
            "duration": result.get("duration") or 0,
            "status": "ready",
            "subtitles": subtitles,
            "subtitle_count": len(subtitles),
        })
        write_json(mdir / "material.json", mat)
        _langs = result.get("subtitle_langs") or []
        _sub_note = (f"字幕文件 {len(subtitles)} 个" if subtitles else
                     (f"平台有字幕（{', '.join(_langs)}）但未下载，请检查登录 cookies"
                      if _langs else "无字幕"))
        log_event("material", f"素材下载完成「{mat.get('title', '')}」",
                  detail=f"{media_path.name} {result.get('duration', 0):.0f}s · {_sub_note}")
    except Exception as exc:  # noqa: BLE001
        mat = read_json(mdir / "material.json", {}) or {}
        mat["status"] = "error"
        mat["error"] = str(exc)
        if mat.get("title") == "正在获取视频信息…":
            mat["title"] = f"导入失败（{str(exc)[:60]}）"
        write_json(mdir / "material.json", mat)
        log_event("material", "素材下载失败", detail=f"{url} · {exc}", level="error")
    finally:
        MATERIAL_JOBS.pop(mid, None)


@app.post("/api/materials/{mid}/reimport")
def material_reimport(mid: str, request: Request):
    """Retry a failed link import using the material's stored source_url."""
    user = _require_permission(request, "import")
    if not auth.can_view_material(user, mid):
        raise HTTPException(403, "无权访问该素材")
    mdir = material_dir(mid)
    mat = read_json(mdir / "material.json", {}) or {}
    if not mat:
        raise HTTPException(404, "素材不存在")
    url = (mat.get("source_url") or "").strip()
    if not url:
        raise HTTPException(400, "该素材是上传文件，没有可重试的链接")
    # stored rows may hold a garbage URL: reject it instead of retrying forever
    if not _valid_source_url(url):
        raise HTTPException(400, "请输入合法链接（需以 http:// 或 https:// 开头）")
    if mat.get("status") == "downloading":
        raise HTTPException(409, "该素材正在下载中")
    # a fresh import should not silently keep a stale sidecar from the last
    # attempt (it could belong to a different cut of the video)
    for old in mdir.glob("media.*"):
        if old.suffix.lower() in {".srt", ".vtt"}:
            try:
                old.unlink()
            except OSError:
                pass
    mat.update({"status": "downloading", "error": "", "title": "正在获取视频信息…",
                "filename": "", "media_path": "", "duration": 0,
                "subtitles": [], "subtitle_count": 0})
    write_json(mdir / "material.json", mat)
    threading.Thread(target=_download_material, args=(mid, url), daemon=True).start()
    _audit(request, "material", "重试导入素材", detail=url)
    return {"ok": True}


@app.post("/api/materials/{mid}/subtitles")
def material_subtitles(mid: str, request: Request):
    """Download only the CC subtitles for an existing link material.

    Lets the user add cookies after importing a video and then pull its
    subtitles without re-downloading (or losing) the media.
    """
    user = _require_permission(request, "import")
    if not auth.can_view_material(user, mid):
        raise HTTPException(403, "无权访问该素材")
    mdir = material_dir(mid)
    mat = read_json(mdir / "material.json", {}) or {}
    if not mat:
        raise HTTPException(404, "素材不存在")
    if mat.get("status") == "downloading":
        raise HTTPException(409, "素材还在下载中")
    url = (mat.get("source_url") or "").strip()
    if not url or not _valid_source_url(url):
        raise HTTPException(400, "该素材没有可用的原始链接")
    course_id = mat.get("course_id") or ""
    if course_id:
        cstatus = read_json(COURSES_DIR / course_id / "status.json", {}) or {}
        if cstatus.get("stage") in ("uploaded", "downloading", "transcribing",
                                    "subtitles", "ocr", "channels", "aligning",
                                    "generating"):
            raise HTTPException(409, "课程正在生成中，完成后再下载字幕")
    try:
        result = fetcher.download_subtitles(url, mdir, "media")
    except Exception as exc:  # noqa: BLE001 — surface yt-dlp/network failure to the UI
        raise HTTPException(502, str(exc))
    files = list(result.get("subtitles") or [])
    if not files:
        raise HTTPException(
            404,
            "未获取到 CC 字幕：该视频可能没有 CC 字幕；B站 / YouTube 通常需要先在"
            "「导入设置」配置对应平台的登录 cookies")
    mat["subtitles"] = files
    mat["subtitle_count"] = len(files)
    write_json(mdir / "material.json", mat)
    _audit(request, "material", f"下载 CC 字幕「{mat.get('title', mid)}」",
           detail=f"{len(files)} 个文件 · 语言 {', '.join(result.get('subtitle_langs') or [])}")
    return {"ok": True, "subtitles": files, "count": len(files),
            "langs": result.get("subtitle_langs") or []}


@app.post("/api/materials/{mid}/rename")
async def material_rename(mid: str, request: Request):
    user = _user(request)
    if not auth.can_view_material(user, mid):
        raise HTTPException(403, "无权访问该素材")
    mdir = material_dir(mid)
    if not mdir.exists():
        raise HTTPException(404, "素材不存在")
    body = await request.json()
    mat = read_json(mdir / "material.json", {}) or {}
    old_title = mat.get("title", "")
    title = (body.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "名称不能为空")
    mat["title"] = title
    # keep the linked course title in sync
    cid = mat.get("course_id", "")
    write_json(mdir / "material.json", mat)
    if cid:
        cmeta = read_json(course_dir(cid) / "meta.json", {}) or {}
        cmeta["title"] = title
        write_json(course_dir(cid) / "meta.json", cmeta)
    _audit(request, "material", f"重命名素材：「{old_title}」→「{title}」")
    return {"ok": True}


@app.delete("/api/materials/{mid}")
def material_delete(mid: str, request: Request):
    user = _user(request)
    if not auth.can_view_material(user, mid):
        raise HTTPException(403, "无权访问该素材")
    if not auth.has_permission(user, "delete"):
        raise HTTPException(403, "没有「删除课程与素材」权限，请联系管理员")
    mdir = material_dir(mid)
    mat = read_json(mdir / "material.json", {}) or {}
    course_id = mat.get("course_id", "")
    if course_id and (COURSES_DIR / course_id).exists():
        raise HTTPException(409, f"该素材已生成课程「{course_id}」，请先删除课程")
    shutil.rmtree(mdir, ignore_errors=True)
    db.delete_material_owner(mid)
    _audit(request, "material", f"删除素材「{mat.get('title', mid)}」")
    return {"ok": True}


@app.post("/api/materials/{mid}/generate")
async def material_generate(mid: str, request: Request):
    """Create a course from a material and start the pipeline.

    Body (optional JSON): {"channels": ["embedded","ocr","asr"]} — at least one.
    Defaults to all three; the choice is remembered on the material.
    """
    user = _user(request)
    if not auth.can_view_material(user, mid):
        raise HTTPException(403, "无权访问该素材")
    if not auth.can_generate(user):
        raise HTTPException(403, "管理员已关闭普通用户生成权限")
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    channels_in = body.get("channels")
    valid = {"embedded", "ocr", "asr"}
    if isinstance(channels_in, list) and channels_in:
        channels = {c for c in channels_in if c in valid}
        if not channels:
            raise HTTPException(400, "channels 无效，至少选择一个：embedded / ocr / asr")
    else:
        channels = valid
    if "ocr" in channels or "embedded" in channels:
        kind = (read_json(material_dir(mid) / "material.json", {}) or {}).get("kind", "video")
        if kind != "video" and channels != {"asr"}:
            channels = {"asr"}  # audio materials have no picture to OCR

    mdir = material_dir(mid)
    if not mdir.exists():
        raise HTTPException(404, "素材不存在")
    mat = read_json(mdir / "material.json", {}) or {}
    if mat.get("status") == "downloading":
        raise HTTPException(409, "素材还在下载中")
    media = find_media_file(mat)
    if not media:
        raise HTTPException(400, "素材媒体文件缺失")
    # lock: one generating course per material — course exists OR a stale
    # course_id points at a course currently in a working stage
    if mat.get("course_id"):
        exists = (COURSES_DIR / mat["course_id"]).exists()
        if exists:
            cstatus = read_json(COURSES_DIR / mat["course_id"] / "status.json", {}) or {}
            if cstatus.get("stage") in ("uploaded", "downloading", "transcribing", "subtitles", "ocr", "channels", "aligning", "generating"):
                raise HTTPException(409, "该素材已有课程正在生成中，请等待完成或先删除课程")
            # a finished course exists — relinking a finished course to the
            # material happens below; a NEW generate over it is not allowed
            # unless the user deleted that course first (kept as guard)
        else:
            mat["course_id"] = ""  # stale link to a deleted course — clean it
    with JOBS_LOCK:
        if any(getattr(j, "stage_lock", "") == mid for j in JOBS.values()):
            raise HTTPException(409, "该素材已有课程正在生成中")
    cfg = load_config()
    if not cfg.get("providers"):
        raise HTTPException(400, "请先在模型配置页配置 API")
    if "asr" in channels:
        _ensure_asr_provider_ready(cfg)
    if not get_provider_cfg(cfg, "chat").get("base_url"):
        raise HTTPException(400, "Chat provider 未配置")

    cid = new_course_id()
    cdir = course_dir(cid)
    cdir.mkdir(parents=True)
    write_json(cdir / "meta.json", {
        "id": cid,
        "material_id": mid,
        "title": mat.get("title") or cid,
        "filename": media.name,
        "kind": mat.get("kind", "video"),
        "media_path": str(media),   # course points INTO the material storage
        "source_url": mat.get("source_url", ""),
        "channels": sorted(channels),
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    write_json(cdir / "status.json", {"stage": "uploaded", "detail": "已创建，等待生成", "progress": 0})
    # grant: owner (or admin if generating on someone else's material) + admin
    db.grant_course(cid, user["id"])
    if not auth.is_admin(user):
        admin_user = db.get_user_by_name(auth.admin_username())
        if admin_user:
            db.grant_course(cid, admin_user["id"])
    mat["course_id"] = cid
    mat["last_channels"] = sorted(channels)   # remember for next time
    write_json(mdir / "material.json", mat)
    JOBS[cid] = JobState(stage_lock=mid)
    tmo = 7200
    threading.Thread(target=run_pipeline, args=(cid,),
                     kwargs={"channels": channels, "timeout_sec": tmo},
                     daemon=True).start()
    _audit(request, "action", f"生成课程（通道: {', '.join(sorted(channels))}）", course_id=cid)
    return {"id": cid, "title": mat.get("title")}


@app.get("/media/{mid}/material")
def media_material_file(mid: str, request: Request):
    """Stream a material's media file (Range supported)."""
    user = _user(request)
    if not auth.can_view_material(user, mid):
        raise HTTPException(403, "无权访问该素材")
    mdir = material_dir(mid)
    mat = read_json(mdir / "material.json", {}) or {}
    media = find_media_file(mat)
    if not media:
        raise HTTPException(404, "媒体文件不存在")
    return _stream_media(media, request)


# ------------------------------------------------- signed public media access
#
# filetrans mode hands the whole recording to the ASR engine by URL, so the
# audio must be reachable from the public internet (Tailscale Funnel etc.)
# WITHOUT a login session. Each material gets a short-lived HMAC token over
# "<mid>:<expiry>" signed with a server-persistent secret (see
# pipeline.media_token); the token in the query string IS the credential.

from pipeline.media_token import load_or_create_secret, make_media_token, verify_media_token  # noqa: E402

_SECRET_FILE = DATA_DIR / "secret.key"
_media_secret_cache: bytes | None = None


def _media_secret() -> bytes:
    global _media_secret_cache
    if _media_secret_cache is None:
        _media_secret_cache = load_or_create_secret(_SECRET_FILE)
    return _media_secret_cache


def _media_token(mid: str, exp: int) -> str:
    return make_media_token(_media_secret(), mid, exp)


def _verify_media_token(mid: str, token: str, exp: int) -> bool:
    return verify_media_token(_media_secret(), mid, token, exp)


def _ensure_material_mp3(mid: str, media: Path) -> Path:
    """A compressed mono mp3 per material, cached in the material dir.

    filetrans engines accept large files, but a 48k mono mp3 keeps their
    download fast and stays inside every provider's per-file cap. Re-extracted
    when missing or when the source media is newer (re-upload / re-download).
    """
    mdir = material_dir(mid)
    mp3 = mdir / "audio_public.mp3"
    if mp3.exists() and mp3.stat().st_mtime >= media.stat().st_mtime:
        return mp3
    r = subprocess.run(
        ["ffmpeg", "-y", "-i", str(media), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(mp3)],
        capture_output=True, timeout=1800,
    )
    if r.returncode != 0 or not mp3.exists():
        raise HTTPException(500, "公网音频提取失败: " + r.stderr.decode(errors="replace")[-300:])
    return mp3


@app.get("/media/{mid}/audio.mp3")
def media_audio_signed(mid: str, request: Request, token: str = "", e: int = 0):
    """Serve a material's audio for ASR filetrans, authorized ONLY by token.

    GET /media/{mid}/audio.mp3?token=<hmac>&e=<unix-exp>
    Token validity: 1 hour (issued by run_pipeline right before submission).
    Expired, unsigned, or mismatched tokens are rejected loudly — this route
    bypasses the session middleware, so the check here is the only gate.
    """
    if not e or e < int(time.time()):
        raise HTTPException(403, "媒体签名已过期")
    if not _verify_media_token(mid, token, e):
        raise HTTPException(403, "媒体签名无效")
    mdir = material_dir(mid)
    if not mdir.exists():
        raise HTTPException(404, "素材不存在")
    mat = read_json(mdir / "material.json", {}) or {}
    media = find_media_file(mat)
    if not media:
        raise HTTPException(404, "媒体文件不存在")
    mp3 = _ensure_material_mp3(mid, media)
    log_event("material", "签名音频被下载（filetrans 回源）", detail=mid)
    return _stream_media(mp3, request)


# ---------------------------------------------------------------- API: logs

_LOG_CATEGORIES = {
    "all": list(logging_core.CATEGORIES),
    "audit": ["action", "material"],
    "run": ["pipeline", "runtime"],
    "runtime": ["runtime"],
    "pipeline": ["pipeline"],
    "action": ["action"],
    "material": ["material"],
}


def _log_categories(category: str) -> list[str]:
    return _LOG_CATEGORIES.get(category, _LOG_CATEGORIES["all"])


def _sse(payload: Any, event: str = "log") -> str:
    return (f"event: {event}\n"
            f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")


def _matches_live(entry: dict[str, Any], *, level: str, keyword: str,
                  course_id: str, user_id: str, since: str) -> bool:
    if level and entry.get("level") != level:
        return False
    if since and str(entry.get("ts", "")) < since:
        return False
    if course_id and entry.get("course_id") != course_id:
        return False
    if user_id and entry.get("user_id") != user_id:
        return False
    if keyword and keyword not in json.dumps(entry, ensure_ascii=False).lower():
        return False
    return True


@app.get("/api/logs/page")
def query_logs_page(category: str = "all", keyword: str = "", level: str = "",
                    limit: int = 200, since: str = "", until: str = "",
                    course_id: str = "", user_id: str = "",
                    before_ts: str = "", before_id: str = ""):
    """Cursor-paginated log query: ``{"entries": [...], "next": {...}|null}``."""
    return logging_core.query_logs_page(
        DATA_DIR, _log_categories(category), keyword=keyword, limit=limit,
        level=level, since=since, until=until, course_id=course_id,
        user_id=user_id, before_ts=before_ts, before_id=before_id)


@app.get("/api/logs/meta")
def logs_meta():
    """Categories, labels and available files (current + archives)."""
    return {
        "categories": [
            {"key": cat, "label": logging_core.CATEGORY_LABELS.get(cat, cat),
             "files": logging_core.list_log_files(DATA_DIR, cat)}
            for cat in logging_core.CATEGORIES
        ],
        "levels": ["debug", "info", "warn", "error"],
    }


@app.post("/api/logs/clear")
def clear_logs_endpoint(request: Request, category: str = "all",
                        archives: bool = True):
    """Empty the selected log files and delete their archives (admin only).

    A real clear: the old UI only blanked the DOM while the server file kept
    every line. This is irreversible, so the UI asks for confirmation.
    """
    cats = _log_categories(category)
    result = logging_core.clear_logs(DATA_DIR, cats, include_archives=archives)
    _audit(request, "action", f"清空日志：{category}",
           detail=f"清除 {', '.join(result['cleared']) or '无'}；"
                  f"删除归档 {result['removed_archives']} 个")
    return result


@app.get("/api/logs/stream")
async def stream_logs(request: Request, category: str = "all", level: str = "",
                      keyword: str = "", course_id: str = "", user_id: str = "",
                      since: str = "", tail: int = 1):
    """Server-sent events: new global log entries as they are appended."""
    cats = _log_categories(category)
    offsets = (logging_core.file_end_offsets(DATA_DIR, cats) if tail
               else {cat: 0 for cat in cats})

    async def gen():
        nonlocal offsets
        idle = 0
        while True:
            if await request.is_disconnected():
                return
            try:
                entries, offsets = logging_core.read_log_tail(
                    DATA_DIR, cats, offsets)
            except Exception:  # noqa: BLE001 — a bad file must not kill the stream
                entries = []
            entries = [e for e in entries if _matches_live(
                e, level=level, keyword=keyword.lower(), course_id=course_id,
                user_id=user_id, since=since)]
            if entries:
                yield _sse({"entries": entries}, "log")
                idle = 0
            else:
                idle += 1
                if idle % 30 == 0:
                    yield ": keep-alive\n\n"
            await asyncio.sleep(0.5)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/courses/{cid}/runs")
def course_runs(cid: str, request: Request):
    """List archived/current run-log runs for one course."""
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    d = course_dir(cid)
    if (not (d / "runlog.jsonl").exists()
            and not (d / "runs.json").exists()
            and not any(d.glob("runlog*.jsonl"))):
        return {"runs": [], "current": ""}
    return {"runs": RUNLOG.list_runs(cid), "current": RUNLOG.current_run_id(cid)}


@app.get("/api/courses/{cid}/runlog")
def get_course_runlog(cid: str, request: Request, after: int = 0,
                      run: str = ""):
    """Incremental per-course runlog: entries with seq > after, capped at 500."""
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    result = RUNLOG.read(cid, run or None, after=max(0, int(after)), limit=500)
    return result


@app.get("/api/courses/{cid}/runlog/stream")
async def stream_course_runlog(cid: str, request: Request, after: int = 0,
                               run: str = ""):
    """SSE stream for one course's active run (no polling)."""
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if run and run not in ("current", "active"):
        # Archives are static; send them once and finish.
        result = RUNLOG.read(cid, run, after=max(0, int(after)), limit=1000)
        return StreamingResponse(
            iter([_sse(result, "log"), _sse({"run_id": result.get("run_id")}, "done")]),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def gen():
        last = max(0, int(after))
        idle = 0
        while True:
            if await request.is_disconnected():
                return
            try:
                result = RUNLOG.read_new(cid, last, limit=200)
            except Exception:  # noqa: BLE001 — stream must survive a bad line
                result = {"entries": [], "last_seq": last}
            entries = result.get("entries") or []
            if entries:
                last = int(result.get("last_seq") or last)
                yield _sse(result, "log")
                idle = 0
            else:
                idle += 1
                if idle % 30 == 0:
                    yield ": keep-alive\n\n"
            status = read_json(course_dir(cid) / "status.json", {}) or {}
            if (status.get("stage") in ("ready", "error", "cancelled")
                    and not entries):
                yield _sse({"run_id": result.get("run_id"),
                            "stage": status.get("stage")}, "done")
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/logs/course/{cid}")
def logs_for_course(cid: str, request: Request, limit: int = 500,
                    run: str = "", include_global: bool = True):
    """All log lines for one course: runlog (chosen run) + runtime/pipeline/
    action entries tagged with this course_id, merged and time-sorted."""
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    limit = max(1, min(int(limit), 1000))
    merged: list[dict[str, Any]] = []

    run_result = RUNLOG.read(cid, run or None, after=0, limit=limit)
    for entry in run_result.get("entries") or []:
        entry["category"] = "runlog"
        merged.append(entry)

    if include_global:
        for entry in logging_core.query_logs(
                DATA_DIR, ["runtime", "pipeline", "action"],
                course_id=cid, limit=limit):
            merged.append(entry)

    merged.sort(key=lambda e: (str(e.get("ts", "")), int(e.get("seq") or 0)))
    return {"entries": merged[-limit:],
            "run_id": run_result.get("run_id"),
            "runs": RUNLOG.list_runs(cid)}


@app.get("/api/logs/{category}/download")
def download_logs(category: str, index: int = 0):
    if category not in logging_core.CATEGORIES:
        raise HTTPException(400, "无效的日志类别")
    files = logging_core.list_log_files(DATA_DIR, category)
    match = next((f for f in files if int(f.get("index", -1)) == int(index)), None)
    if not match:
        raise HTTPException(404, "日志文件不存在")
    path = DATA_DIR / "logs" / str(match["name"])
    if not path.exists():
        raise HTTPException(404, "日志文件不存在")
    return FileResponse(path, media_type="application/octet-stream",
                        filename=f"deepread-{match['name']}")


@app.get("/api/logs/export")
def export_logs(category: str = "all", include_archives: bool = True):
    """Zip the selected category files (current + optional archives)."""
    cats = _log_categories(category)
    buf = io.BytesIO()
    try:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for cat in cats:
                for meta in logging_core.list_log_files(DATA_DIR, cat):
                    if not include_archives and not meta.get("current"):
                        continue
                    path = DATA_DIR / "logs" / str(meta["name"])
                    if path.exists():
                        zf.write(path, arcname=f"logs/{meta['name']}")
    finally:
        buf.seek(0)
    return StreamingResponse(
        buf, media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="deepread-logs.zip"'})


@app.get("/api/courses/{cid}/runlog/download")
def download_course_runlog(cid: str, request: Request, run: str = ""):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    path, run_id = RUNLOG.path_for(cid, run or None)
    if not path.exists():
        raise HTTPException(404, "运行日志不存在")
    return FileResponse(path, media_type="application/octet-stream",
                        filename=f"deepread-runlog-{run_id or 'current'}.jsonl")


# ---------------------------------------------------------------- API: course sharing
#
# Owner-facing sharing. Admins are covered by _can_manage_course (always true),
# so the old /api/admin/courses/{cid}/grants endpoints keep working unchanged.

def _share_guard(request: Request, cid: str) -> dict[str, Any]:
    """Uniform guard for the share endpoints: logged in, course exists, and the
    caller may manage it (owner of the source material, or admin)."""
    user = _user(request)
    if not course_dir(cid).exists():
        raise HTTPException(404, "课程不存在")
    if not _can_manage_course(user, cid):
        raise HTTPException(403, "只有课程创建者或管理员可以执行此操作")
    return user


def _grantee_rows(cid: str) -> list[dict[str, Any]]:
    """Grantees of a course as display rows, sorted by username.

    The material owner is filtered out: creating a course grants the creator,
    so without this they would see themselves as "shared to" and could revoke
    their own only grant (POST rejects self-share for the same reason).
    Users are resolved through one list_users() call; ids with no user row
    (deleted user, stale grant) are skipped instead of blowing up."""
    users = {u["id"]: u for u in db.list_users()}
    meta = read_json(course_dir(cid) / "meta.json", {}) or {}
    owner_id = db.material_owner(meta.get("material_id") or "") or ""
    rows = []
    for uid in db.course_grantees(cid):
        if uid == owner_id:
            continue
        u = users.get(uid)
        if not u:
            continue
        rows.append({
            "user_id": uid,
            "username": u["username"],
            "disabled": bool(u.get("disabled")),
        })
    rows.sort(key=lambda r: r["username"])
    return rows


@app.get("/api/courses/{cid}/shares")
def get_course_shares(cid: str, request: Request):
    _share_guard(request, cid)
    return {"grantees": _grantee_rows(cid)}


@app.post("/api/courses/{cid}/shares")
async def add_course_share(cid: str, request: Request):
    user = _share_guard(request, cid)
    if not auth.has_permission(user, "share"):
        raise HTTPException(403, "没有「共享课程」权限，请联系管理员")
    try:
        body = await request.json()
    except Exception:
        body = {}
    target = None
    if "user_id" in body:  # share dialog posts the selected user's id
        target = db.get_user(str(body["user_id"]))
        if not target:
            raise HTTPException(404, "没有这个用户")
    else:
        raise HTTPException(400, "请选择要共享的用户")
    if not target:
        raise HTTPException(404, "没有这个用户")
    username = target["username"]
    if target["id"] == user["id"]:
        raise HTTPException(400, "不能共享给自己")
    if target.get("disabled"):
        raise HTTPException(400, "该用户已被禁用")
    if target["id"] not in db.course_grantees(cid):  # idempotent: no dup, no log
        db.grant_course(cid, target["id"])
        _audit(request, "action", f"共享课程给用户「{username}」", course_id=cid)
    return {"ok": True, "grantees": _grantee_rows(cid)}


@app.delete("/api/courses/{cid}/shares/{uid}")
def remove_course_share(cid: str, uid: str, request: Request):
    _share_guard(request, cid)
    if _owns_course(uid, cid):
        # the owner is never a "share"; their grant row is what the creator's
        # own library entry hangs on, so removing it looks like losing a course
        raise HTTPException(400, "不能移除课程所有者")
    if uid in db.course_grantees(cid):  # idempotent: revoking twice is fine
        db.revoke_course(cid, uid)
        target = db.get_user(uid)
        _audit(request, "action", f"撤销用户「{target['username'] if target else uid}」的课程共享",
               course_id=cid)
    return {"ok": True}


# ---------------------------------------------------------------- API: courses

@app.get("/api/courses")
def list_courses(request: Request):
    user = _user(request)
    is_admin = auth.is_admin(user)
    allowed = db.granted_course_ids(user["id"])
    # resolved once for the whole list: "manageable" needs the caller's owned
    # material ids, and a per-card query would hammer the DB
    owned = set() if is_admin else _owned_material_ids(user["id"])
    # id -> username, also resolved once: read-only cards show who shared them
    usernames = {u["id"]: u["username"] for u in db.list_users()}
    items = []
    for cdir in sorted(COURSES_DIR.iterdir(), reverse=True):
        if not cdir.is_dir() or cdir.name in _DELETED_COURSES:
            continue
        meta = read_json(cdir / "meta.json", {}) or {}
        mid = meta.get("material_id") or ""
        # visibility must mirror auth.can_view_course(): admin, an explicit
        # grant, or having uploaded the material. Without the last arm a
        # deleted grant row hides the course from its creator's library even
        # though GET /api/courses/{id} still lets them in.
        if not is_admin and cdir.name not in allowed and mid not in owned:
            continue
        status = read_json(cdir / "status.json", {}) or {}
        progress = _load_progress(cdir.name, user["id"])
        # delete / regenerate / cancel allowed; a grantee is read-only
        manageable = True if is_admin else mid in owned
        # a shared (read-only) card names the material owner so the learner
        # knows where it came from; manageable cards leave it empty
        shared_by = ""
        if not manageable and mid:
            shared_by = usernames.get(db.material_owner(mid) or "", "")
        items.append({
            "id": cdir.name,
            "title": meta.get("title") or cdir.name,
            "filename": meta.get("filename"),
            "kind": meta.get("kind"),
            "duration": meta.get("duration") or 0,
            "created_at": meta.get("created_at"),
            "stage": status.get("stage", "unknown"),
            "detail": status.get("detail", ""),
            "progress": status.get("progress", 0),
            "sentence_count": len((read_json(cdir / "source.json", {}) or {}).get("segments", []) or []),
            "learned_percent": progress.get("learned_percent", 0),
            "material_id": mid,
            "manageable": manageable,
            "shared_by": shared_by,
        })
    return items


@app.post("/api/courses/{cid}/generate")
async def generate(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not _can_manage_course(user, cid):
        raise HTTPException(403, "只有课程创建者或管理员可以执行此操作")
    if not auth.can_generate(user):
        raise HTTPException(403, "管理员已关闭普通用户生成权限")
    cdir = course_dir(cid)
    if not cdir.exists():
        raise HTTPException(404, "课程不存在")
    status = read_json(cdir / "status.json", {}) or {}
    if status.get("stage") in {"transcribing", "subtitles", "ocr", "aligning", "generating", "channels"}:
        raise HTTPException(409, "课程正在生成中")
    cfg = load_config()
    if not cfg.get("providers"):
        raise HTTPException(400, "请先在设置页配置 API")
    # Resolve the channel choice BEFORE any check that reads `channels`
    # (otherwise `channels` is an unbound local here -> UnboundLocalError/500).
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    # channel choice: request override > meta.channels > material's last choice
    valid = {"embedded", "ocr", "asr"}
    meta = read_json(cdir / "meta.json", {}) or {}
    # Keep the library link healthy on regenerate: the material may have lost
    # course_id (e.g. an older duplicate course was deleted).
    _mid = str(meta.get("material_id") or "")
    if _mid:
        _mpath = material_dir(_mid) / "material.json"
        _mat = read_json(_mpath)
        if _mat is not None and _mat.get("course_id") != cid:
            _mat["course_id"] = cid
            write_json(_mpath, _mat)
    channels_in = body.get("channels")
    if isinstance(channels_in, list) and channels_in:
        channels = {c for c in channels_in if c in valid}
        if not channels:
            raise HTTPException(400, "channels 无效，至少选择一个：embedded / ocr / asr")
    else:
        channels = set(meta.get("channels") or [])
        if not channels and meta.get("material_id"):
            mat = read_json(material_dir(meta["material_id"]) / "material.json", {}) or {}
            channels = set(mat.get("last_channels") or [])
        if not channels:
            channels = valid
    if "asr" in channels:
        _ensure_asr_provider_ready(cfg)
    if not get_provider_cfg(cfg, "chat").get("base_url"):
        raise HTTPException(400, "Chat provider 未配置")
    if cid not in JOBS:
        # a fresh generate is explicit new intent: clear a stale cancelled /
        # interrupted status (incl. the zombie left by a container restart)
        # so the disk-level kill switch in set_stage doesn't kill this run
        status["stage"] = "uploaded"
        status["detail"] = "准备生成…"
        write_json(cdir / "status.json", status)
        JOBS[cid] = JobState()
        tmo = 7200
        threading.Thread(target=run_pipeline, args=(cid,),
                         kwargs={"channels": channels, "timeout_sec": tmo},
                         daemon=True).start()
        _audit(request, "action", f"重新生成课程（通道: {', '.join(sorted(channels))}）", course_id=cid)
    return {"ok": True}


@app.post("/api/courses/{cid}/cancel")
def cancel(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not _can_manage_course(user, cid):
        raise HTTPException(403, "只有课程创建者或管理员可以执行此操作")
    job = JOBS.get(cid)
    if job:
        job.cancelled = True
        _audit(request, "action", "取消课程生成", course_id=cid)
    else:
        # no in-memory job (e.g. after a container restart): persist a cancelled
        # marker so the running pipeline halts at its next stage write
        status = read_json(course_dir(cid) / "status.json", {}) or {}
        if status.get("stage") in ("transcribing", "subtitles", "ocr", "channels", "aligning", "generating"):
            set_stage(cid, "cancelled", "任务已取消")
            _audit(request, "action", "取消课程生成（磁盘标记）", course_id=cid)
    return {"ok": True}


@app.post("/api/courses/{cid}/rename")
async def course_rename(cid: str, request: Request):
    """Rename a course. The title lives in courses/<cid>/meta.json; the linked
    material is updated too so the library, course cards and the admin grant
    table (which all read that title) stay on the same name."""
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not _can_manage_course(user, cid):
        raise HTTPException(403, "只有课程创建者或管理员可以执行此操作")
    cdir = course_dir(cid)
    if not cdir.exists():
        raise HTTPException(404, "课程不存在")
    try:
        body = await request.json()
    except Exception:
        body = {}
    title = (body.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "课程名称不能为空")
    meta = read_json(cdir / "meta.json", {}) or {}
    old_title = meta.get("title") or cid
    meta["title"] = title
    write_json(cdir / "meta.json", meta)
    mid = meta.get("material_id") or ""
    if mid:
        mdir = material_dir(mid)
        mat = read_json(mdir / "material.json", {}) or {}
        if mat:
            mat["title"] = title
            mat["course_id"] = cid
            write_json(mdir / "material.json", mat)
    _audit(request, "action", f"重命名课程：「{old_title}」→「{title}」", course_id=cid)
    return {"ok": True, "title": title}


@app.get("/api/courses/{cid}")
def get_course(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    cdir = course_dir(cid)
    if cid in _DELETED_COURSES or not cdir.exists():
        raise HTTPException(404, "课程不存在")
    meta = read_json(cdir / "meta.json", {}) or {}
    status = read_json(cdir / "status.json", {}) or {}
    cal = _load_calibration(cid, user["id"])
    # sidecar CC files downloaded for the linked material, if any
    subtitles: list[str] = []
    mid = meta.get("material_id") or ""
    if mid:
        mat = read_json(material_dir(mid) / "material.json", {}) or {}
        subtitles = list(mat.get("subtitles") or [])
    return {
        "meta": meta,
        "status": status,
        "subtitles": subtitles,
        "source": read_json(cdir / "source.json") or {},
        "lesson": read_json(cdir / "lesson.json") or {},
        "deleted_sentences": _load_deleted(cid),
        "calibration": {
            "global_offset": cal.get("global_offset", 0.0),
            "overrides": cal.get("overrides", {}),
            "text_edits": cal.get("text_edits", {}),
        },
    }


def _vtt_ts(sec: float) -> str:
    ms = max(0, int(round(float(sec) * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _cues_vtt(cues: list[dict[str, Any]]) -> Response:
    lines = ["WEBVTT", ""]
    for cue in cues:
        text = str(cue.get("text") or "").strip()
        tr = str(cue.get("translation") or "").strip()
        if not text:
            continue
        lines.append(f"{_vtt_ts(cue['start'])} --> {_vtt_ts(cue['end'])}")
        lines.append(text + (f"\n{tr}" if tr else ""))
        lines.append("")
    return Response("\n".join(lines), media_type="text/vtt")


@app.get("/api/courses/{cid}/subtitles.vtt")
def course_subtitles(cid: str, request: Request):
    """Bilingual VTT built from the downloaded CC tracks for the player."""
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    cdir = course_dir(cid)
    if cid in _DELETED_COURSES or not cdir.exists():
        raise HTTPException(404, "课程不存在")
    meta = read_json(cdir / "meta.json", {}) or {}
    mid = str(meta.get("material_id") or "")
    mat = read_json(material_dir(mid) / "material.json", {}) if mid else {}
    media = find_media_file(mat) if mat else None
    if media is None:
        raise HTTPException(404, "没有可用的字幕")
    cues = display_cues(media)
    if not cues:
        raise HTTPException(404, "没有可用的字幕")
    return _cues_vtt(cues)


@app.get("/api/materials/{mid}/subtitles.vtt")
def material_subtitles_vtt(mid: str, request: Request):
    """Subtitle track for the material player.

    Prefers the downloaded CC sidecars (English timing, Chinese translation);
    falls back to the linked course's lesson timeline so an already-generated
    course still shows captions while the raw material plays.
    """
    user = _user(request)
    if not auth.can_view_material(user, mid):
        raise HTTPException(403, "无权访问该素材")
    mat = read_json(material_dir(mid) / "material.json", {}) or {}
    if not mat:
        raise HTTPException(404, "素材不存在")
    media = find_media_file(mat)
    if media is None:
        raise HTTPException(404, "素材文件不存在")
    try:
        cues = display_cues(media)
    except Exception:  # noqa: BLE001 — a broken sidecar just means no track
        cues = []
    if not cues:
        cid = str(mat.get("course_id") or "")
        lesson = read_json(course_dir(cid) / "lesson.json", {}) if cid else {}
        for sent in (lesson or {}).get("sentences") or []:
            start, end = sent.get("start"), sent.get("end")
            text = str(sent.get("text") or "").strip()
            if start is None or end is None or not text:
                continue
            cues.append({
                "start": start,
                "end": end,
                "text": text,
                "translation": sent.get("translation") or "",
            })
    if not cues:
        raise HTTPException(404, "没有可用的字幕")
    return _cues_vtt(cues)


@app.delete("/api/courses/{cid}")
def delete_course(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not _can_manage_course(user, cid):
        raise HTTPException(403, "只有课程创建者或管理员可以执行此操作")
    if not auth.has_permission(user, "delete"):
        raise HTTPException(403, "没有「删除课程与素材」权限，请联系管理员")
    cdir = course_dir(cid)
    if not cdir.exists():
        raise HTTPException(404, "课程不存在")
    meta = read_json(cdir / "meta.json", {}) or {}
    job = JOBS.get(cid)
    if job is not None:
        # The pipeline thread is still alive. Cancel it and defer the rmtree
        # until it exits; deleting the directory now lets set_stage recreate
        # it and the course shows up again later. The list endpoints hide
        # tombstoned ids immediately, so the UI sees the delete at once.
        job.cancelled = True
        _DELETED_COURSES.add(cid)
        deferred = True
    else:
        shutil.rmtree(cdir, ignore_errors=True)
        deferred = False
    # unlink the material's course reference — ONLY if the material still
    # points at THIS course (deleting an old duplicate must not clear the
    # link to the material's current course)
    mid = meta.get("material_id", "")
    if mid:
        mat_path = material_dir(mid) / "material.json"
        mat = read_json(mat_path)
        if mat is not None and mat.get("course_id") == cid:
            mat["course_id"] = ""
            write_json(mat_path, mat)
    if not deferred:
        db.delete_course_grants(cid)
    _audit(request, "action",
           f"删除课程「{meta.get('title', cid)}」" + ("（等待生成线程停止）" if deferred else ""),
           course_id=cid)
    return {"ok": True, "deferred": deferred}


# ---------------------------------------------------------------- API: calibration

@app.get("/api/courses/{cid}/calibration")
def get_calibration(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not course_dir(cid).exists():
        raise HTTPException(404, "课程不存在")
    cal = _load_calibration(cid, user["id"])
    return {
        "global_offset": cal.get("global_offset", 0.0),
        "overrides": cal.get("overrides", {}),      # sentenceId(str) -> {start, end}
        "text_edits": cal.get("text_edits", {}),    # sentenceId(str) -> corrected text
    }


@app.post("/api/courses/{cid}/calibration")
async def post_calibration(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not course_dir(cid).exists():
        raise HTTPException(404, "课程不存在")
    body = await request.json()
    cal = {
        "global_offset": float(body.get("global_offset", 0.0)),
        "overrides": body.get("overrides", {}),
        "text_edits": body.get("text_edits", {}),   # manual sentence text corrections
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    write_json(_calibration_path(cid, user["id"]), cal)
    return {"ok": True}


# ---------------------------------------------------------------- API: sentence delete/restore
# Deletion is course-wide (every learner sees it) and reversible. It only
# reads lesson.json for the snapshot and never rewrites the lesson/source.

@app.post("/api/courses/{cid}/sentences/{sid}/delete")
async def delete_sentence(cid: str, sid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    cdir = course_dir(cid)
    if not cdir.exists():
        raise HTTPException(404, "课程不存在")
    lesson = read_json(cdir / "lesson.json", {}) or {}
    sentence = next(
        (s for s in lesson.get("sentences", []) if str(s.get("id")) == str(sid)), None)
    if sentence is None:
        raise HTTPException(404, "句子不存在")
    with _DELETED_LOCK:
        items = _load_deleted(cid)
        if not any(str(x.get("id")) == str(sid) for x in items):
            items.append({
                "id": sentence.get("id"),
                "text": sentence.get("text", ""),
                "start": sentence.get("start", 0),
                "end": sentence.get("end", 0),
                "deleted_at": datetime.now(timezone.utc).isoformat(),
                "deleted_by": user["username"],
            })
            write_json(_deleted_path(cid), {"items": items})
    _audit(request, "action", f"删除句子 #{sid}", course_id=cid)
    return {"ok": True, "deleted_sentences": items}


@app.post("/api/courses/{cid}/sentences/{sid}/restore")
def restore_sentence(cid: str, sid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not course_dir(cid).exists():
        raise HTTPException(404, "课程不存在")
    with _DELETED_LOCK:
        items = [x for x in _load_deleted(cid) if str(x.get("id")) != str(sid)]
        write_json(_deleted_path(cid), {"items": items})
    _audit(request, "action", f"恢复句子 #{sid}", course_id=cid)
    return {"ok": True, "deleted_sentences": items}


@app.post("/api/courses/{cid}/sentences/restore-all")
def restore_all_sentences(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not course_dir(cid).exists():
        raise HTTPException(404, "课程不存在")
    with _DELETED_LOCK:
        write_json(_deleted_path(cid), {"items": []})
    _audit(request, "action", "恢复全部已删除句子", course_id=cid)
    return {"ok": True, "deleted_sentences": []}


# ---------------------------------------------------------------- API: progress

def _progress_path(cid: str, uid: str) -> Path:
    """Per-user progress file: learning state never leaks across accounts."""
    return course_dir(cid) / f"progress_{uid}.json"


# The client always POSTs the full progress snapshot (read/cards/percent), so
# writes keep last-wins semantics — the lock only serializes them.
_PROGRESS_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_PROGRESS_LOCKS_GUARD = threading.Lock()


def _progress_lock(cid: str, uid: str) -> threading.Lock:
    with _PROGRESS_LOCKS_GUARD:
        lock = _PROGRESS_LOCKS.get((cid, uid))
        if lock is None:
            lock = threading.Lock()
            _PROGRESS_LOCKS[(cid, uid)] = lock
        return lock


def _load_progress(cid: str, uid: str) -> dict[str, Any]:
    with _progress_lock(cid, uid):
        return read_json(_progress_path(cid, uid), {}) or {}


@app.get("/api/courses/{cid}/progress")
def get_progress(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    return _load_progress(cid, user["id"])


@app.post("/api/courses/{cid}/progress")
async def post_progress(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    if not course_dir(cid).exists():
        raise HTTPException(404, "课程不存在")
    body = await request.json()
    with _progress_lock(cid, user["id"]):
        write_json(_progress_path(cid, user["id"]), body)
    return {"ok": True}


# ---------------------------------------------------------------- media streaming

def _stream_media(media_path: Path, request: Request):
    size = media_path.stat().st_size
    suffix = media_path.suffix.lower()
    if suffix == ".mp4":
        content_type = "video/mp4"
    elif suffix == ".mp3":
        content_type = "audio/mpeg"
    else:
        content_type = "application/octet-stream"
    range_header = request.headers.get("range")
    if range_header:
        try:
            unit, rng = range_header.split("=", 1)
            start_s, end_s = rng.split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
            end = min(end, size - 1)
        except ValueError:
            raise HTTPException(416, "Invalid Range")
        if start >= size:
            raise HTTPException(416, "Range out of bounds")
        length = end - start + 1

        def iter_file():
            with media_path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(1024 * 512, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            iter_file(),
            status_code=206,
            media_type=content_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(length),
            },
        )
    return FileResponse(media_path, media_type=content_type, headers={"Accept-Ranges": "bytes"})


@app.get("/media/{cid}/file")
def media_file(cid: str, request: Request):
    user = _user(request)
    if not auth.can_view_course(user, cid):
        raise HTTPException(403, "无权访问该课程")
    cdir = course_dir(cid)
    if not cdir.exists():
        raise HTTPException(404, "课程不存在")
    meta = read_json(cdir / "meta.json", {}) or {}
    media_path = Path(meta.get("media_path", ""))
    if not media_path.exists():
        # fall back to the material storage when the course references a material
        mid = meta.get("material_id", "")
        if mid:
            mat = read_json(material_dir(mid) / "material.json", {}) or {}
            media_path = Path(mat.get("media_path", ""))
        if not media_path.exists():
            raise HTTPException(404, "媒体文件不存在")
    return _stream_media(media_path, request)


# ---------------------------------------------------------------- static frontend

def _asset_version(name: str) -> str:
    """Cache-buster for a /static asset: its mtime as a unix timestamp.

    The frontend ships inside the image, so an asset's mtime moves exactly when
    the image is rebuilt. That replaces hand-bumping `?v=NN` in index.html —
    and a forgotten bump is precisely how the fixed mobile CSS once shipped
    stale to every browser still holding the old `?v=72`.
    """
    try:
        return str(int((APP_DIR / name).stat().st_mtime))
    except OSError:
        return "0"


@app.get("/")
def index():
    """Serve index.html with the `?v=__V__` placeholders filled in.

    index.html stays a plain file on disk (no template engine); the page is
    ~340 bytes, so a read + two string replaces per request is free.
    """
    html = (APP_DIR / "index.html").read_text(encoding="utf-8")
    for name in ("styles.css", "app.js"):
        html = html.replace(
            f"/static/{name}?v=__V__",
            f"/static/{name}?v={_asset_version(name)}",
        )
    return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=APP_DIR), name="static")


def _mark_interrupted_courses() -> None:
    """On startup, flag courses stuck in a running stage as cancelled.

    The pipeline runs in a daemon thread, so a container restart orphans it
    and leaves a frozen "transcribing…" status that both blocks /generate
    (409) and lies to the UI. After this sweep, such a course can be
    regenerated like any cancelled one.
    """
    running = {"transcribing", "subtitles", "ocr", "channels", "aligning", "generating"}
    courses_root = DATA_DIR / "courses"
    if not courses_root.exists():
        return
    for cdir in courses_root.iterdir():
        status_path = cdir / "status.json"
        if not status_path.exists():
            continue
        status = read_json(status_path, {}) or {}
        if status.get("stage") in running:
            set_stage(cdir.name, "cancelled", "服务重启，生成中断，请重新生成")
            log_event("pipeline", "检测到重启前的孤儿任务，已标记中断", course_id=cdir.name, level="warn")


_mark_interrupted_courses()

# start the daily auto-backup scheduler
threading.Thread(target=_backup_scheduler, daemon=True).start()


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
