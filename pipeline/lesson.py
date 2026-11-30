"""Lesson generation via chat completions.

Layer 1: sentence-by-sentence translation (zh<->en, follow source language).
Layer 2: full-text + translation in -> structured lesson JSON out
         (vocabulary / grammar / hard sentences / expressions / domain /
          culture / shadowing tips). JSON validated, retried on failure.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable

import httpx

from pipeline.transcribe import PipelineCancelled, detect_lang


# ---- model failover -------------------------------------------------------

# error signatures that mean "this model is dead/over quota" -> try next model.
# 400 belongs here: a model that can't handle the input (e.g. a dedicated ASR
# model fed through chat/completions) answers 400, and failing over to the
# next candidate beats aborting the whole pipeline.
_MODEL_DEAD_MARKERS = (
    "quota", "insufficient", "exceeded", "额度", "余额", "欠费", "免费额度",
    "model_not_found", "not found", "不存在", "not available",
    "no permission", "无权限", "deprecated", "decommissioned", "下线",
    "400", "429", "403", "402", "404",
    # tencent async-task errors that mean "this engine/credential combination
    # cannot run" — walking to the next selected engine beats aborting the run
    "noamount", "failedoperation", "unsupportedoperation",
)


def _is_model_dead(err_text: str) -> bool:
    low = (err_text or "").lower()
    return any(m in low for m in _MODEL_DEAD_MARKERS)


# A reply that hits these finish reasons is incomplete.  Empty content is also
# a failure: reasoning models (e.g. hy4flash-free) can consume the whole
# completion budget on `reasoning_content` and return "" with
# finish_reason="length".  Treating that as a valid answer silently disables
# every downstream LLM step (arbitration, translation, lesson generation).
_CHAT_REJECT_FINISH = ("length", "content_filter")


def _message_text(message: dict[str, Any]) -> str:
    """Extract text from an OpenAI-compatible message content (str or parts)."""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts).strip()
    return ""


def _inspect_chat_reply(data: Any) -> tuple[str, str]:
    """Return (content, problem).  A non-empty problem means the reply must not
    be accepted.  Diagnostics include finish_reason, reasoning length and
    completion token count so the course log explains *why* a model failed."""
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        return "", "响应没有 choices"
    choice = choices[0] or {}
    message = choice.get("message") or {}
    content = _message_text(message)
    finish = str(choice.get("finish_reason") or "")
    usage = data.get("usage") or {}
    reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
    if not content:
        bits = [f"finish_reason={finish or 'unknown'}"]
        if reasoning:
            bits.append(f"reasoning={len(str(reasoning))}字符")
        if usage:
            bits.append(f"completion_tokens={usage.get('completion_tokens', '?')}")
        return "", "空内容(" + ", ".join(bits) + ")"
    if finish in _CHAT_REJECT_FINISH:
        return "", f"回复被截断(finish_reason={finish})"
    return content, ""


def _record_chat_call(cfg: dict[str, Any], model: str,
                      messages: list[dict[str, Any]], max_tokens: int) -> None:
    """One call record for the course log detail (model, prompt head, budget).
    The full prompt stays in memory, never in the log."""
    prompt_head = next(
        (str(m.get("content") or "")[:120]
         for m in messages if m.get("role") == "user"), "")
    log_list = cfg.get("_call_log")
    if isinstance(log_list, list):
        log_list.append({
            "stage": "chat", "model": model,
            "prompt_head": prompt_head, "max_tokens": max_tokens,
        })


def chat_with_failover(
    cfg: dict[str, Any],
    messages: list[dict[str, Any]],
    max_tokens: int = 8000,
    temperature: float = 0.3,
) -> tuple[str, str]:
    """Call chat completions, walking the selected models in order when one is
    dead or out of quota.

    Returns (content, model_used). Raises when every model fails.
    """
    import httpx as _httpx

    prov = _resolve_provider(cfg, "chat_provider")
    if not prov:
        raise RuntimeError("chat provider 未配置")

    models = ordered_models(cfg, "chat_model", "chat", "chat_models")

    base = prov.get("base_url", "").rstrip("/")
    key = prov.get("api_key", "")
    errors: list[str] = []
    with _httpx.Client() as client:
        for model in models:
            try:
                r = client.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                    },
                    timeout=600,
                )
                if r.status_code == 200:
                    content, problem = _inspect_chat_reply(r.json())
                    if not problem:
                        note_model_result(prov.get("id", ""), model, True)
                        _record_chat_call(cfg, model, messages, max_tokens)
                        return content, model

                    # Empty/truncated replies are usually a budget problem, not
                    # a broken model: retry once with a larger completion
                    # budget before failing over.
                    errors.append(f"chat API {model} -> {problem}")
                    retry_tokens = min(16000, max(max_tokens * 2, 8000))
                    if (problem.startswith(("空内容", "回复被截断"))
                            and retry_tokens > max_tokens):
                        try:
                            r = client.post(
                                f"{base}/chat/completions",
                                headers={"Authorization": f"Bearer {key}"},
                                json={
                                    "model": model,
                                    "messages": messages,
                                    "max_tokens": retry_tokens,
                                    "temperature": temperature,
                                },
                                timeout=600,
                            )
                            if r.status_code == 200:
                                content, problem2 = _inspect_chat_reply(r.json())
                                if not problem2:
                                    note_model_result(prov.get("id", ""), model, True)
                                    _record_chat_call(cfg, model, messages,
                                                      retry_tokens)
                                    return content, model
                                problem = f"{problem}; 重试{retry_tokens}: {problem2}"
                                errors.append(f"chat API {model} -> {problem}")
                        except Exception as exc:  # noqa: BLE001
                            problem = f"{problem}; 重试异常: {exc}"
                            errors.append(f"chat API {model} -> {problem}")
                    note_model_result(prov.get("id", ""), model, False, problem)
                    continue
                err = f"chat API {model} -> {r.status_code}: {r.text[:200]}"
                errors.append(err)
                # mark, then keep walking the selected order
                note_model_result(prov.get("id", ""), model, False, f"HTTP {r.status_code}: {r.text[:160]}")
                if not _is_model_dead(r.text):
                    # auth/network errors won't be fixed by another model; bail fast
                    if r.status_code in (401, 403) and "quota" not in r.text.lower():
                        raise RuntimeError(err)
                    if r.status_code >= 500:
                        continue  # relay hiccup — next model may work
                    continue
                # model dead -> next candidate
            except RuntimeError:
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{model}: {exc}")
                note_model_result(prov.get("id", ""), model, False, str(exc)[:160])
    raise RuntimeError("所有模型均失败: " + " | ".join(errors[-3:]))


def _resolve_provider(cfg: dict[str, Any], provider_key: str,
                      fallback_key: str = "") -> dict[str, Any]:
    """Resolve the provider for a role.

    `provider_key` wins; when it is empty/unset, `fallback_key` is consulted so
    a caller can express ocr._vision_provider's chain (dedicated -> chat ->
    providers[0]) without an `or` that silently never runs.
    """
    providers = cfg.get("providers") or []
    pid = cfg.get(provider_key) or (cfg.get(fallback_key) if fallback_key else "")
    prov = next((p for p in providers if p.get("id") == pid), None)
    if prov is None and providers:
        prov = providers[0]
    return prov or {}


# ---- model lists ----

# 单次调用最多尝试的候选模型数：防止用户在「转写设置」里选太多导致串行重试过久
_MODEL_LIMIT = {"chat": 8, "asr": 6, "vision": 6}


def ordered_models(cfg: dict[str, Any], model_key: str,
                   role: str, list_key: str = "") -> list[str]:
    """Candidates for one call: exactly the models the user selected, in their
    order. The selection is the single source of truth for failover.

    Raises when nothing is selected: the old hardcoded fallbacks
    (gpt-4o-mini / whisper-1 / qwen3.5-ocr) fired a call the user never asked
    for and buried the real problem ("no model selected") under a pile of 404s.
    """
    models: list[str] = []
    if list_key:
        for m in cfg.get(list_key) or []:
            if m and m not in models:
                models.append(m)
    primary = cfg.get(model_key)
    if primary and primary not in models:
        models.append(primary)
    if not models:
        raise RuntimeError("还没有选择模型：请先到「转写设置」页为该环节选择至少一个模型")
    return models[:_MODEL_LIMIT.get(role, 8)]


def note_model_result(provider_id: str, model: str, ok: bool, message: str = "") -> None:
    """Best-effort health mark so the settings page can flag dead models."""
    try:
        from pipeline import health
        health.note(provider_id, model, ok, message)
    except Exception:  # noqa: BLE001
        pass


def audio_transcribe_with_failover(
    cfg: dict[str, Any],
    part_path,
    prompt: str | None = None,
    response_format: str = "verbose_json",
) -> tuple[list[dict[str, Any]], str]:
    """Transcribe one audio segment, walking ASR model candidates.

    Delegates dispatch (native / chat / api) to pipeline.transcribe so the
    mode logic lives in exactly one place. A model is skipped only when the
    error looks like a dead model; anything else aborts immediately so a real
    problem is not silently masked by failover.
    """
    import httpx as _httpx

    from pipeline.transcribe import _transcribe_segment, mode_for_model

    prov = _resolve_provider(cfg, "asr_provider")
    base = prov.get("base_url", "").rstrip("/")
    key = prov.get("api_key", "")
    if not base:
        raise RuntimeError("转写 provider 未配置")

    errors: list[str] = []
    for model in ordered_models(cfg, "asr_model", "asr", "asr_models"):
        mode = mode_for_model(model, base)
        try:
            with _httpx.Client(
                timeout=_httpx.Timeout(connect=15, read=300, write=120, pool=15)
            ) as client:
                # channels return SEGMENT-RELATIVE times (offset invariant);
                # the caller shifts them onto the media clock via shift_to_wall
                segs = _transcribe_segment(client, base, key, model, part_path, None, mode)
            note_model_result(prov.get("id", ""), model, True)
            return segs, model
        except Exception as exc:  # noqa: BLE001 — record and try the next model
            msg = str(exc)
            errors.append(f"{model}: {msg}")
            note_model_result(prov.get("id", ""), model, False, msg[:120])
            if not _is_model_dead(msg):
                raise RuntimeError(errors[-1])
    raise RuntimeError("所有转写模型均失败: " + " | ".join(errors[-3:]))

def ocr_with_failover(
    cfg: dict[str, Any],
    img_path,
) -> str:
    """OCR one image, walking vision model candidates on dead-model errors."""
    import base64 as _base64
    import httpx as _httpx

    # dedicated -> chat -> providers[0]: the same chain ocr._vision_provider
    # documents. Passing fallback_key keeps that chain inside one call — an
    # `or` on the outside never fires, since _resolve_provider already returns
    # providers[0] for an unknown id.
    prov = _resolve_provider(cfg, "vision_provider", fallback_key="chat_provider")
    base = prov.get("base_url", "").rstrip("/")
    key = prov.get("api_key", "")
    if not base:
        raise RuntimeError("OCR provider 未配置")
    b64 = _base64.b64encode(img_path.read_bytes()).decode()
    errors: list[str] = []
    for model in ordered_models(cfg, "vision_model", "vision", "vision_models"):
        try:
            r = _httpx.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": [
                        {"type": "text", "text": "识别图中字幕文字。只输出字幕原文，没有字幕则输出空字符串，不要解释、不要标点修正。"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ]}],
                    "max_tokens": 200,
                    "temperature": 0,
                },
                timeout=httpx.Timeout(connect=15, read=90, write=30, pool=15),
            )
            if r.status_code == 200:
                payload = r.json()
                if not isinstance(payload, dict) or "choices" not in payload:
                    # 200 but no chat payload — surface the body, skip to next model
                    body_snip = (r.text or "")[:160]
                    errors.append(f"{model}: 响应缺少 choices: {body_snip}")
                    note_model_result(prov.get("id", ""), model, False, f"响应缺少 choices: {body_snip}")
                    continue
                note_model_result(prov.get("id", ""), model, True)
                from pipeline.ocr import clean_ocr_text
                return clean_ocr_text(payload["choices"][0]["message"]["content"].strip())
            errors.append(f"{model}: {r.status_code} {r.text[:120]}")
            note_model_result(prov.get("id", ""), model, False, f"HTTP {r.status_code}: {r.text[:120]}")
            if not _is_model_dead(r.text):
                raise RuntimeError(errors[-1])
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{model}: {exc}")
            note_model_result(prov.get("id", ""), model, False, str(exc)[:120])
    raise RuntimeError("所有 OCR 模型均失败: " + " | ".join(errors[-3:]))


def _chat(
    client: httpx.Client,
    cfg: dict[str, Any],
    messages: list[dict[str, str]],
    max_tokens: int = 8000,
    temperature: float = 0.3,
) -> str:
    """Chat call for one prompt.

    Always walks the selected model list in order, so a dead primary falls
    through to the next pick.
    """
    content, _ = chat_with_failover(
        cfg, messages, max_tokens=max_tokens, temperature=temperature,
    )
    return content


def _extract_json(text: str) -> Any:
    """Pull the outermost JSON object/array out of an LLM reply."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    # pick whichever opener appears first — that's the outermost structure
    candidates = [(text.find("{"), "{", "}"), (text.find("["), "[", "]")]
    candidates = [c for c in candidates if c[0] != -1]
    candidates.sort()
    for start, opener, closer in candidates:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:i + 1])
    raise ValueError("no balanced JSON found")


def _cjk_count(text: str) -> int:
    return sum(1 for ch in text if "一" <= ch <= "鿿")


def _lang_violation(src_text: str, out_text: str) -> str | None:
    """Return a reason string when a translation is in the wrong language.

    en -> zh: the output must be CJK-dominant (CJK chars at least a fifth of
    the latin letters). zh -> en: the output must not contain CJK at all.
    Mixed-language source sentences skip the check (both scripts are legal).
    """
    out = (out_text or "").strip()
    if not out:
        return None            # emptiness is handled separately
    src = detect_lang(src_text)
    if src == "en" and detect_lang(src_text) == detect_lang(out):
        # detect_lang(out) == "en" means the translation stayed English
        return "译文未翻译成中文"
    if src == "zh" and _cjk_count(out) > 0:
        return "译文仍包含中文"
    return None


def _translation_problem(src_text: str, out_text: str) -> str | None:
    """Reject an unusable translation before it reaches the lesson.

    Empty output and wrong-language output are failures; a caption-provided
    translation is validated with the same rule, because a bilingual subtitle
    can carry an untranslated or mis-paired line.
    """
    out = (out_text or "").strip()
    if not out:
        return "空译文"
    reason = _lang_violation(src_text, out)
    if reason:
        return reason
    if detect_lang(src_text) == "en" and len(out) > max(120, len(src_text) * 5):
        return "译文异常膨胀"
    return None


def _translation_context(segments: list[dict[str, Any]],
                         chunk: list[tuple[int, dict[str, Any]]]) -> str:
    """Two sentences on each side of a batch, for disambiguation only."""
    if not chunk:
        return ""
    first, last = chunk[0][0], chunk[-1][0]
    around = segments[max(0, first - 2):first] + segments[last + 1:last + 3]
    lines = [f"- {str(s.get('text') or '').strip()}"
             for s in around if str(s.get("text") or "").strip()]
    return "\n".join(lines)[:1200]


def _translate_batch(
    batch: list[tuple[int, dict[str, Any]]],
    cfg: dict[str, Any],
    client: httpx.Client,
    should_cancel: Callable[[], bool] | None = None,
    context: str = "",
) -> dict[int, str]:
    """Translate one batch with the sequential-array protocol (A3).

    Protocol: the input lines are numbered 1..N in playback order; the model
    must answer with EXACTLY a JSON array of N strings, item i = translation
    of line i. No ids to echo, nothing to vote on — position is the contract.

    Validation per reply:
      * unparseable / not an array / non-string items -> retry with the
        error fed back (the whole batch is invalid in those cases);
      * wrong item count            -> retry with the error fed back;
      * empty items / wrong-language items -> keep the good items, re-translate
        the bad ones in a smaller batch (recursion);
    Each batch gets at most 2 attempts; a batch that still fails is split in
    half and recursed (40 -> 20 -> 10 -> 5); at 5 items and below persistent
    failure leaves those sentences untranslated ("") — the lesson layer
    tolerates missing translations.

    Returns {global_index: translation} for the items that succeeded.
    """
    n = len(batch)
    lines = [f"{k + 1}. {s['text']}" for k, (_, s) in enumerate(batch)]
    context_block = (
        "上下文（仅供理解，不要翻译，也不要出现在输出里）：\n"
        + context.strip() + "\n\n"
    ) if context.strip() else ""
    prompt = (
        f"你是专业字幕翻译。下面是 {n} 句视频文本（已按播放顺序编号 1-{n}）。逐句翻译："
        "英文句子翻译成简体中文，中文句子翻译成英文。\n"
        "翻译要求：结合上下文，译文要通顺、自然、口语化；国家、城市、常见机构/公司/组织"
        "使用通行中文译名（如 China→中国、England→英格兰、European Chamber→欧洲商会），"
        "只有确实没有通行译名的人名、品牌、专业术语才保留原文。\n"
        f"输出严格 JSON：一个恰好 {n} 个字符串的 JSON 数组，第 i 项是第 i 句的译文。"
        "顺序必须与输入完全一致；不要输出编号、注释或任何其他内容。\n\n"
        + context_block
        + "\n".join(lines)
    )
    base_messages: list[dict[str, str]] = [{"role": "user", "content": prompt}]
    messages = base_messages

    for attempt in range(2):
        if should_cancel and should_cancel():
            raise PipelineCancelled()
        reply = _chat(client, cfg, messages, temperature=0.2)
        texts: list[str]
        try:
            parsed = _extract_json(reply)
            if not isinstance(parsed, list):
                raise ValueError("回复不是 JSON 数组")
            # protocol contract: every item must be a string. A non-string
            # item (e.g. a dict) makes the WHOLE reply invalid -> retry with
            # feedback; never coerce via str() or it would leak into output.
            if any(not isinstance(x, str) for x in parsed):
                raise ValueError("返回数组中包含非字符串项")
            texts = list(parsed)
        except ValueError as exc:
            messages = base_messages + [
                {"role": "assistant", "content": reply[:2000]},
                {"role": "user", "content": (
                    f"你的输出无法解析（{exc}）。重新回答：严格输出 {n} 个字符串的 JSON 数组，"
                    "第 i 项是第 i 句的译文，不要输出任何其他内容。"
                )},
            ]
            continue
        if len(texts) != n:
            messages = base_messages + [
                {"role": "assistant", "content": reply[:2000]},
                {"role": "user", "content": (
                    f"你的数组有 {len(texts)} 项，但输入是 {n} 句。重新回答："
                    f"严格输出 {n} 个字符串的 JSON 数组，第 i 项是第 i 句的译文。"
                )},
            ]
            continue

        # split good / bad items: empty translations and wrong-language
        # translations are re-translated in a smaller batch, good ones kept
        bad: list[tuple[int, str]] = []     # (position, reason)
        for k, ((gi, seg), txt) in enumerate(zip(batch, texts)):
            reason = _translation_problem(seg["text"], txt)
            if reason:
                bad.append((k, reason))
        if bad:
            sub = _translate_batch(
                [batch[k] for k, _ in bad], cfg, client, should_cancel,
                context=context,
            )
            result = {
                batch[k][0]: texts[k].strip()
                for k in range(n) if k not in {b[0] for b in bad}
            }
            result.update(sub)
            return result
        return {batch[k][0]: texts[k].strip() for k in range(n)}

    # both attempts failed -> halve the batch and try each half on its own
    if n <= 5:
        return {}          # terminal failure: these sentences stay untranslated
    mid = n // 2
    out: dict[int, str] = {}
    out.update(_translate_batch(batch[:mid], cfg, client, should_cancel,
                                context=context))
    out.update(_translate_batch(batch[mid:], cfg, client, should_cancel,
                                context=context))
    return out


def translate_segments(
    segments: list[dict[str, Any]],
    cfg: dict[str, Any],
    progress_cb: Callable[[float, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    workers: int = 3,
) -> list[str]:
    """Return one translation per segment. zh sentences -> en; en -> zh.

    Sentences that already carry a caption-provided translation (from a
    bilingual burned-in subtitle) skip the LLM entirely.
    Chunks of 40 run concurrently (workers) — translation batches are
    independent and the relay handles parallel requests fine. Within a chunk
    the sequential-array protocol (see ``_translate_batch``) guarantees order,
    retries with error feedback, and recursive halving on persistent failure.
    """
    translations: dict[int, str] = {}
    # Prefill with caption translations, but validate them: a bilingual
    # subtitle can be mis-paired or untranslated.  Invalid entries go to the
    # LLM like any other sentence.
    todo: list[tuple[int, dict[str, Any]]] = []
    for i, s in enumerate(segments):
        pre = (s.get("translation") or "").strip()
        if pre and _translation_problem(str(s.get("text") or ""), pre) is None:
            translations[i] = pre
        else:
            todo.append((i, s))
    chunks = [todo[i:i + 40] for i in range(0, len(todo), 40)]
    import concurrent.futures as _futures

    def _translate_chunk(ci: int) -> None:
        if should_cancel and should_cancel():
            raise PipelineCancelled()
        chunk = chunks[ci]
        context = _translation_context(segments, chunk)
        with httpx.Client() as client:
            result = _translate_batch(chunk, cfg, client, should_cancel,
                                      context=context)
        for gi, txt in result.items():
            txt = (txt or "").strip()
            if txt:
                translations[gi] = txt
        # terminal failures of the protocol leave "" — tolerated downstream
        for gi, _seg in chunk:
            translations.setdefault(gi, "")

    done = 0
    errors: list[Exception] = []
    with _futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_translate_chunk, ci): ci for ci in range(len(chunks))}
        for fut in _futures.as_completed(futures):
            ci = futures[fut]
            try:
                fut.result()
            except PipelineCancelled:
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            done += 1
            if progress_cb:
                progress_cb(done / len(chunks), f"翻译 {done}/{len(chunks)} 批…")
    # `chunks` is empty when every sentence already carried a caption
    # translation — that is a success, not "all batches failed".
    if chunks and len(errors) >= len(chunks):
        raise RuntimeError(f"翻译全部批次失败: {errors[-1]}")

    return [translations.get(i, "") for i in range(len(segments))]


LESSON_SCHEMA_HINT = """{
  "vocabulary": [{"term": "英文词或词组", "phonetic": "音标(可空)", "pos": "词性", "definition": "中文释义", "example": "例句(取自原文或自然造句)", "sentenceIds": [0]}],
  "grammar": [{"sentenceId": 0, "note": "一句话语法要点(中文)，没有特殊要点可省略该句"}],
  "hardSentences": [{"sentenceId": 0, "structure": "句子主干结构描述(中文)", "breakdown": "成分拆解，逐块说明(中文)"}],
  "expressions": [{"phrase": "口语短语/习语", "meaning": "中文含义", "usage": "使用场景说明", "sentenceIds": [0]}],
  "domain": [{"term": "行业术语(如律师/法律)", "explanation": "中文解释", "sentenceIds": [0]}],
  "culture": [{"topic": "文化背景主题", "note": "中文注释", "sentenceIds": [0]}],
  "shadowing": [{"sentenceId": 0, "tip": "跟读提示：重音、连读、语调等"}]
}"""


SHADOW_GAP_SEC = 120.0


def _shadow_candidate(seg: dict[str, Any]) -> bool:
    text = str(seg.get("text") or "").strip()
    if not text or seg.get("lang") != "en":
        return False
    words = len(re.findall(
        r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", text))
    return 5 <= words <= 30


def _shadow_tip(seg: dict[str, Any]) -> str:
    if str(seg.get("text") or "").rstrip().endswith("?"):
        return "注意疑问句的升调；先慢速跟读，再恢复原速。"
    return "先听原句，再模仿重音、停顿与连读；先慢速跟读，再恢复原速。"


def _ensure_shadowing_coverage(
    segments: list[dict[str, Any]],
    entries: list[dict[str, Any]],
    target_gap: float = SHADOW_GAP_SEC,
) -> list[dict[str, Any]]:
    """Keep every part of the video in the shadowing tab.

    The lesson model tends to pick 5-10 sentences, leaving minutes blank.
    Existing picks are kept; whenever a gap between picks (or before the
    first / after the last) exceeds ``target_gap`` a suitable English
    sentence near the middle of that gap is added with a generic tip.
    """
    if not segments:
        return []
    clean: list[dict[str, Any]] = []
    used: set[int] = set()
    for item in entries or []:
        if not isinstance(item, dict):
            continue
        try:
            sid = int(item.get("sentenceId"))
        except (TypeError, ValueError):
            continue
        if 0 <= sid < len(segments) and sid not in used:
            used.add(sid)
            clean.append({**item, "sentenceId": sid})
    total = max(float(s.get("end") or 0.0) for s in segments)
    anchors = sorted(float(segments[e["sentenceId"]].get("start") or 0.0)
                     for e in clean)
    candidates = [i for i, s in enumerate(segments) if _shadow_candidate(s)]
    if not candidates:
        return clean

    while True:
        bounds = [0.0] + anchors + [total]
        gaps = [(bounds[j + 1] - bounds[j], bounds[j], bounds[j + 1])
                for j in range(len(bounds) - 1)]
        gap, left, right = max(gaps)
        if gap <= target_gap:
            break
        mid = (left + right) / 2
        pool = [i for i in candidates
                if i not in used and left <= float(segments[i]["start"]) < right]
        if not pool:
            break
        pick = min(pool, key=lambda i: abs(float(segments[i]["start"]) - mid))
        used.add(pick)
        clean.append({"sentenceId": pick, "tip": _shadow_tip(segments[pick])})
        anchors = sorted(anchors + [float(segments[pick]["start"])])
    clean.sort(key=lambda e: float(segments[e["sentenceId"]].get("start") or 0.0))
    return clean


def generate_lesson(
    segments: list[dict[str, Any]],
    cfg: dict[str, Any],
    progress_cb: Callable[[float, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if should_cancel and should_cancel():
        raise PipelineCancelled()
    if progress_cb:
        progress_cb(0.0, "逐句翻译中…")
    translations = translate_segments(segments, cfg, progress_cb, should_cancel,
                                      workers=max(1, int(cfg.get("translate_workers") or 3)))

    # build numbered transcript with translations for the lesson layer
    lines = []
    for i, seg in enumerate(segments):
        lang = "中" if seg["lang"] == "zh" else "EN"
        tr = translations[i]
        tr_line = f"\n   译: {tr}" if tr else ""
        lines.append(f"[{i}] ({lang}) {seg['text']}{tr_line}")
    full_text = "\n".join(lines)

    prompt = (
        "你是英语精读课程的资深讲师。以下是一段视频的逐句文本（含翻译），只包含主语言（学习目标语言）句子。"
        "请为英语学习者生成精读课程内容，输出严格 JSON（不要 markdown 代码块），结构如下：\n"
        + LESSON_SCHEMA_HINT +
        "\n\n要求：\n"
        "1. vocabulary 挑 10~20 个值得学习的词汇/词组（优先英文句中的，中文句中的可挑对学英文有用的）；sentenceIds 引用出现的句子编号。\n"
        "2. grammar 只为有语法学习价值的句子给一句话注释。\n"
        "3. hardSentences 挑 3~8 个长难句/复杂句做结构拆解。\n"
        "4. expressions 挑采访中的口语表达、习语、地道用法 5~10 个。\n"
        "5. domain 挑职业/行业相关术语（本素材如涉及律师、法律、签证、职场等）。\n"
        "6. culture 挑 3~6 个文化背景点（如教育体系、执业资格、国家地区相关）。\n"
        "7. shadowing 覆盖整个视频时间线：每 1~2 分钟至少挑 1 个适合跟读模仿的句子（总共通常 8~20 个），给语音提示。\n"
        "8. 全部解释用简体中文，例子保留英文原文。\n\n"
        "逐句文本：\n" + full_text
    )

    if progress_cb:
        progress_cb(0.5, "生成精讲内容…")
    with httpx.Client() as client:
        lesson: dict[str, Any] | None = None
        for attempt in range(3):
            if should_cancel and should_cancel():
                raise PipelineCancelled()
            try:
                reply = _chat(client, cfg, [{"role": "user", "content": prompt}], max_tokens=16000, temperature=0.3)
                parsed = _extract_json(reply)
                if isinstance(parsed, dict):
                    lesson = parsed
                    break
            except (ValueError, RuntimeError, httpx.HTTPError, json.JSONDecodeError):
                time.sleep(2 * (attempt + 1))
        if lesson is None:
            lesson = {"vocabulary": [], "grammar": [], "hardSentences": [], "expressions": [],
                      "domain": [], "culture": [], "shadowing": [], "_error": "精讲生成失败，仅保留翻译"}

    lesson["shadowing"] = _ensure_shadowing_coverage(
        segments, lesson.get("shadowing") or [])

    # merge translations into segments-shaped payload for the frontend
    sent = []
    for i, seg in enumerate(segments):
        sent.append({
            "id": i,
            "start": seg["start"],
            "end": seg["end"],
            "text": seg["text"],
            "lang": seg["lang"],
            "source": seg.get("source", "asr"),
            "uncertain": bool(seg.get("uncertain")),
            "translation": translations[i],
            "grammar": next((g["note"] for g in lesson.get("grammar", []) if g.get("sentenceId") == i), ""),
        })

    if progress_cb:
        progress_cb(1.0, "精讲生成完成")
    return {
        "sentences": sent,
        "vocabulary": lesson.get("vocabulary", []),
        "hardSentences": lesson.get("hardSentences", []),
        "expressions": lesson.get("expressions", []),
        "domain": lesson.get("domain", []),
        "culture": lesson.get("culture", []),
        "shadowing": lesson.get("shadowing", []),
        "_notes": lesson.get("_error", ""),
    }
