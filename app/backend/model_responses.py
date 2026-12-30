"""One local AI response policy for text and visual analysis."""
import local_ai
import context_window
import json
import threading
import urllib.request
import urllib.error

DEFAULT = 2048
MINIMUM = 64
MAXIMUM = 32768


class TruncatedResponse(ValueError):
    """A partial answer must never become an archive result or checkpoint."""


def limits(values):
    result = {}
    for kind in ("text", "vision"):
        key = kind + "_tokens"
        raw = str(values.get(key, DEFAULT)).strip()
        if not (raw.isascii() and raw.isdigit() and len(raw) <= 5
                and MINIMUM <= int(raw) <= MAXIMUM):
            raise ValueError(f"Enter a whole number from {MINIMUM} to {MAXIMUM} for the {kind} response limit.")
        result[key] = int(raw)
    if "token_mode" in values or "reasoning" in values:
        mode = values.get("token_mode", "auto")
        reasoning = values.get("reasoning", "default")
        if mode not in ("auto", "manual") or reasoning not in ("default", "off"):
            raise ValueError("Choose Automatic or Manual and a listed reasoning setting.")
        result.update(token_mode=mode, reasoning=reasoning)
    if "context_mode" in values or "context_tokens" in values:
        result.update(context_window.preferences(values))
    return result


def read_answer(result, kind, limit):
    choices = result.get("choices") if isinstance(result, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("The model returned no usable choices.")
    choice = choices[0]
    reason = choice.get("finish_reason")
    usage = result.get("usage") or {}
    used = usage.get("completion_tokens") if isinstance(usage, dict) else None
    if reason in ("length", "max_tokens", "max_output_tokens") or (
            reason is None and isinstance(used, int) and used >= limit):
        raise TruncatedResponse(
            f"Response cut off by a token limit ({kind} response limit: {limit} tokens). "
            "No partial answer was saved. Increase the response limit in Settings or shorten the input, then retry.")
    if reason not in (None, "stop"):
        raise ValueError(f"Model stopped without a complete answer ({str(reason)[:80]}).")
    message = choice.get("message")
    answer = message.get("content") if isinstance(message, dict) else None
    if not isinstance(answer, str) or not answer.strip():
        if isinstance(message, dict) and (message.get("reasoning_content") or message.get("reasoning")):
            raise ValueError("The model produced reasoning without a final answer. Try Reasoning Off on a compatible built-in model or choose a different model.")
        raise ValueError("Empty model response. Check the model and response limit in Settings.")
    return answer.strip()


class InputTooLarge(ValueError):
    """The input cannot fit with the configured response budget."""


def engine_post(path, data):
    engine = local_ai.managed_engine.engine
    req = urllib.request.Request(engine.server.base + path, data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + engine.key})
    with local_ai.open_request(req, timeout=15) as response:
        return json.load(response)


def prompt_cost(payload):
    # Tokenize only the formatted text. Image embeddings vary by projector.
    messages = []
    images = 0
    for message in payload["messages"]:
        content = message["content"]
        if isinstance(content, list):
            images += sum(part.get("type") == "image_url" for part in content)
            content = "\n".join(part.get("text", "") for part in content)
        messages.append(dict(message, content=content))
    rendered = engine_post("/apply-template", dict(messages=messages,
        chat_template_kwargs=payload.get("chat_template_kwargs", {})))["prompt"]
    tokens = engine_post("/tokenize", dict(content=rendered, parse_special=True))["tokens"]
    return len(tokens) + images * 4096


def budget(payload, kind, configured, requested):
    engine = local_ai.managed_engine.engine
    if configured.get("reasoning") == "off":
        if local_ai.active.provider != "builtin" or engine.thinking is not True:
            raise ValueError("Reasoning Off is unavailable for this model. Choose Model default in Processing defaults.")
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    if local_ai.active.provider != "builtin" or not configured.get("token_mode"):
        return requested
    size = engine.context or local_ai.managed_engine.CONTEXT
    try:
        used = prompt_cost(payload)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 413:
            raise InputTooLarge("Prompt exceeds the tokenizer request size.") from error
        raise ValueError("Cannot count prompt tokens. Reload the built-in model and retry.") from error
    except (OSError, TypeError, ValueError, KeyError) as error:
        raise ValueError("Cannot count prompt tokens. Reload the built-in model and retry.") from error
    free = size - used - 512
    if configured["token_mode"] == "manual":
        if requested > free:
            problem = ValueError if requested >= size - 512 else InputTooLarge
            raise problem(f"Manual {kind} limit {requested:,} exceeds the available budget "
                             f"({max(0, free):,} tokens). Choose Automatic or lower the limit in Processing defaults.")
        return requested
    if free < 1024:
        raise InputTooLarge("Insufficient context for this request. Shorten the input or select another model.")
    return min(MAXIMUM, free)


def complete(api, payload, kind):
    # The archive worker owns one job or one batch, including after a paused restart.
    configured = getattr(threading.current_thread(), "response_limits", {})
    limit = configured.get(kind + "_tokens", payload.get("max_tokens", DEFAULT))
    if local_ai.active.provider == "ollama" and payload["model"].lower().endswith((":cloud", "-cloud")):
        raise ValueError("Choose a local Ollama model for this archive.")
    request = urllib.request.Request(
        local_ai.completion_url(api),
        headers={"Content-Type": "application/json"})
    local_ai.authorize(request, payload.get("model"), kind)
    payload = dict(payload)
    limit = budget(payload, kind, configured, limit)
    report = getattr(threading.current_thread(), "report_budget", None)
    if report and configured.get("token_mode") and local_ai.active.provider == "builtin":
        report(kind, limit)
    request.data = json.dumps(dict(payload, max_tokens=limit)).encode()
    with local_ai.open_request(request, timeout=600) as response:
        result = json.load(response)
    return read_answer(result, kind, limit)
