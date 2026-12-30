"""Archive-specific, loopback-only OpenAI chat completions connections."""
from dataclasses import dataclass, field
import http.client
import json
import threading
from pathlib import Path
import managed_engine
import context_window
import urllib.request
from urllib.parse import urlsplit

PRESETS = {
    "builtin": ("Built-in llama.cpp", 18080),
    "lmstudio": ("LM Studio", 1234),
    "llamacpp": ("llama.cpp", 8080),
    "ollama": ("Ollama", 11434),
    "custom": ("Other OpenAI-compatible server", 8000),
}


@dataclass(frozen=True)
class Connection:
    provider: str = "lmstudio"
    port: int = 1234
    model: str = ""
    projector: str = ""
    # Role choices affect future forms, not the identity of a running engine.
    defaults: tuple[str, str] | None = field(default=None, compare=False)
    model_label: str = ""

    def __post_init__(self):
        if self.provider == "builtin":
            if self.defaults is not None and (len(self.defaults) != 2 or not all(
                    isinstance(k, str) and len(k) <= 64 for k in self.defaults)):
                raise ValueError("Invalid built-in model defaults.")
            if not isinstance(self.model, str) or not isinstance(self.projector, str) or (self.projector and not self.model):
                raise ValueError("Choose a GGUF model for the built-in engine.")
            if not self.alias.isprintable() or len(self.alias) > 200:
                raise ValueError("Choose a shorter model filename.")
        if self.provider not in PRESETS:
            raise ValueError("Choose a listed AI server.")
        if type(self.port) is not int or not 1 <= self.port <= 65535 or self.port == 8766:
            raise ValueError("Choose a port from 1 to 65535 other than the archive port 8766.")

    @property
    def configured(self):
        return bool(self.model and Path(self.model).is_file()
                    and (not self.projector or Path(self.projector).is_file()))

    @property
    def name(self):
        return PRESETS[self.provider][0]

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def api(self):
        # Keep the existing checkpoint identity for the original LM Studio default.
        if self.provider == "lmstudio" and self.port == 1234:
            return "http://localhost:1234/v1/chat/completions"
        return self.base + "/v1/chat/completions"

    @property
    def alias(self):
        return self.model_label or Path(self.model).stem

    def record(self, *, preferences=False):
        result = {"provider": self.provider, "port": self.port}
        if self.provider == "builtin":
            result["alias"] = self.alias
            if preferences:
                result.update(model=self.model, projector=self.projector)
                if self.defaults is not None:
                    result["defaults"] = list(self.defaults)
        return result


active = Connection()


def from_record(record=None):
    if record is None:
        return Connection()
    elif isinstance(record, dict) and isinstance(record.get("provider"), str):
        defaults = record.get("defaults")
        if defaults is not None and not isinstance(defaults, list):
            raise ValueError("Invalid local model preferences.")
        return Connection(record["provider"], record.get("port"), record.get("model", ""),
                          record.get("projector", ""), tuple(defaults) if defaults is not None else None)
    else:
        raise ValueError("Invalid local AI preferences.")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("The local AI server redirected the request. Check its port in Settings.")


# No proxy settings or HTTP redirects should be able to send archive data off the Mac.
open_request = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open


def completion_url(api=None):
    url = urlsplit(api or active.api)
    if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost")
            or url.username is not None or url.password is not None or not url.port
            or url.path != "/v1/chat/completions" or url.query or url.fragment):
        raise ValueError("Choose a local chat completions server in Settings.")
    return f"http://127.0.0.1:{url.port}{url.path}"


def authorize(request, model, kind):
    server = active
    if server.provider != "builtin":
        return
    routes = getattr(threading.current_thread(), "model_routes", None)
    if routes is None:
        # Direct calls outside a queued worker still resolve only inventoried GGUF files.
        from model_manager import Catalog
        routes = Catalog().routes()
    server = routes.get(model)
    if kind == "vision" and (server is None or not server.projector):
        raise ValueError("Select a matching GGUF vision projector in Settings.")
    if server is None:
        raise ValueError("Select an installed or loaded GGUF model. Refresh the processing form.")
    if request.full_url != server.api:
        raise ValueError("The requested engine changed. Review Settings.")
    options = getattr(threading.current_thread(), "response_limits", {})
    key = managed_engine.engine.start(server, open_request, window=context_window.override(options))
    request.add_unredirected_header("Authorization", "Bearer " + key)


def models():
    server = active
    native = server.provider == "lmstudio"
    path = "/api/v1/models" if native else "/v1/models"
    request = urllib.request.Request(server.base + path, headers={"Accept": "application/json"})
    if server.provider == "builtin":
        if not managed_engine.engine.running():
            raise ValueError("Start the built-in engine in Settings.")
        request.add_unredirected_header("Authorization", "Bearer " + managed_engine.engine.key)
    with open_request(request, timeout=5) as response:
        data = json.loads(response.read(2_000_001))
    items = data.get("models" if native else "data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("Unexpected model list.")
    result = []
    for item in items:
        if not isinstance(item, dict) or (native and item.get("type") != "llm"):
            continue
        key = item.get("key" if native else "id")
        if not isinstance(key, str) or not 1 <= len(key) <= 200 or not key.isprintable():
            continue
        caps = item.get("capabilities")
        vision = caps.get("vision") if isinstance(caps, dict) else None
        if server.provider == "builtin":
            result.append(dict(id=key, vision=bool(getattr(managed_engine.engine.server, "projector", "")), loaded=True))
            continue
        result.append(dict(id=key, vision=vision if isinstance(vision, bool) else None,
                           loaded=bool(item.get("loaded_instances")) if native else None))
    return result


def _probe(server, key, vision):
    content = "Reply with the single word Ready."
    if vision:
        import base64
        import io
        from PIL import Image
        sample = io.BytesIO()
        Image.new("RGB", (224, 224), "blue").save(sample, "PNG")
        url = "data:image/png;base64," + base64.b64encode(sample.getvalue()).decode("ascii")
        content = [{"type": "image_url", "image_url": {"url": url}},
                   {"type": "text", "text": "Name the color of this image in one word."}]
    payload = dict(model=server.alias, messages=[dict(role="user", content=content)],
                   max_tokens=64, temperature=0, stream=False)
    if managed_engine.engine.thinking is True:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    request = urllib.request.Request(server.api, json.dumps(payload).encode(),
                                     {"Content-Type": "application/json"})
    request.add_unredirected_header("Authorization", "Bearer " + key)
    try:
        with open_request(request, timeout=90) as response:
            result = json.loads(response.read(65536))
        choice = result["choices"][0]
        reply = choice["message"]["content"]
        if choice.get("finish_reason") not in (None, "stop"):
            raise ValueError("Incomplete response")
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError) as exc:
        raise ValueError("The model loaded but the test request failed. Retry or choose another model.") from exc
    if not isinstance(reply, str) or not reply.strip():
        raise ValueError("The model returned no text. Retry or choose another model.")
    expected = "blue" if vision else "ready"
    if reply.strip().rstrip(".!").casefold() != expected:
        raise ValueError(f"Expected {expected}. Received {reply.strip()[:120]}")
    return reply.strip()


def compatibility(server, *, window=0):
    """Exercise both inputs independently. Never read archive material."""
    if server.provider != "builtin":
        raise ValueError("Tests require the built-in engine.")
    key = managed_engine.engine.start(server, open_request, window=window)
    results = []
    for name, vision in (("Text", False), ("Vision", True)):
        if vision and not server.projector:
            continue
        try:
            reply = _probe(server, key, vision)
        except ValueError as error:
            results.append((name, False, str(error)))
        else:
            results.append((name, True, reply))
    return results


def test_builtin(server, *, window=0):
    results = compatibility(server, window=window)
    failures = [f"{name} check failed. {detail}" for name, ok, detail in results if not ok]
    if failures:
        raise ValueError(" ".join(failures))
    return " · ".join(f"{name} passed ({detail})" for name, _, detail in results)
