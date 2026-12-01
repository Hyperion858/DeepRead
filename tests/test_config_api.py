"""`PUT /api/config` semantics: secrets, role picks, model lists.

Every case here is a bug the old handler had:

* secrets were merged with `if "*" in value or not value: keep the old one`,
  which silently dropped a real key containing `*` and made clearing a key
  impossible (you cannot point a provider at a local, auth-less Ollama);
* `*_model` was only refreshed when the list was non-empty, and the
  `if role in body` branch it replaced was never true (the body keys are
  `chat_models`, not `chat`);
* only `asr_provider` / `chat_provider` were repaired when a provider was
  deleted, `chat_provider` fell back to `incoming[-1]` (the newest provider,
  usually Tencent), and `vision_provider` was never repaired at all.

Isolation comes from `tests/conftest.py::app_api`: a real FastAPI app on a
throwaway config.json + sqlite file, so nothing under `data/` is touched.
"""
from __future__ import annotations

from conftest import DOUBAO, GROQ, OPENAI, TENCENT


def _stored(server) -> dict:
    """Config as the server sees it (secrets unmasked, unlike GET)."""
    return server.load_config()


def _seed_providers(client, *providers) -> None:
    resp = client.put("/api/config", json={"providers": list(providers)})
    assert resp.status_code == 200, resp.text


# --------------------------------------------------------------------------
# secrets
# --------------------------------------------------------------------------

def test_blank_api_key_clears_the_stored_one(app_api):
    """PUT "" must clear: pointing a provider at an auth-less server needs it."""
    client, server = app_api
    op = {**OPENAI, "api_key": "sk-real-key-1234"}
    _seed_providers(client, op)
    assert _stored(server)["providers"][0]["api_key"] == "sk-real-key-1234"

    resp = client.put("/api/config", json={"providers": [{**op, "api_key": ""}]})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["providers"][0]["api_key"] == ""


def test_masked_key_round_trip_keeps_the_real_key(app_api):
    """The masked form we hand out is not a new key."""
    client, server = app_api
    op = {**OPENAI, "api_key": "sk-real-key-1234"}
    _seed_providers(client, op)

    masked = client.get("/api/config").json()["providers"][0]["api_key"]
    assert masked != "sk-real-key-1234" and "*" in masked

    resp = client.put("/api/config", json={"providers": [{**op, "api_key": masked}]})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["providers"][0]["api_key"] == "sk-real-key-1234"


def test_real_key_containing_asterisks_is_accepted(app_api):
    """`"*" in value` sniffing threw this key away and kept the old one."""
    client, server = app_api
    _seed_providers(client, {**OPENAI, "api_key": "sk-old-key-0000"})

    weird = "sk-a*b*c-1234"
    resp = client.put("/api/config",
                      json={"providers": [{**OPENAI, "api_key": weird}]})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["providers"][0]["api_key"] == weird


def test_absent_api_key_keeps_the_stored_one(app_api):
    """A body without the field (not ""!) still means "leave it alone"."""
    client, server = app_api
    _seed_providers(client, {**OPENAI, "api_key": "sk-real-key-1234"})

    body = {k: v for k, v in OPENAI.items() if k != "api_key"}
    resp = client.put("/api/config", json={"providers": [body]})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["providers"][0]["api_key"] == "sk-real-key-1234"


def test_tencent_secrets_use_the_same_rules(app_api):
    """secret_key: masked keeps, "" clears; app_id/region keep the `or` rule."""
    client, server = app_api
    _seed_providers(client, TENCENT)
    stored = _stored(server)["providers"][0]
    assert stored["secret_key"] == "fakesecret"
    assert stored["secret_id"] == "AKIDfake"

    from server import mask_key as _mask

    masked = _mask("fakesecret")
    resp = client.put("/api/config", json={"providers": [
        {**TENCENT, "secret_key": masked, "secret_id": ""}]})
    assert resp.status_code == 200, resp.text
    stored = _stored(server)["providers"][0]
    assert stored["secret_key"] == "fakesecret"      # masked -> keep
    assert stored["secret_id"] == ""                 # "" -> clear
    assert stored["region"] == "ap-shanghai"         # untouched field survives


# --------------------------------------------------------------------------
# role providers
# --------------------------------------------------------------------------

def test_dangling_vision_provider_is_repaired_to_a_live_one(app_api):
    """vision_provider used to be the one role never repaired."""
    client, server = app_api
    _seed_providers(client, OPENAI, TENCENT)

    # dirty state written straight to disk (as an older build would have left it)
    cfg = _stored(server)
    cfg["vision_provider"] = "gone"
    server.save_config(cfg)

    resp = client.put("/api/config", json={"providers": [OPENAI]})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["vision_provider"] == "op1"


def test_remap_picks_by_kind_not_by_position(app_api):
    """Tencent (no base_url) must never be chosen for the chat role."""
    client, server = app_api
    client.put("/api/config", json={"providers": [OPENAI, TENCENT]})

    # a config where chat_provider points at a provider that is about to vanish
    client.put("/api/config", json={"providers": [OPENAI, TENCENT],
                                    "chat_provider": "op1"})
    resp = client.put("/api/config", json={"providers": [TENCENT]})
    assert resp.status_code == 200, resp.text
    cfg = _stored(server)
    assert cfg["chat_provider"] == "", (
        f"chat must not fall back to the tencent entry, got {cfg['chat_provider']!r}"
    )
    # asr may use the tencent channel, so the same PUT repairs it to tc1
    assert cfg["asr_provider"] == "tc1"


def test_groq_still_counts_as_openai_compatible(app_api):
    """Groq speaks /chat/completions; it must stay usable for chat."""
    client, server = app_api
    resp = client.put("/api/config", json={"providers": [GROQ],
                                           "chat_provider": "gq1"})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["chat_provider"] == "gq1"


def test_explicit_tencent_chat_provider_is_rejected(app_api):
    """A deliberately submitted tencent chat provider is a 400, not a save."""
    client, server = app_api
    resp = client.put("/api/config", json={
        "providers": [OPENAI, TENCENT], "chat_provider": "tc1"})
    assert resp.status_code == 400, resp.text
    assert "翻译与精讲" in resp.text
    # nothing was written
    assert _stored(server).get("chat_provider", "") != "tc1"


def test_explicit_dead_vision_provider_is_rejected(app_api):
    """Naming a provider the same PUT does not contain: make the user re-pick."""
    client, server = app_api
    _seed_providers(client, OPENAI)
    resp = client.put("/api/config", json={"providers": [OPENAI],
                                           "vision_provider": "gone"})
    assert resp.status_code == 400, resp.text
    assert "画面字幕 OCR" in resp.text


def test_stored_illegal_chat_provider_is_silently_repaired(app_api, tmp_path):
    """Dirty on-disk data (chat -> tencent) is fixed on the next save."""
    client, server = app_api
    _seed_providers(client, OPENAI, TENCENT)

    # write the bad state straight to disk, bypassing validation
    cfg = _stored(server)
    cfg["chat_provider"] = "tc1"
    server.save_config(cfg)

    resp = client.put("/api/config", json={"providers": [OPENAI, TENCENT]})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["chat_provider"] == "op1"


# --------------------------------------------------------------------------
# role model lists
# --------------------------------------------------------------------------

def test_single_model_only_call_gets_the_list(app_api):
    """`{asr_model: "x"}` alone must populate asr_models[0]."""
    client, server = app_api
    _seed_providers(client, OPENAI)

    resp = client.put("/api/config", json={"asr_model": "whisper-1"})
    assert resp.status_code == 200, resp.text
    cfg = _stored(server)
    assert cfg["asr_models"] == ["whisper-1"]
    assert cfg["asr_model"] == "whisper-1"


def test_single_model_is_prepended_to_an_existing_list(app_api):
    client, server = app_api
    _seed_providers(client, OPENAI)
    client.put("/api/config", json={"asr_models": ["b", "c"], "asr_model": "b"})

    resp = client.put("/api/config", json={"asr_model": "a"})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["asr_models"] == ["a", "b", "c"]


def test_picks_are_pruned_against_a_known_pool(app_api):
    """A known pool is authoritative: models outside it are dropped."""
    client, server = app_api
    _seed_providers(client, OPENAI)
    client.put("/api/config", json={"global_models": {"op1": ["a"]}})

    resp = client.put("/api/config", json={"asr_models": ["a", "b"],
                                           "asr_provider": "op1"})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["asr_models"] == ["a"]


def test_unknown_pool_leaves_picks_alone(app_api):
    """No pool = "never fetched", not "nothing allowed"."""
    client, server = app_api
    _seed_providers(client, OPENAI)
    client.put("/api/config", json={"global_models": {}})

    resp = client.put("/api/config", json={"asr_models": ["a", "b"],
                                           "asr_provider": "op1"})
    assert resp.status_code == 200, resp.text
    assert _stored(server)["asr_models"] == ["a", "b"]


def test_model_free_asr_save_survives_the_new_rules(app_api):
    """The transcribe page's tencent Save still writes [] / "" (regression)."""
    client, server = app_api
    _seed_providers(client, OPENAI, TENCENT)

    resp = client.put("/api/config", json={
        "providers": [OPENAI, TENCENT],
        "asr_provider": "tc1", "asr_models": [], "asr_model": "",
        "chat_provider": "op1", "vision_provider": "op1",
    })
    assert resp.status_code == 200, resp.text
    cfg = _stored(server)
    assert cfg["asr_provider"] == "tc1"
    assert cfg["asr_models"] == []
    assert cfg["asr_model"] == ""
    assert DOUBAO["kind"] == "doubao"        # imported shape stays intact


def test_caption_crop_is_not_a_setting_any_more(app_api):
    """The caption strip is auto-detected, so the old knob is gone for good.

    It used to be a hand-tuned "bottom N% of the frame" value, which clipped
    every video whose captions sat higher. A leftover value from an old
    config.json must not come back either — nothing reads it.
    """
    client, server = app_api
    assert "ocr_bottom_crop" not in server.DEFAULT_CONFIG

    resp = client.put("/api/config", json={"ocr_bottom_crop": 0.45})
    assert resp.status_code == 200, resp.text
    assert "ocr_bottom_crop" not in _stored(server)
    assert "ocr_bottom_crop" not in client.get("/api/config").json()


def test_asr_mode_is_not_a_default_any_more(app_api):
    """Segmented vs whole-URL changes cost, concurrency and failure behaviour
    for Tencent, so it must never be picked on the user's behalf.

    The old default wrote "segmented" into every save and read it back as if
    the user had chosen it — the same disease as the paid engine that got
    picked silently. Now the default is "" — unconfigured, never a mode — and
    the pipeline refuses to run until the user picks one. The key stays in
    DEFAULT_CONFIG because load_config prunes unknown keys; deleting it would
    silently drop a value the user had actually chosen.
    """
    client, server = app_api
    assert server.DEFAULT_CONFIG.get("asr_mode") == ""

    # a body that never mentions the mode must not invent one
    resp = client.put("/api/config", json={"ocr_workers": 4})
    assert resp.status_code == 200, resp.text
    assert _stored(server).get("asr_mode", "") == ""

    # absent = keep, "" = clear, explicit = store — the usual contract
    client.put("/api/config", json={"asr_mode": "filetrans"})
    assert _stored(server)["asr_mode"] == "filetrans"
    client.put("/api/config", json={"asr_mode": ""})
    assert _stored(server).get("asr_mode", "") == ""
    client.put("/api/config", json={"asr_mode": "segmented"})
    assert _stored(server)["asr_mode"] == "segmented"


def test_fetching_models_only_updates_the_catalog(app_api, monkeypatch):
    """Fetching is browsing: it must never auto-add models to the pool.

    The fetched list is persisted per provider so the dropdown survives a
    reload, and a re-fetch replaces it wholesale. global_models stays exactly
    what the user ticked.
    """
    import httpx

    client, server = app_api
    _seed_providers(client, OPENAI)
    client.put("/api/config", json={"global_models": {"op1": ["hand-picked"]}})

    payloads = [["a", "b"], ["c"]]

    class _Resp:
        status_code = 200
        text = ""

        def __init__(self, ids):
            self.ids = ids

        def json(self):
            return {"data": [{"id": i} for i in self.ids]}

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return _Resp(payloads.pop(0))

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    resp = client.get("/api/config/models?provider_id=op1")
    assert resp.status_code == 200, resp.text
    assert resp.json()["models"] == ["a", "b"]
    cfg = server.load_config()
    assert cfg["global_models"]["op1"] == ["hand-picked"]
    assert cfg["model_catalog"]["op1"] == ["a", "b"]

    # re-fetch overwrites the catalog, still leaving the pool alone
    resp = client.get("/api/config/models?provider_id=op1")
    assert resp.status_code == 200, resp.text
    cfg = server.load_config()
    assert cfg["model_catalog"]["op1"] == ["c"]
    assert cfg["global_models"]["op1"] == ["hand-picked"]


def test_persisted_catalog_models_get_capability_tags(app_api):
    """GET /api/config labels every model the UI may display.

    The model dropdown survives a reload from `model_catalog`, so those ids
    need capability tags too — not just the user's selected pool — otherwise
    the chips vanish until the provider is fetched again.
    """
    client, _ = app_api
    resp = client.put("/api/config", json={
        "model_catalog": {"op1": ["qwen-plus", "wan2.1-t2v", "FunAudioLLM/SenseVoiceSmall"]},
    })
    assert resp.status_code == 200, resp.text
    caps = client.get("/api/config").json()["model_caps"]
    assert caps["qwen-plus"]["label"] == "对话"
    assert caps["wan2.1-t2v"]["label"] == "视频生成"
    assert caps["FunAudioLLM/SenseVoiceSmall"]["label"] == "语音识别"
