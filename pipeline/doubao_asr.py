"""Volcano Engine (火山豆包) 大模型录音文件识别 adapter.

Why a separate module: Doubao's 录音文件识别 speaks its own v3 protocol
(submit -> poll query with status codes in RESPONSE HEADERS), so it cannot
go through the OpenAI-compatible path — and unlike Tencent it has NO inline
upload: the audio must be downloadable from a URL the engine can reach.

Protocol notes (verified against the official docs):
  * submit: POST {BASE}/submit, success = header X-Api-Status-Code == "20000000"
    (the body is empty; the task id is the X-Api-Request-Id WE generated).
  * query:  POST {BASE}/query with the SAME headers but X-Api-Request-Id set
    to the task id and body {}. Statuses: 20000001 processing,
    20000002 queued, 20000000 done, 20000003 silence, 45000001 bad request.
  * result body: {"result": [{"text", "utterances": [{"text", "start_time",
    "end_time"(ms)}]}]}.
  * auth, two generations — old: X-Api-App-Key (appid) + X-Api-Access-Key
    (token); new: X-Api-Key (api key) alone. We pick by whether an app_id
    was configured.
  * limits: <= 5GB / 5h per file; wav/mp3/ogg accepted.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Callable

import httpx

BASE = "https://openspeech.bytedance.com/api/v3/auc/bigmodel"

# 大模型录音文件识别 1.0 resource id (2.0 seed ASR would be volc.seedasr.auc)
RESOURCE_ID = "volc.bigasr.auc"

STATUS_OK = "20000000"
STATUS_PROCESSING = "20000001"
STATUS_QUEUED = "20000002"
STATUS_SILENCE = "20000003"
STATUS_BAD_REQUEST = "45000001"


def _auth_headers(app_id: str, api_key: str, request_id: str, resource_id: str) -> dict[str, str]:
    """Build request headers for either auth generation.

    An app_id switches to the legacy X-Api-App-Key + X-Api-Access-Key pair;
    without one the new-style X-Api-Key carries the credential alone.
    """
    headers = {
        "X-Api-Resource-Id": resource_id,
        "X-Api-Request-Id": request_id,
        "X-Api-Sequence": "-1",
        "Content-Type": "application/json",
    }
    if app_id:
        headers["X-Api-App-Key"] = app_id
        headers["X-Api-Access-Key"] = api_key
    else:
        headers["X-Api-Key"] = api_key
    return headers


def _header_status(r: httpx.Response) -> str:
    return (r.headers.get("X-Api-Status-Code") or "").strip()


def _parse_result(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn the query response into FILE-RELATIVE segments (times in seconds).

    The utterance timestamps (ms) are the real audio clock — no alignment
    needed. Offset invariant holds: the caller treats these as already on the
    media clock (offset 0) and still runs them through shift_to_wall.
    """
    segs: list[dict[str, Any]] = []
    for res in data.get("result") or []:
        for utt in res.get("utterances") or []:
            text = (utt.get("text") or "").strip()
            if not text:
                continue
            segs.append({
                "start": float(utt.get("start_time", 0)) / 1000.0,
                "end": float(utt.get("end_time", 0)) / 1000.0,
                "text": text,
                "lang": "",           # filled by the caller via detect_lang
                "source": "asr",
            })
    if not segs:
        raise RuntimeError("豆包识别成功但未返回 utterances 时间戳，无法构建字幕时间轴")
    return segs


def transcribe_url(
    audio_url: str,
    app_id: str = "",
    api_key: str = "",
    resource_id: str = RESOURCE_ID,
    model_name: str = "bigmodel",
    poll_interval: float = 3.0,
    poll_timeout: float = 3600.0,
    progress_cb: Callable[[float, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Submit a whole-recording recognition task and poll until done.

    ``audio_url`` must be reachable from Volcano's servers (Tailscale Funnel
    etc.); a signed expiring token in the query string is the credential.

    Returns FILE-RELATIVE segments (seconds, offset invariant).
    """
    if not (audio_url or "").strip():
        raise RuntimeError("豆包录音文件识别需要音频下载地址（URL）")
    if not (api_key or "").strip():
        raise RuntimeError("豆包 API Key 未配置")

    task_id = uuid.uuid4().hex
    headers = _auth_headers(app_id.strip(), api_key.strip(), task_id, resource_id)
    body = {
        "user": {"uid": app_id.strip() or "deepread"},
        "audio": {"format": "mp3", "url": audio_url},
        "request": {
            "model_name": model_name,
            "show_utterances": True,   # per-utterance ms timestamps — required
            "enable_punc": True,
        },
    }
    try:
        r = httpx.post(f"{BASE}/submit", headers=headers, json=body, timeout=60)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"豆包提交请求失败: {exc}") from exc
    status = _header_status(r)
    if status != STATUS_OK:
        raise RuntimeError(f"豆包任务提交失败({status or r.status_code}): {r.text[:200]}")

    query_headers = dict(headers)   # X-Api-Request-Id is already the task id
    deadline = time.time() + poll_timeout
    while True:
        if progress_cb:
            progress_cb(0.5, "豆包整段识别中…")
        time.sleep(poll_interval)
        try:
            r = httpx.post(f"{BASE}/query", headers=query_headers, json={}, timeout=60)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"豆包轮询请求失败: {exc}") from exc
        status = _header_status(r)
        if status in (STATUS_PROCESSING, STATUS_QUEUED):
            if time.time() > deadline:
                raise RuntimeError(f"豆包识别超时（>{poll_timeout:.0f}s），任务 id={task_id}")
            continue
        if status == STATUS_OK:
            return _parse_result(r.json())
        if status == STATUS_SILENCE:
            raise RuntimeError("豆包识别失败: 音频静音或无有效语音（20000003）")
        raise RuntimeError(f"豆包识别失败({status or r.status_code}): {r.text[:200]}")


def test_connection(app_id: str = "", api_key: str = "") -> tuple[bool, str]:
    """Cheap credential check that spends no recognition quota.

    We submit a structurally INVALID task (no audio block). The engine answers
    45000001 (parameter error) only after the signature verifies — an auth
    failure comes back as an HTTP 401/403 or a 4xxxxx auth status instead.
    """
    if not (api_key or "").strip():
        return False, "✗ 请填写豆包 API Key"
    request_id = uuid.uuid4().hex
    headers = _auth_headers(app_id.strip(), api_key.strip(), request_id, RESOURCE_ID)
    try:
        r = httpx.post(f"{BASE}/submit", headers=headers, json={"request": {}}, timeout=30)
    except httpx.HTTPError as exc:
        return False, f"✗ 连接失败: {exc}"
    status = _header_status(r)
    if status == STATUS_OK:
        return True, "✓ 凭证有效（任务已受理）"
    if status == STATUS_BAD_REQUEST:
        return True, "✓ 凭证有效（签名校验通过）"
    if r.status_code in (401, 403):
        return False, f"✗ 鉴权失败（HTTP {r.status_code}）: {r.text[:160]}"
    if status:
        return False, f"✗ 服务返回 {status}: {r.text[:160]}"
    return False, f"✗ 未知响应（HTTP {r.status_code}）: {r.text[:160]}"
