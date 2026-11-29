"""Tencent Cloud ASR (录音文件识别) adapter.

Why a separate module: Tencent uses TC3-HMAC-SHA256 request signing and an
async task model (CreateRecTask -> poll DescribeTaskStatus), so it cannot go
through the OpenAI-compatible `/audio/transcriptions` path.

Two upload channels:
  * SourceType=1 — inline base64 (``transcribe_native``). The files live on a
    private LAN, so this caps the request at 3.6MB base64; callers pass mp3
    segments (the segmented 兜底 path).
  * SourceType=0 — public URL (``transcribe_url``). The server hands Tencent a
    signed, expiring media URL (Tailscale Funnel etc.) and Tencent downloads
    the whole file itself — no size cap, one task for the entire recording.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

HOST = "asr.tencentcloudapi.com"
SERVICE = "asr"
VERSION = "2019-06-14"

# 5MB upstream cap applies to the base64 payload; stay a little under.
MAX_DATA_BYTES = 3_600_000

# How often the poll loop re-reports an unchanged status. Tencent exposes no
# percentage, so the only honest signal is the phase it returns (排队中/识别中)
# plus the elapsed wait; re-emitting the same phase every 10s keeps the panel
# alive without flooding the log.
PROGRESS_ROUND_SECONDS = 10.0

ProgressCb = Callable[[float, str], None]


def _required(value: str, field: str) -> str:
    """Return a stripped config value, or fail loudly.

    Nothing is ever substituted here. Which engine runs decides whether the free
    monthly grant applies or the account is charged per audio second, so it has
    to be the user's explicit choice; a missing setting must surface as an error
    instead of being silently replaced by a guess.
    """
    text = (value or "").strip()
    if not text:
        raise RuntimeError(
            f"腾讯云提供商未配置{field}：请到「设置 → API」里显式选中后重试"
            "（系统不会自动选择默认值）"
        )
    return text


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sign_request(
    secret_id: str, secret_key: str, action: str, payload: dict[str, Any], region: str
) -> tuple[str, dict[str, str]]:
    """Build the Authorization header per Tencent 签名方法 v3."""
    timestamp = int(time.time())
    date = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")

    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    ctype = "application/json; charset=utf-8"

    canonical_headers = f"content-type:{ctype}\nhost:{HOST}\n"
    signed_headers = "content-type;host"
    hashed_payload = hashlib.sha256(body.encode("utf-8")).hexdigest()
    canonical_request = "\n".join(
        ["POST", "/", "", canonical_headers, signed_headers, hashed_payload]
    )

    scope = f"{date}/{SERVICE}/tc3_request"
    string_to_sign = "\n".join([
        "TC3-HMAC-SHA256",
        str(timestamp),
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    k_date = _hmac(("TC3" + secret_key).encode("utf-8"), date)
    k_service = _hmac(k_date, SERVICE)
    k_signing = _hmac(k_service, "tc3_request")
    signature = hmac.new(
        k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    auth = (
        f"TC3-HMAC-SHA256 Credential={secret_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    headers = {
        "Authorization": auth,
        "Content-Type": ctype,
        "Host": HOST,
        "X-TC-Action": action,
        "X-TC-Timestamp": str(timestamp),
        "X-TC-Version": VERSION,
        "X-TC-Region": _required(region, "地域"),
    }
    return body, headers


def _call(
    secret_id: str,
    secret_key: str,
    action: str,
    payload: dict[str, Any],
    region: str,
    timeout: float = 60.0,
) -> dict[str, Any]:
    body, headers = _sign_request(secret_id, secret_key, action, payload, region)
    r = httpx.post(f"https://{HOST}", headers=headers, content=body.encode("utf-8"), timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"腾讯云 {action} 返回非 JSON（HTTP {r.status_code}）: {r.text[:200]}")
    resp = data.get("Response") or {}
    if resp.get("Error"):
        err = resp["Error"]
        raise RuntimeError(f"腾讯云 {action} 失败: {err.get('Code')} {err.get('Message')}")
    if r.status_code != 200:
        raise RuntimeError(f"腾讯云 {action} HTTP {r.status_code}: {r.text[:200]}")
    return resp


def _poll_task(
    secret_id: str,
    secret_key: str,
    task_id: Any,
    region: str,
    poll_interval: float,
    poll_timeout: float,
    progress_cb: ProgressCb | None = None,
    note_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Poll DescribeTaskStatus until the task settles.

    Status codes: 0=waiting, 1=doing, 2=success, 3=failed.
    Returns the ``Data`` object of the successful DescribeTaskStatus response.

    ``progress_cb(frac, msg)`` drives the live panel; ``note_cb(msg)`` marks a
    milestone worth a permanent log line (completion / failure). Everything the
    API actually returns — TaskId, phase, audio duration, sentence count,
    ErrorMsg — is surfaced instead of being dropped.
    """
    deadline = time.time() + poll_timeout
    started = time.time()
    last_status = None
    last_emit = 0.0
    while True:
        if time.time() > deadline:
            raise RuntimeError(f"腾讯云识别超时（>{poll_timeout:.0f}s），TaskId={task_id}")
        time.sleep(poll_interval)
        st = _call(secret_id, secret_key, "DescribeTaskStatus", {"TaskId": task_id}, region)
        data = st.get("Data") or {}
        status = data.get("Status")
        if status == 2:
            segments = _parse_result(data)
            # AudioDuration is already seconds (Float) per Tencent's docs —
            # do NOT divide by 1000 (EndMs/StartMs are the ms fields).
            audio = float(data.get("AudioDuration") or 0)
            msg = f"识别完成 · 音频 {audio:.1f}s · {len(segments)} 句（TaskId={task_id}）"
            if progress_cb:
                progress_cb(0.9, msg)
            if note_cb:
                note_cb(msg)
            return data
        if status == 3:
            msg = f"腾讯云识别失败: {data.get('ErrorMsg') or '未知原因'}（TaskId={task_id}）"
            if note_cb:
                note_cb(msg)
            raise RuntimeError(msg)
        if status not in (0, 1):
            continue                      # unknown/absent status: keep waiting
        elapsed = time.time() - started
        if progress_cb and (status != last_status
                            or elapsed - last_emit >= PROGRESS_ROUND_SECONDS):
            last_status, last_emit = status, elapsed
            # 0.2 while queued, 0.6 while recognising — coarse phase markers, not
            # a fabricated percentage (the API gives us nothing finer).
            progress_cb(0.2 if status == 0 else 0.6,
                        f"腾讯云{'排队中' if status == 0 else '识别中'}"
                        f" · 已等待 {elapsed:.0f}s（TaskId={task_id}）")


def _word_spans(item: dict[str, Any]) -> list[list[float]]:
    """Word-level speech intervals (seconds) from one SentenceDetail.

    ResTextFormat=3 (and 1/2) return a ``Words`` array with per-word
    ``OffsetStartMs`` / ``OffsetEndMs``. Verified against a live response:
    those offsets are RELATIVE TO THE SENTENCE (seg 11560..13640 ms carries
    words 0..2080 ms — exactly the sentence width), so they must be rebased
    onto StartMs here. Downstream (fusion tighten / rescue / hole-fill trim,
    shift_to_wall) treats ``speech`` as file-relative media time, same basis
    as ``start`` / ``end``; raw sentence-relative values would smear every
    sentence after the first back onto the head of the timeline and let its
    "words" erase the captions living there.

    These are the recogniser's own finest audio evidence: a sentence whose
    span (StartMs..EndMs) is much wider than its words actually spoke leaves
    the rest as silence or speech the engine failed to transcribe — both are
    holes the caption channel may fill.
    """
    base = float(item.get("StartMs", 0) or 0)
    spans: list[list[float]] = []
    for w in item.get("Words") or []:
        try:
            ws = (base + float(w.get("OffsetStartMs", 0) or 0)) / 1000.0
            we = (base + float(w.get("OffsetEndMs", 0) or 0)) / 1000.0
        except (TypeError, ValueError):
            continue
        if we > ws:
            spans.append([round(ws, 3), round(we, 3)])
    return spans


def _parse_result(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn a settled DescribeTaskStatus payload into FILE-RELATIVE segments.

    Times stay file-relative (offset invariant): the caller converts to wall
    clock via shift_to_wall — the only relative->absolute conversion point.
    Each segment carries ``speech`` — its word-level intervals — when the
    engine returned them; downstream fusion trims against these instead of
    the (sometimes much wider) sentence span.
    """
    segments: list[dict[str, Any]] = []
    for item in data.get("ResultDetail") or []:
        text = (item.get("FinalSentence") or "").strip()
        if not text:
            continue
        seg = {
            "start": float(item.get("StartMs", 0)) / 1000.0,
            "end": float(item.get("EndMs", 0)) / 1000.0,
            "text": text,
            "lang": "",
            "source": "asr",
            "speaker": item.get("SpeakerId"),
        }
        spans = _word_spans(item)
        if spans:
            seg["speech"] = spans
        segments.append(seg)
    return segments


def _submit_task(
    secret_id: str,
    secret_key: str,
    create_payload: dict[str, Any],
    region: str,
) -> tuple[Any, str]:
    """CreateRecTask and return ``(TaskId, RequestId)``.

    RequestId is kept because it is the only handle Tencent support can look a
    failed task up by — dropping it made every ticket start from scratch.
    """
    resp = _call(secret_id, secret_key, "CreateRecTask", create_payload, region, timeout=120)
    task_id = (resp.get("Data") or {}).get("TaskId")
    if not task_id:
        raise RuntimeError(f"腾讯云未返回 TaskId: {json.dumps(resp)[:200]}")
    return task_id, str(resp.get("RequestId") or "")


def _submit(
    secret_id: str,
    secret_key: str,
    create_payload: dict[str, Any],
    region: str,
    progress_cb: ProgressCb | None,
    note_cb: Callable[[str], None] | None,
    label: str,
) -> Any:
    """Submit + announce the task id, then return it for polling."""
    task_id, request_id = _submit_task(secret_id, secret_key, create_payload, region)
    if note_cb:
        ident = f"TaskId={task_id}"
        if request_id:
            ident += f" · RequestId={request_id}"
        note_cb(f"已提交{label}，腾讯侧排队中（{ident}）")
    return task_id


def transcribe_native(
    part: Path,
    secret_id: str,
    secret_key: str,
    region: str = "",
    engine: str = "",
    poll_interval: float = 2.0,
    poll_timeout: float = 300.0,
    progress_cb: ProgressCb | None = None,
    note_cb: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Transcribe one audio file via inline base64 (SourceType=1).

    Returns segments with absolute file-relative times (caller adds its own
    offset). ResTextFormat=3 is used so Tencent splits the result at
    punctuation, which is exactly what subtitles need.
    """
    raw = part.read_bytes()
    if len(raw) > MAX_DATA_BYTES:
        raise RuntimeError(
            f"音频过大（{len(raw)/1048576:.1f}MB），腾讯云直传上限约 3.6MB；请缩短切段或降低码率。"
        )
    data_b64 = base64.b64encode(raw).decode()

    create_payload = {
        "EngineModelType": _required(engine, "识别引擎"),
        "ChannelNum": 1,          # 16k audio must be mono
        "ResTextFormat": 3,       # split at punctuation — subtitle friendly
        "SourceType": 1,          # inline base64 (segmented 兜底 path)
        "Data": data_b64,
        "DataLen": len(raw),
    }
    task_id = _submit(secret_id, secret_key, create_payload, region,
                      progress_cb, note_cb, "腾讯云识别任务")
    data = _poll_task(secret_id, secret_key, task_id, region, poll_interval, poll_timeout,
                      progress_cb=progress_cb, note_cb=note_cb)
    return _parse_result(data)


def transcribe_url(
    audio_url: str,
    secret_id: str,
    secret_key: str,
    region: str = "",
    engine: str = "",
    poll_interval: float = 2.0,
    poll_timeout: float = 3600.0,
    progress_cb: ProgressCb | None = None,
    note_cb: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Transcribe a whole recording from a public URL (SourceType=0).

    ``audio_url`` must be reachable from Tencent's servers (e.g. through
    Tailscale Funnel). A signed, expiring token in the query string IS the
    credential — no session cookie is involved. The URL should point at
    already-compressed mono 16k audio so the download stays small.

    Returns FILE-RELATIVE segments (offset invariant), same as transcribe_native.
    """
    if not (audio_url or "").strip():
        raise RuntimeError("腾讯云 URL 识别需要音频下载地址")
    create_payload = {
        "EngineModelType": _required(engine, "识别引擎"),
        "ChannelNum": 1,
        "ResTextFormat": 3,
        "SourceType": 0,          # pull from Url — no size cap
        "Url": audio_url,
    }
    task_id = _submit(secret_id, secret_key, create_payload, region,
                      progress_cb, note_cb, "腾讯云整段识别任务")
    data = _poll_task(secret_id, secret_key, task_id, region, poll_interval, poll_timeout,
                      progress_cb=progress_cb, note_cb=note_cb)
    return _parse_result(data)


def test_connection(
    secret_id: str, secret_key: str, region: str = ""
) -> tuple[bool, str]:
    """Cheap credential check.

    A bogus TaskId returns FailedOperation.NoSuchTask when the signature is
    valid, and AuthFailure.* when it is not — that distinction lets us verify
    credentials without spending any transcription quota.
    """
    try:
        _call(secret_id, secret_key, "DescribeTaskStatus", {"TaskId": 1}, region, timeout=20)
        return True, "✓ 凭证有效"
    except RuntimeError as exc:
        msg = str(exc)
        if "NoSuchTask" in msg:
            return True, "✓ 凭证有效（签名校验通过）"
        if "AuthFailure" in msg:
            if "SecretIdNotFound" in msg or "InvalidSecretId" in msg:
                return False, "✗ SecretId 不存在，请检查密钥对的 SecretId"
            if "SignatureFailure" in msg:
                return False, "✗ 签名校验失败，SecretKey 可能不正确"
            return False, f"✗ 鉴权失败: {msg[:160]}"
        if "ServiceIsolate" in msg or "UserHasNoFreeAmount" in msg:
            return False, f"✗ 账号未开通服务或额度耗尽: {msg[:140]}"
        return False, f"✗ {msg[:180]}"
