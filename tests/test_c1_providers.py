"""Tests for batch-2 C1' — provider modules, mode routing, filetrans, tokens.

Covers:
  * Tencent SourceType=0 URL path: request format (Url, no inline Data,
    ResTextFormat=3, mono), poll-until-settled, file-relative segment parse;
  * Tencent SourceType=1 inline path still intact (request format only);
  * TC3 signing: Authorization header structure;
  * Doubao: both auth generations (X-Api-Key vs App-Key+Access-Key), submit
    body format, header-status polling (20000001/20000002/20000000), utterance
    ms -> s conversion, quota-free credential probe;
  * mode routing fix: "XingChenASR" on a non-DashScope host must NOT go to
    the DashScope native endpoint; DashScope ASR models still do;
  * _provider routing for kinds doubao / groq / tencent;
  * signed media tokens: round trip, persistence, wrong mid/token;
  * filetrans safety net: envelope violation -> one retry -> drop;
  * degrade chain: Doubao without a public URL raises (no inline fallback),
    Doubao with a URL transcribes whole-file, missing tencent URL degrades.

All credentials are FAKE — no network access happens (httpx/`_call` are
stubbed at module boundaries).

Run:  python -m pytest tests/test_c1_providers.py -v
  or: python tests/test_c1_providers.py
"""
from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

import pipeline.doubao_asr as doubao
import pipeline.media_token as mt
import pipeline.tencent_asr as tc
import pipeline.transcribe as tr


class _Resp:
    """Minimal httpx.Response stand-in (headers + json body)."""

    def __init__(self, headers: dict[str, str], body: Any = None,
                 status_code: int = 200, text: str = ""):
        self.headers = headers
        self._body = body
        self.status_code = status_code
        self.text = text or (json.dumps(body) if body is not None else "")

    def json(self) -> Any:
        return self._body


# --------------------------------------------------------------------------
# Tencent: TC3 signing structure
# --------------------------------------------------------------------------

def test_tencent_sign_request_header_structure():
    body, headers = tc._sign_request("AKIDfake", "fakekey", "CreateRecTask",
                                     {"SourceType": 0}, "ap-shanghai")
    assert headers["Authorization"].startswith("TC3-HMAC-SHA256 Credential=AKIDfake/")
    assert "SignedHeaders=content-type;host" in headers["Authorization"]
    assert headers["X-TC-Action"] == "CreateRecTask"
    assert headers["X-TC-Version"] == tc.VERSION
    assert headers["X-TC-Region"] == "ap-shanghai"
    assert headers["Content-Type"].startswith("application/json")
    assert body == json.dumps({"SourceType": 0}, separators=(",", ":"), ensure_ascii=False)


# --------------------------------------------------------------------------
# Tencent: SourceType=0 URL path
# --------------------------------------------------------------------------

def test_tencent_transcribe_url_request_format_and_parse(monkeypatch):
    captured: dict[str, Any] = {}

    def fake_call(secret_id, secret_key, action, payload, region, timeout=60.0):
        captured.setdefault("actions", []).append(action)
        if action == "CreateRecTask":
            captured["payload"] = payload
            return {"Data": {"TaskId": 4242}}
        assert action == "DescribeTaskStatus"
        assert payload == {"TaskId": 4242}
        return {"Data": {"Status": 2, "ResultDetail": [
            {"StartMs": 500, "EndMs": 2000, "FinalSentence": "你好世界", "SpeakerId": 0},
            {"StartMs": 2100, "EndMs": 2600, "FinalSentence": "", "SpeakerId": 0},
        ]}}

    monkeypatch.setattr(tc, "_call", fake_call)
    segs = tc.transcribe_url("https://pub.example/media/m1/audio.mp3?token=t&e=1",
                             secret_id="AKIDfake", secret_key="fakekey",
                             region="ap-shanghai", engine="16k_zh_en",
                             poll_interval=0.0)
    # request format: URL source, whole file, punctuation split, mono 16k
    assert captured["actions"][0] == "CreateRecTask"
    assert "DescribeTaskStatus" in captured["actions"]
    p = captured["payload"]
    assert p["SourceType"] == 0
    assert p["Url"] == "https://pub.example/media/m1/audio.mp3?token=t&e=1"
    assert "Data" not in p and "DataLen" not in p
    assert p["ResTextFormat"] == 3
    assert p["ChannelNum"] == 1
    # the configured engine is passed through verbatim — nothing is substituted
    assert p["EngineModelType"] == "16k_zh_en"
    # file-relative parse: empty sentences dropped, ms -> s
    assert len(segs) == 1
    assert segs[0]["start"] == 0.5 and segs[0]["end"] == 2.0
    assert segs[0]["text"] == "你好世界"
    assert segs[0]["source"] == "asr"


def test_tencent_transcribe_url_rejects_empty_url():
    import pytest
    with pytest.raises(RuntimeError, match="音频下载地址"):
        tc.transcribe_url("", secret_id="a", secret_key="b")


# --------------------------------------------------------------------------
# No-default policy: a missing engine / region must fail loudly
# --------------------------------------------------------------------------

def test_tencent_engine_has_no_default():
    """A missing engine is an error, not a silent substitution.

    The engine decides whether the 10h/month free grant applies or the account
    is billed per audio second, so guessing it is never acceptable.
    """
    import pytest
    for blank in ("", "   "):
        with pytest.raises(RuntimeError, match="识别引擎"):
            tc.transcribe_url("https://x/a.mp3", secret_id="a", secret_key="b",
                              region="ap-guangzhou", engine=blank, poll_interval=0.0)
    assert not hasattr(tc, "DEFAULT_ENGINE"), "the engine default must stay deleted"


def test_tencent_region_has_no_default():
    import pytest
    # _sign_request fails before any network call is attempted
    with pytest.raises(RuntimeError, match="地域"):
        tc.transcribe_url("https://x/a.mp3", secret_id="a", secret_key="b",
                          engine="16k_zh-PY", poll_interval=0.0)


def test_tencent_url_reports_task_progress(monkeypatch):
    """TaskId / phase / audio duration / sentence count reach the UI.

    Tencent exposes no percentage, so the poll loop reports the phase it can
    vouch for plus the elapsed wait — and drops none of the fields it gets.
    """
    rounds = [{"Data": {"Status": 0, "TaskId": 99}},
              {"Data": {"Status": 2, "AudioDuration": 12.5, "ResultDetail": [
                  {"StartMs": 0, "EndMs": 1200, "FinalSentence": "你好"},
                  {"StartMs": 1300, "EndMs": 2400, "FinalSentence": ""},
                  {"StartMs": 2500, "EndMs": 3600, "FinalSentence": "世界"}]}}]

    def fake_call(secret_id, secret_key, action, payload, region, timeout=60.0):
        if action == "CreateRecTask":
            return {"Data": {"TaskId": 99}, "RequestId": "req-abc"}
        return rounds.pop(0)

    monkeypatch.setattr(tc, "_call", fake_call)
    progress: list[str] = []
    notes: list[str] = []
    segs = tc.transcribe_url(
        "https://x/a.mp3", secret_id="a", secret_key="b",
        region="ap-guangzhou", engine="16k_zh-PY", poll_interval=0.0,
        progress_cb=lambda p, m: progress.append(m), note_cb=notes.append)

    assert len(segs) == 2                                   # empty sentence dropped
    assert any("TaskId=99" in n and "RequestId=req-abc" in n for n in notes), notes
    assert any("排队中" in m and "TaskId=99" in m for m in progress), progress
    done = [m for m in progress if "识别完成" in m]
    assert done and "12.5s" in done[0] and "2 句" in done[0], progress
    assert any("识别完成" in n for n in notes), notes


def test_tencent_failure_reports_error_detail(monkeypatch):
    """A failed task surfaces ErrorMsg instead of a bare 'unknown reason'."""
    import pytest

    def fake_call(secret_id, secret_key, action, payload, region, timeout=60.0):
        if action == "CreateRecTask":
            return {"Data": {"TaskId": 7}}
        return {"Data": {"Status": 3, "ErrorMsg": "FailedOperation.UserHasNoAmount"}}

    monkeypatch.setattr(tc, "_call", fake_call)
    notes: list[str] = []
    with pytest.raises(RuntimeError, match="UserHasNoAmount"):
        tc.transcribe_url("https://x/a.mp3", secret_id="a", secret_key="b",
                          region="ap-guangzhou", engine="16k_zh-PY",
                          poll_interval=0.0, note_cb=notes.append)
    assert any("UserHasNoAmount" in n for n in notes), notes


def test_generate_guard_reports_missing_engine_and_region(app_api):
    """The pre-flight guard names the missing setting instead of falling back.

    Engines are a multi-select pool referenced by the ASR role (asr_models):
    an empty selection is the "engine missing" case; the region still lives
    on the provider.
    """
    import pytest
    from conftest import TENCENT

    _, server = app_api
    # no engines selected for the tencent ASR role
    cfg = {"providers": [dict(TENCENT)], "asr_provider": "tc1", "asr_models": []}
    with pytest.raises(Exception) as exc:
        server._ensure_asr_provider_ready(cfg)
    assert "识别引擎未配置" in str(getattr(exc.value, "detail", exc.value))

    prov = dict(TENCENT)
    prov["region"] = ""
    cfg = {"providers": [prov], "asr_provider": "tc1", "asr_models": ["16k_zh"]}
    with pytest.raises(Exception) as exc:
        server._ensure_asr_provider_ready(cfg)
    assert "地域未配置" in str(getattr(exc.value, "detail", exc.value))


def test_engine_pool_roundtrip_via_config_api(app_api):
    """Engines live in global_models[pid]; the ASR role picks from that pool.

    put_config prunes asr_models against the pool, keeps the picked order and
    syncs asr_model to the first pick — exactly the model contract, engines
    included.     The legacy per-provider `engine` field is gone.
    """
    import pytest
    from conftest import TENCENT

    client, _ = app_api
    assert client.put("/api/config", json={"providers": [dict(TENCENT)]}).status_code == 200
    body = {
        "global_models": {"tc1": ["16k_zh", "16k_en"]},
        "asr_provider": "tc1",
        "asr_models": ["16k_zh", "16k_en"],
    }
    assert client.put("/api/config", json=body).status_code == 200
    cfg = client.get("/api/config").json()
    assert cfg["global_models"]["tc1"] == ["16k_zh", "16k_en"]
    assert cfg["asr_models"] == ["16k_zh", "16k_en"]
    assert cfg["asr_model"] == "16k_zh"
    prov = next(p for p in cfg["providers"] if p["id"] == "tc1")
    assert "engine" not in prov, "the per-provider engine field must stay deleted"

    # a pick outside the pool is pruned
    assert client.put("/api/config", json={
        "asr_models": ["16k_zh", "16k_bogus"],
    }).status_code == 200
    cfg = client.get("/api/config").json()
    assert cfg["asr_models"] == ["16k_zh"]


def test_legacy_engine_field_migrates_to_pool(app_api, tmp_path):
    """A config.json written by the old code (provider carries `engine`)
    migrates once on load: engine -> global_models[pid] + asr_models seed."""
    import json

    _, server = app_api
    old_cfg = {
        "providers": [{
            "id": "tc1", "name": "腾讯云", "kind": "tencent",
            "secret_id": "AKIDfake", "secret_key": "fakesecret",
            "region": "ap-shanghai", "engine": "16k_zh",
        }],
        "asr_provider": "tc1", "asr_mode": "segmented",
    }
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(old_cfg), encoding="utf-8")
    import pytest
    mp = pytest.MonkeyPatch()
    mp.setattr(server, "CONFIG_PATH", cfg_path)
    try:
        cfg = server.load_config()
    finally:
        mp.undo()
    assert cfg["global_models"]["tc1"] == ["16k_zh"]
    assert cfg["asr_models"] == ["16k_zh"]
    assert cfg["asr_model"] == "16k_zh"
    prov = next(p for p in cfg["providers"] if p["id"] == "tc1")
    assert "engine" not in prov
    # persisted, so the migration runs exactly once
    on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "engine" not in next(p for p in on_disk["providers"] if p["id"] == "tc1")



def test_tencent_transcribe_native_inline_format(monkeypatch, tmp_path):
    captured: dict[str, Any] = {}
    monkeypatch.setattr(tc, "_call", lambda *a, **k: (
        captured.__setitem__("payload", a[3]) or {"Data": {"TaskId": 7}}) if a[2] == "CreateRecTask"
        else {"Data": {"Status": 3, "ErrorMsg": "boom"}})

    part = tmp_path / "seg.mp3"
    raw = b"fakeaudio" * 10
    part.write_bytes(raw)
    try:
        tc.transcribe_native(part, "AKIDfake", "fakekey", region="ap-guangzhou",
                             engine="16k_zh-PY", poll_interval=0.0)
    except RuntimeError:
        pass  # poll failure is fine — we only assert the CREATE format
    p = captured["payload"]
    assert p["SourceType"] == 1
    assert p["Data"] == base64.b64encode(raw).decode()
    assert p["DataLen"] == len(raw)
    assert p["ResTextFormat"] == 3


# --------------------------------------------------------------------------
# Doubao: auth generations, submit format, header-status polling
# --------------------------------------------------------------------------

def test_doubao_auth_headers_new_vs_old():
    new = doubao._auth_headers("", "apikey", "req-1", doubao.RESOURCE_ID)
    assert new["X-Api-Key"] == "apikey"
    assert "X-Api-App-Key" not in new and "X-Api-Access-Key" not in new
    assert new["X-Api-Resource-Id"] == doubao.RESOURCE_ID
    assert new["X-Api-Request-Id"] == "req-1"
    assert new["X-Api-Sequence"] == "-1"
    old = doubao._auth_headers("1300", "accesstoken", "req-2", doubao.RESOURCE_ID)
    assert old["X-Api-App-Key"] == "1300"
    assert old["X-Api-Access-Key"] == "accesstoken"
    assert "X-Api-Key" not in old


def test_doubao_transcribe_url_submit_query_parse(monkeypatch):
    posts: list[dict[str, Any]] = []
    query_rounds = [
        _Resp({"X-Api-Status-Code": doubao.STATUS_PROCESSING}, body=None),
        _Resp({"X-Api-Status-Code": doubao.STATUS_OK}, body={"result": [
            {"text": "hello world",
             "utterances": [
                 {"text": "hello", "start_time": 1000, "end_time": 3000},
                 {"text": "world", "start_time": 3100, "end_time": 5400},
             ]},
        ]}),
    ]

    def fake_post(url, headers=None, json=None, timeout=None):
        posts.append({"url": url, "headers": headers or {}, "json": json})
        if url.endswith("/submit"):
            return _Resp({"X-Api-Status-Code": doubao.STATUS_OK}, body=None)
        return query_rounds.pop(0)

    monkeypatch.setattr(doubao.httpx, "post", fake_post)
    segs = doubao.transcribe_url(
        "https://pub.example/media/m2/audio.mp3?token=tok&e=99",
        app_id="", api_key="fakekey", poll_interval=0.0)
    assert segs == [
        {"start": 1.0, "end": 3.0, "text": "hello", "lang": "", "source": "asr"},
        {"start": 3.1, "end": 5.4, "text": "world", "lang": "", "source": "asr"},
    ]
    submit = posts[0]
    assert submit["url"] == f"{doubao.BASE}/submit"
    assert submit["headers"]["X-Api-Key"] == "fakekey"
    assert submit["json"]["audio"] == {
        "format": "mp3", "url": "https://pub.example/media/m2/audio.mp3?token=tok&e=99"}
    assert submit["json"]["request"]["model_name"] == "bigmodel"
    assert submit["json"]["request"]["show_utterances"] is True
    assert submit["json"]["request"]["enable_punc"] is True
    # the task id is OUR request id, reused as X-Api-Request-Id on every query
    task_id = submit["headers"]["X-Api-Request-Id"]
    assert posts[1]["url"] == f"{doubao.BASE}/query"
    assert posts[1]["headers"]["X-Api-Request-Id"] == task_id
    assert posts[1]["json"] == {}


def test_doubao_transcribe_url_failure_status_raises(monkeypatch):
    def fake_post(url, headers=None, json=None, timeout=None):
        if url.endswith("/submit"):
            return _Resp({"X-Api-Status-Code": doubao.STATUS_OK}, body=None)
        return _Resp({"X-Api-Status-Code": "45000001"}, body=None, text="bad request")

    monkeypatch.setattr(doubao.httpx, "post", fake_post)
    try:
        doubao.transcribe_url("https://x/a.mp3", api_key="k", poll_interval=0.0)
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        assert "45000001" in str(exc)


def test_doubao_test_connection_probes_without_quota(monkeypatch):
    # 45000001 (parameter error) means the signature verified — credentials ok
    monkeypatch.setattr(doubao.httpx, "post", lambda *a, **k: _Resp(
        {"X-Api-Status-Code": doubao.STATUS_BAD_REQUEST}, body=None))
    ok, detail = doubao.test_connection("", "fakekey")
    assert ok and "凭证有效" in detail
    # HTTP 401 -> bad credentials
    monkeypatch.setattr(doubao.httpx, "post", lambda *a, **k: _Resp(
        {}, body=None, status_code=401))
    ok, detail = doubao.test_connection("", "fakekey")
    assert not ok


# --------------------------------------------------------------------------
# Mode routing (XingChen must not hit the DashScope native endpoint)
# --------------------------------------------------------------------------

def test_native_routing_requires_dashscope_host():
    # "XingChenASR" contains the "asr" substring but lives on SiliconFlow:
    # routing it to DashScope's native endpoint is exactly the bug this fixes
    assert tr.is_native_asr_model("XingChenASR-V3.2", "https://api.siliconflow.cn/v1") is False
    assert tr.mode_for_model("XingChenASR-V3.2", "https://api.siliconflow.cn/v1") == "api"
    # DashScope ASR models keep the native path (word timestamps)
    assert tr.is_native_asr_model(
        "qwen-audio-3.0-asr-flash", "https://dashscope.aliyuncs.com/compatible-mode/v1") is True
    assert tr.mode_for_model(
        "qwen3-asr-flash", "https://dashscope.aliyuncs.com/api/v1") == "native"
    assert tr.mode_for_model(
        "fun-asr-2p", "https://dashscope.aliyuncs.com/compatible-mode/v1") == "native"
    # realtime needs a WebSocket session, omni is chat-style
    assert tr.mode_for_model("paraformer-realtime", "https://dashscope.aliyuncs.com") != "native"
    assert tr.mode_for_model("qwen3-omni-flash", "https://dashscope.aliyuncs.com/compatible-mode/v1") == "chat"
    assert tr.mode_for_model("whisper-large-v3", "https://api.groq.com/openai/v1") == "api"


def test_provider_routes_by_kind():
    doubao_cfg = {"providers": [{"id": "d1", "kind": "doubao", "api_key": "k", "app_id": "a"}],
                  "asr_provider": "d1", "asr_model": "anything"}
    prov = tr._provider(doubao_cfg)
    assert prov["mode"] == "doubao" and prov["app_id"] == "a"

    groq_cfg = {"providers": [{"id": "g1", "kind": "groq", "api_key": "k", "base_url": ""}],
                "asr_provider": "g1", "asr_model": "whisper-large-v3"}
    import pytest
    # an empty Base URL is a config error, never silently replaced by the
    # well-known Groq endpoint
    with pytest.raises(RuntimeError, match="Base URL"):
        tr._provider(groq_cfg)
    groq_cfg["providers"][0]["base_url"] = "https://api.groq.com/openai/v1"
    prov = tr._provider(groq_cfg)
    assert prov["mode"] == "api"
    assert prov["base_url"] == "https://api.groq.com/openai/v1"

    tc_cfg = {"providers": [{"id": "t1", "kind": "tencent", "secret_id": "sid", "secret_key": "sk"}],
              "asr_provider": "t1", "asr_model": "x"}
    assert tr._provider(tc_cfg)["mode"] == "tencent"


# --------------------------------------------------------------------------
# Signed media tokens
# --------------------------------------------------------------------------

def test_media_token_round_trip_and_persistence(tmp_path):
    f = tmp_path / "secret.key"
    secret1 = mt.load_or_create_secret(f)
    assert f.exists() and len(secret1) >= 32
    assert mt.load_or_create_secret(f) == secret1          # stable across restarts
    exp = int(time.time()) + 3600
    tok = mt.make_media_token(secret1, "m1", exp)
    assert mt.verify_media_token(secret1, "m1", tok, exp)
    assert not mt.verify_media_token(secret1, "m2", tok, exp)   # wrong material
    assert not mt.verify_media_token(secret1, "m1", "deadbeef", exp)
    assert not mt.verify_media_token(secret1, "m1", "", exp)
    # a truncated/foreign secret must not validate the token
    assert not mt.verify_media_token(b"x" * 32, "m1", tok, exp)


# --------------------------------------------------------------------------
# Whole-file path: envelope safety net + degrade chain
# --------------------------------------------------------------------------

def _prov(mode: str, **extra: Any) -> dict[str, Any]:
    base = {"mode": mode, "model": "x", "provider_id": "p1",
            "base_url": "", "api_key": "", "secret_id": "sid", "secret_key": "sk",
            "app_id": "", "region": "ap-guangzhou", "engines": ["16k_en"]}
    base.update(extra)
    return base


def test_whole_file_envelope_violation_retry_then_keep(monkeypatch):
    calls = {"n": 0}

    def fake_url(audio_url, secret_id="", secret_key="", **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return [{"start": 1.0, "end": 5.0, "text": "ok", "lang": "", "source": "asr"},
                    {"start": 500.0, "end": 520.0, "text": "bogus", "lang": "", "source": "asr"}]
        return [{"start": 1.0, "end": 5.0, "text": "ok", "lang": "", "source": "asr"},
                {"start": 6.0, "end": 9.0, "text": "fine now", "lang": "", "source": "asr"}]

    monkeypatch.setattr(tc, "transcribe_url", fake_url)
    monkeypatch.setattr(tr, "probe_duration", lambda p: 100.0)
    segs = tr._transcribe_whole_file(_prov("tencent"), "x", Path("media.mp4"), "https://u")
    assert calls["n"] == 2                      # one retry happened
    assert [s["text"] for s in segs] == ["ok", "fine now"]
    assert all(0 <= s["start"] <= s["end"] <= 101.0 for s in segs)


def test_whole_file_envelope_persistent_violation_drops(monkeypatch):
    def fake_url(audio_url, secret_id="", secret_key="", **kw):
        return [{"start": 1.0, "end": 5.0, "text": "ok", "lang": "", "source": "asr"},
                {"start": 500.0, "end": 520.0, "text": "bogus", "lang": "", "source": "asr"}]

    monkeypatch.setattr(tc, "transcribe_url", fake_url)
    monkeypatch.setattr(tr, "probe_duration", lambda p: 100.0)
    segs = tr._transcribe_whole_file(_prov("tencent"), "x", Path("media.mp4"), "https://u")
    assert [s["text"] for s in segs] == ["ok"]  # offender dropped, never passed on


def test_doubao_without_public_url_raises_loudly():
    # Doubao has NO inline channel: without a URL there is no fallback
    cfg = {"providers": [{"id": "d1", "kind": "doubao", "api_key": "AK"}],
           "asr_provider": "d1", "asr_mode": "segmented"}
    try:
        tr.transcribe(Path("media.mp4"), cfg, Path("."), audio_url="")
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        assert "公网回调域名" in str(exc)


def test_doubao_whole_file_via_transcribe(monkeypatch, tmp_path):
    seen: dict[str, Any] = {}
    monkeypatch.setattr(tr, "probe_duration", lambda p: 100.0)

    def fake_doubao_url(audio_url, app_id="", api_key="", **kw):
        seen["url"] = audio_url
        seen["app_id"] = app_id
        seen["api_key"] = api_key
        return [{"start": 0.0, "end": 2.0, "text": "hey", "lang": "", "source": "asr"}]

    monkeypatch.setattr(doubao, "transcribe_url", fake_doubao_url)
    cfg = {"providers": [{"id": "d1", "kind": "doubao", "api_key": "AK", "app_id": "APP"}],
           "asr_provider": "d1", "asr_model": "bigmodel", "asr_mode": "segmented"}
    segs = tr.transcribe(Path("media.mp4"), cfg, tmp_path, audio_url="https://u/a.mp3")
    assert seen == {"url": "https://u/a.mp3", "app_id": "APP", "api_key": "AK"}
    assert segs[0]["text"] == "hey" and segs[0]["start"] == 0.0


def test_tencent_filetrans_without_url_degrades_to_segmented(monkeypatch, tmp_path):
    """filetrans + no audio_url -> log + fall through to the segmented path.

    We assert the degrade by stubbing the first segmented-stage step
    (extract_audio) to raise PipelineCancelled: reaching it proves the
    whole-file engine was NEVER called and the segmented path was entered.
    """
    engine_calls = {"n": 0}

    def fake_url(*a, **kw):
        engine_calls["n"] += 1
        return []

    monkeypatch.setattr(tc, "transcribe_url", fake_url)

    def boom(*a, **kw):
        raise tr.PipelineCancelled()    # signal: we reached the segmented path

    monkeypatch.setattr(tr, "extract_audio", boom)
    cfg = {"providers": [{"id": "t1", "kind": "tencent", "secret_id": "sid",
                          "secret_key": "sk", "region": "r"}],
           "asr_provider": "t1", "asr_models": ["16k_en"], "asr_mode": "filetrans"}
    try:
        tr.transcribe(Path("media.mp4"), cfg, tmp_path, audio_url="")
        assert False, "expected PipelineCancelled from the segmented path"
    except tr.PipelineCancelled:
        pass
    assert engine_calls["n"] == 0               # whole-file engine untouched


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"  ok  {fn.__name__}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {fn.__name__}: {exc}")
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)


def test_segmented_tencent_walks_engines_in_order(monkeypatch, tmp_path):
    """Segmented tencent transcribe walks the selected engines in order.

    A dead engine (FailedOperation.UserHasNoAmount — 欠费/未开通) falls
    through to the next candidate and the result comes from the survivor.
    """
    import pipeline.tencent_asr as tc_mod
    from conftest import _frontend_body  # noqa: F401 — shape reference only

    calls: list[str] = []

    def fake_native(part, secret_id="", secret_key="", region="", engine=""):
        calls.append(engine)
        if engine == "16k_en":
            raise RuntimeError("FailedOperation.UserHasNoAmount")
        return [{"start": 0.0, "end": 1.0, "text": "你好", "lang": "zh", "source": "asr"}]

    monkeypatch.setattr(tc_mod, "transcribe_native", fake_native)
    monkeypatch.setattr(tr, "probe_duration", lambda p: 100.0)
    monkeypatch.setattr(tr, "extract_audio", lambda media, out: out)
    monkeypatch.setattr(tr, "detect_silences", lambda wav: [])
    monkeypatch.setattr(tr, "split_audio",
                        lambda wav, out_dir, seg, cut_points=None: ([wav], [0.0]))
    monkeypatch.setattr(tr, "_run", lambda cmd, timeout=3600: type(
        "R", (), {"returncode": 1})())      # mp3 conversion fails -> parts kept

    cfg = {"providers": [{"id": "t1", "kind": "tencent", "secret_id": "sid",
                          "secret_key": "sk", "region": "r"}],
           "asr_provider": "t1", "asr_models": ["16k_en", "16k_zh"],
           "asr_mode": "segmented", "cache_enabled": False}
    segs = tr.transcribe(tmp_path / "media.mp4", cfg, tmp_path)
    assert calls == ["16k_en", "16k_zh"]
    assert segs and segs[0]["text"] == "你好"
    assert segs[0]["start"] == 0.0        # shift_to_wall with offset 0


def test_tencent_without_mode_raises_loudly(monkeypatch, tmp_path):
    """There is no default submission path: "segmented" and "filetrans"
    differ in cost, concurrency and failure behaviour, so a missing choice
    names the setting instead of quietly picking one for the user."""
    monkeypatch.setattr(tr, "probe_duration", lambda p: 100.0)
    cfg = {"providers": [{"id": "t1", "kind": "tencent", "api_key": "",
                          "secret_id": "sid", "secret_key": "sk",
                          "app_id": "A", "region": "ap-guangzhou"}],
           "asr_provider": "t1", "asr_models": ["16k_en"]}
    try:
        tr.transcribe(tmp_path / "media.mp4", cfg, tmp_path)
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        assert "转写方式未配置" in str(exc)
