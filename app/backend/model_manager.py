"""Local GGUF inventory and the two curated model manager views."""
from dataclasses import dataclass, replace
from collections import Counter
from html import escape
from pathlib import Path
import hashlib
import subprocess

import archive_settings as settings
import local_ai
import managed_engine
import hf_models
import model_download as downloads


@dataclass(frozen=True)
class Entry:
    model: Path
    projector: Path | None
    size: int
    managed: str = ""
    package: downloads.Package | None = None

    def matches(self, server):
        return bool(server and server.provider == "builtin" and server.model == str(self.model)
                    and server.projector == str(self.projector or ""))

    @property
    def file_problem(self):
        try:
            issue = managed_engine.file_issue(self.model)
            if not issue and self.projector:
                if not self.projector.is_file():
                    return "Missing projector · reconnect its drive or choose another pairing"
                issue = managed_engine.file_issue(self.projector, projector=True)
            return issue
        except OSError:
            return "Missing or unreadable GGUF · reconnect its drive or select another file"

    @property
    def unavailable(self):
        problem = self.file_problem
        if problem:
            return problem
        if self.package and not self.package.installed():
            return "Incomplete model files · check the download in Model Manager"
        return ""

    @property
    def key(self):
        return hashlib.sha256(f"{self.model}\0{self.projector or ''}".encode()).hexdigest()

    @property
    def selected(self):
        return self.matches(local_ai.active)


def packages(*, include_incomplete=False):
    return {**downloads.catalog(), **dict(hf_models.installed(include_incomplete=include_incomplete))}


def inventory():
    entries = {}
    managed = packages(include_incomplete=True)

    def add(model, projector=None, key=""):
        try:
            model = Path(model).resolve(strict=True)
            projector = Path(projector).resolve(strict=False) if projector else None
            if model.suffix.lower() != ".gguf" or not model.is_file():
                return
            size = model.stat().st_size + (projector.stat().st_size if projector and projector.is_file() else 0)
            if not key and model in entries and entries[model].projector == projector:
                return
            item = Entry(model, projector, size, key, managed.get(key))
            if model not in entries or item.selected:
                entries[model] = item
        except (OSError, RuntimeError):
            pass

    for key, package in managed.items():
        if package.paths[0].is_file():
            add(*package.paths, key=key)
    active = local_ai.active
    pair = downloads.available_pair()
    if pair:
        add(*pair)
    if active.provider == "builtin" and Path(active.model) not in entries:
        add(active.model, active.projector)
    prefs = settings.read_preferences()
    for record in prefs.get("local_ai", {}).values():
        if isinstance(record, dict) and record.get("provider") == "builtin" and record.get("model"):
            add(record["model"], record.get("projector"))
    for model, projector in prefs.get("gguf_files", {}).items():
        add(model, projector)
    # Only inspect the known two-level model layout. Never walk the home directory.
    for folder in downloads.EXISTING.parent.parent.glob("*/*"):
        if not folder.is_dir() or folder.is_symlink():
            continue
        files = sorted(folder.glob("*.gguf"))
        projectors = [p for p in files if p.name.lower().startswith("mmproj")]
        for path in files:
            if path not in projectors and "-of-" not in path.name:
                add(path, projectors[0] if len(projectors) == 1 else None)
    return sorted(entries.values(), key=lambda e: (not e.selected, e.model.name.casefold()))


ROLES = ("text", "vision")


def saved_keys(server):
    if server.defaults is not None:
        return server.defaults
    # Keep a legacy single selection usable for every role it supported.
    if server.provider != "builtin" or not server.configured:
        return ("", "")
    key = Entry(Path(server.model), Path(server.projector) if server.projector else None, 0).key
    return key, key if server.projector else ""


def select_for_archive(server):
    """A Model Manager choice changes only its role, preserving the other choice."""
    keys = list(saved_keys(local_ai.active))
    chosen = Entry(Path(server.model), Path(server.projector) if server.projector else None, 0)
    keys[1 if server.projector else 0] = chosen.key
    return replace(server, defaults=tuple(keys))


class Catalog:
    """Resolve a snapshot of local model/projector pairs to safe job identifiers."""

    def __init__(self, entries=None):
        entries = inventory() if entries is None else entries
        counts = Counter(e.model.stem for e in entries)
        self.entries = {}
        self.reasons = {}
        for e in entries:
            name = e.model.stem
            if counts[name] > 1:
                name = name[:178] + "@" + e.key[:16]
                while name in counts or name in self.entries:
                    name = "gguf-" + hashlib.sha256(name.encode()).hexdigest()
            reason = e.unavailable
            if not reason:
                try:
                    if not name.isprintable() or len(name) > 200 or name.strip() != name:
                        raise ValueError("Unsupported model name")
                    managed_engine.checked_file(str(e.model))
                    if e.projector:
                        managed_engine.checked_file(str(e.projector), projector=True)
                except (ValueError, OSError) as error:
                    reason = str(error)
            self.entries[name] = e
            self.reasons[name] = reason
        self.keys = dict(zip(ROLES, saved_keys(local_ai.active)))

    def eligible(self, role):
        return {name: e for name, e in self.entries.items()
                if not self.reasons[name] and (role == "text" or e.projector)}

    def default(self, role):
        candidates = self.eligible(role)
        key = self.keys[role]
        if key:
            match = next((name for name, e in candidates.items() if e.key == key), None)
            if match:
                return match
        return next(iter(candidates)) if len(candidates) == 1 else ""

    def routes(self):
        return {name: local_ai.Connection("builtin", local_ai.active.port, str(e.model),
                                         str(e.projector or ""), model_label=name if name != e.model.stem else "")
                for name, e in self.eligible("text").items()}

    def validate(self, values):
        keys = []
        for role in ROLES:
            key = values.get(role, "auto")
            if key == "auto":
                key = ""
            elif key not in {e.key for e in self.eligible(role).values()}:
                raise ValueError(f"Choose an available {role} model or Automatic.")
            keys.append(key)
        return tuple(keys)

    def choices(self):
        running = managed_engine.engine.running()
        defaults = {role: self.default(role) for role in ROLES}
        return [dict(id=name, key=e.key, selected=e.selected, vision=bool(e.projector),
                     loaded=running and e.matches(managed_engine.engine.server),
                     defaults=[role for role in ROLES if defaults[role] == name],
                     unavailable=self.reasons[name])
                for name, e in self.entries.items()]


def choices():
    return Catalog().choices()


def connection_for(key):
    if not managed_engine.available():
        raise ValueError("Built-in inference is unavailable on this installation.")
    entry = next((e for e in inventory() if e.key == key), None)
    if not entry:
        raise ValueError("Model or projector no longer available. Refresh Model Manager.")
    reason = entry.unavailable
    if reason:
        raise ValueError(reason)
    active = local_ai.active
    port = active.port if active.provider == "builtin" else 18080
    return local_ai.Connection("builtin", port, str(entry.model), str(entry.projector or ""))


def load_choice(key, *, window=0):
    server = connection_for(key)
    managed_engine.engine.start(server, local_ai.open_request, window=window)
    return server


def in_use(package):
    references = list(settings.read_preferences().get("local_ai", {}).values())
    references.append(local_ai.active.record(preferences=True))
    key = Entry(package.paths[0], package.paths[1] if len(package.paths) > 1 else None, 0).key
    if managed_engine.engine.running() and managed_engine.engine.server:
        references.append(managed_engine.engine.server.record(preferences=True))
    if any(key in (record.get("defaults") or []) for record in references if isinstance(record, dict)):
        return True
    return any(Path(record[field]).resolve().is_relative_to(package.root.resolve())
               for record in references if isinstance(record, dict)
               for field in ("model", "projector") if record.get(field))


def trash(key):
    package = packages().get(key)
    if not package:
        raise ValueError("Unknown model. Refresh Installed.")
    root = package.root
    if in_use(package):
        raise ValueError("Another archive may still need these files. Change its model first.")
    expected_paths = set(package.paths)
    if key.startswith("hf-"):
        expected_paths.add(root / "model.json")
    if (root.is_symlink() or root.parent.is_symlink() or not package.installed()
            or set(root.iterdir()) != expected_paths):
        raise ValueError("Model folder changed. Inspect its contents in Finder.")
    for path, (_, _, expected) in zip(package.paths, package.files):
        if path.is_symlink():
            raise ValueError("Linked files cannot be removed here.")
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                raise ValueError("Model contents changed. No files were moved.")
    subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                    'tell application "Finder" to delete (POSIX file (item 1 of argv) as alias)',
                    "-e", "end run", str(root)], check=True, capture_output=True, timeout=60)


def button(action, title, disabled=False, **fields):
    inputs = ''.join(f'<input type="hidden" name="{name}" value="{escape(str(value))}">'
                     for name, value in fields.items())
    return (f'<form method="post" action="/settings/{action}">{inputs}'
            f'<input type="hidden" name="manager" value="1">'
            f'<button{" disabled" if disabled else ""}>{title}</button></form>')


def installed_card(entry, locked, roles=()):
    active = local_ai.active
    loaded = managed_engine.engine.running() and entry.matches(managed_engine.engine.server)
    title = escape(entry.model.stem)
    label = "Selected for this archive · " + " and ".join(roles) if roles else "Available"
    if loaded:
        label = "Loaded" + (" · " + label if roles else "")
    capability = "Text and vision" if entry.projector else "Text only"
    origin = "Managed by F.A.R.T." if entry.managed else "External file · Used in place"
    if entry.managed.startswith("hf-"):
        origin += " · " + escape(entry.package.title)
    paths = escape(str(entry.model))
    if entry.projector:
        paths += "<br>" + escape(str(entry.projector))
    role = "vision" if entry.projector else "text"
    if loaded:
        action = button("ai-stop", "Unload", locked)
    elif active.provider == "builtin" and roles:
        action = button("ai-start", "Load", locked or not managed_engine.available(), key=entry.key)
    else:
        action = button("ai-select", "Use and load", locked or not managed_engine.available(), key=entry.key)
    if role not in roles or active.provider != "builtin":
        action += button("ai", f"Use for {role}", locked or not managed_engine.available(),
                        model=entry.model, projector=entry.projector or "", provider="builtin",
                        port=active.port if active.provider == "builtin" else 18080)
    reason = entry.unavailable
    if reason:
        label = "Unavailable"
        capability = reason.split(" · ")[0]
        action = (f'<p class="notice check-warning">{escape(reason)}. <a href="/models?tab=recommended">'
                  'Choose a complete model</a>.</p>')
    else:
        action += button("ai-verify", "Verify and test", locked or not managed_engine.available(), key=entry.key)
    remove = ""
    if entry.managed and entry.package.installed():
        if in_use(entry.package):
            remove = "<small>To remove this model, first switch any archives that use it.</small>"
        else:
            remove = ('<details><summary>Remove model…</summary><p>Move the verified model folder to the Trash? '
                      'Saved analyses will remain in your archive.</p>' +
                      button("ai-trash", "Move to Trash", locked, package=entry.managed) + '</details>')
    return f"""<section class="panel"><strong>{label}</strong>
<h2>{title}</h2><p>{capability} · {entry.size / 1e9:.2f} GB · {origin}</p>
<details><summary>File locations</summary><code>{paths}</code></details>
<div class="jobs-top">{action}{remove}</div></section>"""


NOTICE = """<p style="color:#b00020"><strong>About our recommendations</strong><br>
Model recommendations are based on observed performance during limited testing. We have not exhaustively evaluated these models or audited their security. You are responsible for selecting trustworthy models and protecting your system and data. Review the publisher, source and license before downloading. Successful integrity and compatibility checks do not guarantee security or accuracy.</p>"""


def recommended_card(key, item, locked, *, setup=False):
    details = ("IQ2_M · " + item.memory if key == "nemotron"
               else "Q4_K_M · " + item.memory + " estimated memory · Apache 2.0")
    size = item.total / 1e9
    available = item.installed() or (key == "vision" and downloads.available_pair())
    if available:
        action = '<a href="/models">Available in Installed →</a>'
    else:
        action = (f'<details><summary>Review download · {size:.2f} GB</summary>'
                  f'<p>Download from <a target="_blank" rel="noopener noreferrer" href="{item.repo}">'
                  f'Hugging Face</a> and verify SHA-256 before installation.</p>'
                  f'<code>{escape(str(item.root))}</code><p>{settings.free_space(item.root.parent)}</p>'
                  + button("ai-download", f"Download {size:.2f} GB", locked or not managed_engine.available(),
                           package=key, **({"setup": 1} if setup else {})) + "</details>")
    kind = "Text and vision · Includes F16 projector" if len(item.files) > 1 else "Text only"
    return f"""<section class="panel"><strong>{kind}</strong><h2>{item.title}</h2>
<p>{item.use}</p><p>{size:.2f} GB on disk · {details}</p>
<p>{item.testing}</p>{action}</section>"""


def transfer_status(*, setup=False):
    job = downloads.current
    if job.status == "idle":
        return ""
    name = escape(job.package.title)
    if setup and job.status == "complete":
        if job.package.installed():
            return f'<p class="notice" role="status">{name} verified. Choose Load and test below.</p>'
        return ""
    if job.status == "complete":
        return (f'<p class="notice" role="status">{name} downloaded. '
                '<a href="/models">Open Installed</a> and choose Use and load or Load.</p>')
    if job.status != "running":
        return f'<p class="notice" role="status">{name} download {job.status}. {escape(job.error)}</p>'
    destination = "/models?setup=1" if setup else "/models"
    cancel = button("ai-cancel", "Cancel download", transfer=job.token, **({"setup": 1} if setup else {}))
    return f"""<section class="panel"><strong>Downloading {name}</strong>
<progress id="transfer" max="100"></progress> <span id="percent" role="status"></span>
{cancel}</section>
<script>
async function updateTransfer() {{
  try {{
    const r = await fetch('/ai-progress', {{cache:'no-store'}});
    const job = await r.json();
    if (job.status !== 'running') {{ location.replace('{destination}'); return; }}
    document.getElementById('transfer').value = job.percent;
    document.getElementById('percent').textContent = job.percent + '%';
    setTimeout(updateTransfer, 1500);
  }} catch {{ document.getElementById('percent').textContent = 'Refresh to check progress.'; }}
}}
updateTransfer();
</script>"""


def page(args, locked):
    tab = args.get("tab", ["installed"])[0]
    recommended = tab == "recommended"
    browse = tab == "browse"
    entries = inventory()
    tabs = ''.join(f'<a href="{href}"' + (' aria-current="page"' if chosen else '') + f'>{label}</a>'
                   for href, label, chosen in [('/models', f'Installed ({len(entries)})', not recommended and not browse),
                                              ('/models?tab=recommended', 'Recommended', recommended),
                                              ('/models?tab=browse', 'Browse Hugging Face', browse)])
    status = transfer_status()
    if locked:
        status += '<p>Wait for active jobs, exports and downloads to finish before changing models.</p>'
    if not managed_engine.available():
        status += '<p class="notice">Downloads are disabled because this installation has no compatible built-in engine. Check Settings → Local AI for external providers.</p>'
    elif managed_engine.intel_trial():
        status += ('<p class="notice"><strong>Intel CPU trial</strong> · Start with Qwen 2.5 1.5B Instruct for text. '
                   'After downloading, open Installed to load a model. '
                   'Large vision models can exceed available memory. OCR and speech transcription are unavailable.</p>')
    if browse:
        intro = "Select a file to review its memory estimate and download."
        cards = hf_models.render(args, locked or not managed_engine.available())
    elif recommended:
        intro = "Memory estimates vary with context length and other running applications. Downloads are shared across archives."
        cards = NOTICE + ''.join(recommended_card(k, p, locked) for k, p in downloads.catalog().items()
                        if not managed_engine.intel_trial() or k == "text")
    else:
        intro = ('Verify and test checks available checksums and loads the model in place of the current one. '
                 'It uses local samples and leaves archive defaults unchanged. Checks may take a few minutes. '
                 'Use and load sets the text default for a text-only model or the vision default for a paired model. '
                 'Choose either role independently in <a href="/settings#defaults">Processing defaults</a>. '
                 '<a href="/settings?choose=gguf#local-ai">Choose other GGUF files</a>.')
        catalog = Catalog(entries)
        defaults = {role: catalog.default(role) for role in ROLES} if local_ai.active.provider == "builtin" else {}
        cards = ''.join(installed_card(e, locked, [r for r in defaults if defaults[r] == name])
                        for name, e in catalog.entries.items())
        if not cards:
            cards = '<p>No models found. <a href="/models?tab=recommended">See recommendations</a>.</p>'
        if local_ai.active.provider == "builtin" and local_ai.active.model and not any(e.selected for e in entries):
            status += '<p>The saved model or projector is unavailable. Reconnect its drive or choose a model below.</p>'
    return f"""<div class="jobs models"><div class="jobs-top"><h1>Model Manager</h1>
<a href="/settings#local-ai">Back to Settings</a></div>
<p>Current provider · <strong>{escape(local_ai.active.name)}</strong></p>
<div class="job-tabs">{tabs}</div>{status}<p>{intro}</p>{cards}</div>"""


def setup_page(locked, error=""):
    """A local-only first visit. Nothing is fetched until the user asks."""
    ready = managed_engine.available()
    parts = ['<div class="jobs models"><h1>Set up local AI</h1>',
             '<p>Your archive is open. You can choose separate text and vision models. '
             'You can register files, search and organize workspaces without AI.</p>',
             '<p><a class="primary" href="/inbox">Skip for now and open Inbox</a> · '
             '<a href="/settings#local-ai">Local AI settings</a></p>']
    if error:
        parts.append(f'<p class="notice" role="alert">{escape(error)}</p>')
    if not ready:
        return "".join(parts) + ('<p class="notice">The built-in engine is unavailable on this Mac. '
                                 'Use Local AI settings to configure an external provider.</p></div>')
    parts.append(NOTICE)
    parts.append(transfer_status(setup=True))
    if locked:
        parts.append('<p>Model changes are available once processing, downloads and exports finish.</p>')
    entries = list(Catalog().eligible('text').values())
    if entries:
        parts.append('<h2>Use an installed model</h2><p>Load and test checks a short local prompt and, for vision models, '
                     'a sample image. It uses no archive files. A successful test sets the text-only or vision default '
                     'for this archive.</p>')
        for entry in entries:
            kind = "Text and vision" if entry.projector else "Text only"
            action = button("ai-select", "Load and test", locked, key=entry.key, setup=1)
            parts.append(f'<section class="panel"><strong>{kind}</strong><h2>{escape(entry.model.stem)}</h2>'
                         f'<code>{escape(str(entry.model))}</code>{action}</section>')
    catalog = downloads.catalog()
    keys = ("text",) if managed_engine.intel_trial() else tuple(catalog)
    options = [k for k in keys if not catalog[k].installed() and
               not (k == "vision" and downloads.available_pair())]
    if options:
        parts.append('<h2>Download a model</h2><p>Start with text for documents. Choose text and vision '
                     'for photos, scanned pages and video frames. You only need one to get started. '
                     'Downloads are shared across archives in this Mac account.</p>')
        if managed_engine.intel_trial():
            parts.append('<p class="notice">Intel CPU trial · Only the smaller text model is recommended.</p>')
        parts.extend(recommended_card(k, catalog[k], locked, setup=True) for k in options)
    parts.append("""<p><a href="/models">Open full Model Manager</a></p></div>
<script>
document.querySelectorAll('.models form[action="/settings/ai-select"]').forEach(form => {
  form.addEventListener('submit', () => {
    const button = form.querySelector('button');
    button.disabled = true;
    button.textContent = 'Loading and testing…';
  });
});
</script>""")
    return "".join(parts)


def setup_success(server, reply, checks):
    return f"""<div class="jobs models"><h1>Ready to research</h1>
<section class="panel"><strong>Model loaded and tested</strong><h2>{escape(server.alias)}</h2>
{integrity_result(checks)}<p>Sample checks only. Verify facts against the original.</p><blockquote>{escape(reply)}</blockquote>
<p>Saved for this archive. <a href="/settings#defaults">Choose separate text and vision defaults</a>.</p>
<a class="primary" href="/inbox">Open Inbox</a> · <a href="/models">Model Manager</a></section></div>"""


def integrity_result(checks):
    return "".join(f'<p>{role} · ' + (
        'Size and SHA-256 match the download record.' if matched else
        '<strong class="check-warning">Integrity unverified · no reference checksum available.</strong>'
    ) + '</p>' for role, matched in checks)


def verification_page(key, *, window=0):
    """Check the requested files and test the engine without selecting an archive default."""
    body = '<section class="panel"><h1>Model verification</h1>'
    try:
        server = connection_for(key)
        body += f'<h2>{escape(server.alias)}</h2><h3>File integrity</h3>'
        checks = downloads.verify_files(server, fresh=True)
        body += integrity_result(checks) + '<h3>Live checks on this Mac</h3>'
        results = local_ai.compatibility(server, window=window)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        body += f'<p class="check-warning" role="alert">Verification stopped. {escape(str(error))}</p>'
    else:
        context = managed_engine.engine.context
        if context:
            body += f'<p>Loaded with a {context:,}-token context window.</p>'
        if managed_engine.engine.thinking is True:
            body += '<p>Reasoning was switched off for these checks only.</p>'
        for name, passed, detail in results:
            task = "Text · reply with Ready" if name == "Text" else "Vision · identify a blue square’s color"
            label = 'Passed' if passed else '<strong class="check-warning">Failed</strong>'
            body += f'<p>{task} · {label} · {escape(detail)}</p>'
        if not server.projector:
            body += '<p>Vision skipped · no projector paired.</p>'
        body += '<p>These checks cover only the sample requests. They do not establish factual accuracy.</p>'
    return body + '<p>Archive defaults unchanged.</p><a href="/models">Back to Model Manager</a></section>'
