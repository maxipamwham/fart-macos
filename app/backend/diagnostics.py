"""Build a local report from allowlisted fields only. Never export raw exception text."""
import base64
from datetime import datetime
from html import escape
import json
import platform
import plistlib

import app_paths
import context_window
import model_manager

LINK = '<p><a href="/diagnostics">Export diagnostic report</a></p>'
NA = "unavailable"
ERRORS = {
    "Too little estimated memory": "Insufficient estimated memory for minimum context",
    "Model context limit": "Model context below minimum",
    "Manual context exceeds": "Requested context exceeds available budget",
    "Response cut off": "Response token limit reached",
    "Empty model response": "Empty model response",
    "The model produced reasoning": "Reasoning without a final answer",
    "Cannot count prompt": "Tokenizer unavailable",
    "No extractable text": "No extractable PDF text",
}
OPERATIONS = {"document_interface", "pdf_interface", "pdf_reanalysis", "image_interface",
              "image_reanalysis", "custom_extraction", "video_interface", "audio_interface",
              "ocr", "ai_index", "registration"}


def number(value):
    return str(value) if type(value) is int else NA


def gib(value):
    return f"{value / context_window.GIB:.2f} GiB" if type(value) is int else NA


def config(settings, model, names):
    def mode(key, options):
        value = settings.get(key)
        return value if value in options else NA

    name = model if model in names else NA
    return (f"Model {name} | Reasoning {mode('reasoning', ('default', 'off'))} | "
            f"Context {mode('context_mode', ('auto', 'manual'))} | "
            f"Responses {mode('token_mode', ('auto', 'manual'))}"
            + (f" | Context tokens {number(settings.get('context_tokens'))}"
               if settings.get('context_mode') == 'manual' else "")
            + (f" | Text {number(settings.get('text_tokens'))} | Vision {number(settings.get('vision_tokens'))}"
               if settings.get('token_mode') == 'manual' else ""))


def report(db, defaults, active):
    info = app_paths.RESOURCES.parent / "Info.plist"
    version = "development"
    if app_paths.FROZEN:
        with info.open("rb") as stream:
            meta = plistlib.load(stream)
        version = f"{meta['CFBundleShortVersionString']} build {meta['CFBundleVersion']}"
    total, available = context_window.memory() or (None, None)
    names = {p.paths[0].stem for p in model_manager.packages().values()}
    lines = [f"F.A.R.T. {version}", f"macOS {platform.mac_ver()[0] or NA} | CPU {platform.machine()}",
             f"Installed {gib(total)} | Estimated available now {gib(available)}",
             config(defaults, active.get('alias'), names), "", "Failed and held operations (UTC)"]
    for kind, stamp, model, raw, message in db.execute("""
            SELECT job_type,finished_utc,model_id,settings_json,error_text FROM processing_runs
            WHERE status IN ('failed','held') ORDER BY id DESC"""):
        job = json.loads(raw or '{}')
        try:
            when = datetime.fromisoformat(stamp).isoformat(timespec='seconds')
        except (TypeError, ValueError):
            when = NA
        reason = next((safe for prefix, safe in ERRORS.items() if (message or '').startswith(prefix)),
                      "Other error (details withheld)")
        budget = job.get('last_budget', {})
        load = job.get('load_estimate', {})
        lines.extend(["", f"{when} | {kind if kind in OPERATIONS else 'Other operation'} | {reason}",
                      config(job.get('response_limits', {}), model or job.get('local_ai', {}).get('alias'), names),
                      f"Context tokens {number(budget.get('context'))} | Response limit {number(budget.get('limit'))}",
                      f"Load attempt {number(load.get('attempt'))} | Available {gib(load.get('available'))} | "
                      f"Model {gib(load.get('model'))} | Runtime {gib(load.get('overhead'))} | "
                      f"Cache {gib(load.get('cache'))} for {number(load.get('tokens'))} tokens | "
                      f"Model ceiling {number(load.get('ceiling'))}"])
    return "\n".join(lines)


def preview(db, defaults, active):
    content = report(db, defaults, active)
    encoded = base64.b64encode(content.encode()).decode()
    return f"""<h1>Diagnostic report</h1><p>Review before sharing. Nothing is sent automatically.
Only recognized model names are included. Older jobs may lack memory readings.</p>
<pre style="white-space:pre-wrap">{escape(content)}</pre>
<a download="FART-diagnostics.txt" href="data:text/plain;charset=utf-8;base64,{encoded}">Save TXT</a>
 · <a href="/processing">Cancel</a>"""
