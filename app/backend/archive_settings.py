"""Local archive selection, validation and SQLite snapshots."""
from contextlib import closing
from datetime import datetime, timezone
import importlib.util
import shutil
import json
import os
import math
import app_paths
import media_support
import frame_gallery
import document_analysis
from pathlib import Path
import secrets
import sqlite3
import tempfile

from archive_items import PENDING_OCR
import model_responses
import context_window
import local_ai
import managed_engine
import model_download

SCHEMA = app_paths.SCHEMA
PREFERENCES = app_paths.PREFERENCES
DEFAULT_FOLDER = app_paths.DATABASES
DEFAULT_INBOX = app_paths.RESEARCH / "Inbox"


def read_preferences():
    if not PREFERENCES.exists():
        return {"recent": [], "inboxes": {}}
    data = json.loads(PREFERENCES.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or not isinstance(data.get("recent"), list)
            or not isinstance(data.get("inboxes"), dict)
            or not all(isinstance(p, str) and Path(p).is_absolute()
                       for p in [*data["recent"], *data["inboxes"].values()])):
        raise ValueError("Invalid archive preferences.")
    return data


def remember(path, inbox=None):
    data = read_preferences()
    key = str(path)
    data["recent"] = [key] + [p for p in data["recent"] if p != key][:9]
    if inbox:
        data["inboxes"][key] = str(inbox)
    write_preferences(data)
    return Path(data["inboxes"].get(key, DEFAULT_INBOX))


def write_preferences(data):
    PREFERENCES.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=PREFERENCES.parent, delete=False, mode="w", encoding="utf-8") as tmp:
        try:
            json.dump(data, tmp, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, PREFERENCES)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def validate_defaults(values):
    result = {}
    for key in ("text", "vision", "whisper"):
        value = values.get(key)
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 200 or not value.isprintable():
            raise ValueError(f"Enter a {key} model name of 1 to 200 printable characters.")
        result[key] = value.strip()
    try:
        interval = float(values.get("interval"))
        if not math.isfinite(interval) or interval < 0.1:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Choose a frame interval of at least 0.1 seconds.") from None
    result["interval"] = interval
    if "document_mode" in values:
        result["document_mode"] = document_analysis.mode(values["document_mode"])
    if any(k in values for k in ("text_tokens", "vision_tokens", "token_mode", "reasoning", "context_tokens", "context_mode")):
        result.update(model_responses.limits(values))
    return result


def connection(path):
    records = read_preferences().get("local_ai", {})
    if not isinstance(records, dict):
        raise ValueError("Invalid local AI preferences.")
    return local_ai.from_record(records.get(str(path)))


def save_connection(path, server):
    data = read_preferences()
    if server.provider == "builtin" and server.model and not Path(server.model).is_relative_to(model_download.ROOT.parent):
        data.setdefault("gguf_files", {})[server.model] = server.projector
    data.setdefault("local_ai", {})[str(path)] = server.record(preferences=True)
    write_preferences(data)


def defaults_key(path):
    server = local_ai.active
    return str(path) if server.provider == "lmstudio" else f"{path}::{server.provider}:{server.port}"


def save_defaults(path, values, *, selection=None):
    data = read_preferences()
    archives = data.setdefault("processing_defaults", {})
    if not isinstance(archives, dict):
        raise ValueError("Invalid processing preferences.")
    if values is None:
        archives.pop(defaults_key(path), None)
    else:
        archives[defaults_key(path)] = validate_defaults(values)
    if selection is not None:
        data.setdefault("local_ai", {})[str(path)] = selection.record(preferences=True)
    write_preferences(data)


def location(value):
    path = Path(value.strip()).expanduser()
    if not path.is_absolute():
        raise ValueError("Enter a full path or choose a location.")
    return path.resolve()


def new_inbox(value):
    folder = location(value)
    if not folder.is_dir() and (folder != DEFAULT_INBOX.resolve() or folder.exists()):
        raise ValueError("Choose an existing Inbox folder or use the suggested default.")
    return folder


def destination(folder, name):
    if not str(folder).strip():
        raise ValueError("Choose a database folder.")
    folder = location(folder)
    if folder != DEFAULT_FOLDER.resolve() and not folder.is_dir():
        raise ValueError("Choose an existing folder on a connected drive.")
    name = name.strip()
    if name.lower().endswith(".db"):
        name = name[:-3].strip()
    if not name or name.startswith(".") or any(c in name for c in "/\\:\x00\r\n"):
        raise ValueError("Use a simple archive name without a path or leading dot.")
    target = folder / (name + ".db")
    if os.path.lexists(target):
        raise ValueError(f"Already exists: {target}. Choose another name or open the existing archive.")
    return target


def busy(db):
    for table in ("processing_runs", "interface_batches"):
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            if db.execute(f"SELECT 1 FROM {table} WHERE status IN ('queued','running') LIMIT 1").fetchone():
                return True
    return False


def readonly(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def validate(path, *, check_jobs=True):
    if not path.is_file():
        raise ValueError(f"Archive unavailable: {path}. Reconnect the drive or locate the database.")
    if not os.access(path, os.W_OK) or not os.access(path.parent, os.W_OK):
        raise ValueError("The archive and its folder must be writable. Open a working copy.")
    with closing(readonly(path)) as db, closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(SCHEMA.read_text(encoding="utf-8"))
        for (table,) in reference.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'card_search_%'"):
            query = f'PRAGMA table_info("{table}")'
            required = {row[1] for row in reference.execute(query)}
            if not required.issubset({row[1] for row in db.execute(query)}):
                raise ValueError(f"Incompatible archive. Missing or incomplete table: {table}.")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Archive integrity check failed. Open a known good backup.")
        if check_jobs and busy(db):
            raise ValueError("That archive has unfinished processing jobs. Finish them in the original session first.")


def write_archive(target, source=None):
    """Reserve the final filename exclusively. Remove only our own failed output."""
    if target.parent == DEFAULT_FOLDER.resolve():
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("SQLite recovery files exist at that location. Choose a different name.")
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    identity = os.fstat(fd)
    os.close(fd)
    try:
        with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as db:
            if source:
                with closing(readonly(source)) as original:
                    original.backup(db)
            else:
                db.executescript(SCHEMA.read_text(encoding="utf-8").replace(OLD_TYPES, DOCUMENT_TYPES))
                db.execute("INSERT INTO schema_migrations VALUES(2,?,?)",
                           ("documents", datetime.now(timezone.utc).isoformat()))
                db.commit()
        validate(target)
    except Exception:
        if target.exists() and os.path.samestat(target.stat(), identity):
            target.unlink()
        raise


class Session:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.identity = None
        self.error = ""

    def activate(self, path):
        self.identity = path.stat()
        self.error = ""
        self.token = secrets.token_urlsafe(32)

    def available(self, path):
        try:
            return self.identity is not None and os.path.samestat(path.stat(), self.identity)
        except OSError:
            return False


def free_space(folder):
    # Output folders are created only when processing starts.
    for candidate in (folder, *folder.parents):
        try:
            return f"{shutil.disk_usage(candidate).free / 2**30:,.1f} GiB free"
        except FileNotFoundError:
            continue
        except OSError:
            break
    return "Free space unavailable"


def connection_form(locked, catalog=None):
    from html import escape
    server = local_ai.active
    builtin = server.provider == "builtin"
    disabled = " disabled" if locked else ""
    ready = managed_engine.available()
    pair = model_download.available_pair()
    model, projector = pair or ("", "")
    if builtin and server.configured:
        model, projector = server.model, server.projector
    options = "".join(f'<option value="{key}" data-port="{port}"'
                      f'{" selected" if key == server.provider else ""}>{name}</option>'
                      for key, (name, port) in local_ai.PRESETS.items() if key != "builtin" or ready or builtin)
    download = ('<p>Qwen 2.5 VL 7B files found. Use them in place without copying or running another app.</p>'
                if pair else '<p><a href="/models?tab=recommended">Choose a recommended model</a></p>')
    control = ""
    if builtin:
        loaded = managed_engine.engine.server if managed_engine.engine.running() else None
        if loaded:
            control = f"""<form method="post" action="/settings/ai-stop">
<button{disabled}>Unload model</button> <span>Loaded · {escape(loaded.alias)}</span></form>"""
        if catalog:
            roles = {}
            for role in ("text", "vision"):
                name = catalog.default(role)
                if name:
                    roles.setdefault(name, []).append(role)
            for name, tasks in roles.items():
                entry = catalog.entries[name]
                if not entry.matches(loaded):
                    control += f"""<form method="post" action="/settings/ai-start">
<input type="hidden" name="key" value="{entry.key}">
<button{disabled}>Load {" and ".join(tasks)} model</button> <span>{escape(name)}</span></form>"""
            if roles:
                control += '<p>The engine switches models automatically when a job needs another one.</p>'
    return f"""<section class="panel" id="local-ai"><div class="jobs-top"><h2>Local AI server</h2>
<a href="/models"><strong>Open Model Manager</strong></a></div>
<p>Active for this archive · <strong>{server.name}</strong> · <code>{server.base}/v1</code></p>
{control}
<form method="post" action="/settings/ai">
<div class="toolbar">
<label>Provider <select name="provider" id="ai-provider">{options}</select></label>
<label>Port <input type="number" name="port" id="ai-port" value="{server.port}" min="1" max="65535" required></label></div>
<div id="gguf-fields"{"" if builtin else " hidden"}>
<p>Add a local GGUF file here or use Model Manager. Pair a vision model with its matching projector.
Choose separate text and vision defaults under <a href="#defaults">Processing defaults</a>.
Only open models from a trusted source. Loading a large model uses substantial memory.</p>
<label for="gguf-model">GGUF model</label><div class="toolbar">
<input id="gguf-model" name="model" value="{escape(str(model))}">
<button type="button" data-pick="gguf-model">Choose model…</button></div>
<label for="gguf-projector">Vision projector (optional for text only)</label><div class="toolbar">
<input id="gguf-projector" name="projector" value="{escape(str(projector))}">
<button type="button" data-pick="gguf-projector">Choose projector…</button></div></div>
<button type="submit"{disabled}>Save connection</button></form>
<div id="gguf-download"{"" if builtin else " hidden"}>{download}</div>
<p id="external-help"{ " hidden" if builtin else ""}>Start the external server on this Mac, save its connection,
then check it and choose models in Processing defaults. Only use trusted local models. External servers can forward
data to the cloud. Disable cloud features in Ollama before processing private files.</p>
<p>Transcription uses MLX Whisper separately.</p>
<p><button type="button" id="check-studio">Check saved connection</button>
<span role="status" id="studio-status">Not checked</span></p></section>"""


def defaults_form(values, catalog=None):
    from html import escape
    limits = model_responses.limits(values)
    controls = ""
    if catalog is not None:
        engine = managed_engine.engine
        mode = limits.get("token_mode", "auto")
        off = limits.get("reasoning") == "off"
        prefs = context_window.preferences(values)
        manual = prefs["context_mode"] == "manual"
        status = "The window is sized when the next model loads."
        if engine.running() and engine.context:
            maximum = f"{engine.model_max:,}" if engine.model_max else "unknown"
            status = (f"Active context · {engine.context:,} tokens · Model maximum · {maximum}"
                      f" · {escape(engine.context_reason or '')}")
            if engine.override != context_window.override(prefs):
                status += ". Your new setting applies on the next load or job."
        support = {True: "The loaded template supports Off.", False: "The loaded template does not support Off.",
                   None: "Support is checked when the model loads."}[engine.thinking]
        controls = f"""
<p><label>Context window <select name="context_mode" id="context-mode">
<option value="auto"{" selected" if not manual else ""}>Automatic (recommended)</option>
<option value="manual"{" selected" if manual else ""}>Manual (advanced)</option></select></label></p>
<p>{status}</p>
<p>Automatic estimates space for the model, vision projector and other apps. The window includes the prompt and the response. Changing it reloads the engine on the next job.</p>
<details id="manual-context"{" open" if manual else ""}><summary>Advanced · Manual context window</summary>
<label>Window size <input type="number" name="context_tokens" min="{context_window.MINIMUM}" max="{context_window.MAXIMUM}" step="{context_window.STEP}" value="{prefs['context_tokens']}" required> tokens</label>
<p>Use multiples of 256 from 4,096 to 262,144. The model and memory limits are checked at load time. Larger windows use more memory.</p></details>
<p><label>Token management <select name="token_mode" id="token-mode">
<option value="auto"{" selected" if mode=="auto" else ""}>Automatic (recommended)</option>
<option value="manual"{" selected" if mode=="manual" else ""}>Manual (advanced)</option></select></label></p>
<p>Automatic counts each prompt, estimates image space and reserves 512 tokens for overhead. Manual limits are saved below. Requests that exceed the budget stop before generation.</p>
<p><label>Reasoning <select name="reasoning"><option value="default">Model default</option>
<option value="off"{" selected" if off else ""}>Off</option></select></label></p>
<p>Off requires a compatible built-in model for each step. {support} Choose Model default for mixed jobs if unsure.</p>"""
    else:
        controls = "<p>External servers use manual limits and their own reasoning settings.</p>"
    labels = {"text": "Text and summaries", "vision": "Images, scanned pages and video frames"}
    fields = []
    if catalog is not None:
        for role, title in labels.items():
            key = catalog.keys[role]
            eligible = catalog.eligible(role)
            status = (next(iter(eligible)) if len(eligible) == 1 else
                      "choose per job" if eligible else "no compatible model")
            options = [f'<option value="auto">Automatic · {escape(status)}</option>']
            if key and key not in {e.key for e in eligible.values()}:
                fields.append(f'<p class="notice">Saved {role} model unavailable. Automatic selection applies until it returns.</p>')
            for name, entry in eligible.items():
                selected = " selected" if key == entry.key else ""
                options.append(f'<option value="{entry.key}"{selected}>{escape(name)}</option>')
            fields.append(f'<p><label>{title} <select name="{role}" required>{"".join(options)}</select></label></p>')
        note = ('Automatic uses the only compatible installed model for each task. With several choices, '
                'pick a default here or select a model on the job form. A vision model can also handle text. '
                'The engine loads one model at a time. <a href="/models">Manage models</a>.')
    else:
        note = "Choose models supplied by this archive’s local server."
        for role, title in labels.items():
            fields.append(f'<p><label>{title} <input class="lm-model-input" data-purpose="{role}" '
                          f'name="{role}" value="{escape(values[role])}" maxlength="200" required></label></p>')
    return f"""<section class="panel"><h2>Processing defaults</h2>
<p>{note}</p><p>Reopen processing forms to see changes. Queued and running jobs keep their settings.</p>
<form method="post" action="/settings/defaults">
{"".join(fields)}
{document_analysis.controls(values)}
<p><label>Transcription (MLX Whisper) <input name="whisper" value="{escape(values['whisper'])}" maxlength="200" required></label></p>
<p><label>Sample one video frame every <input type="number" name="interval" min="0.1" step="any" required value="{values['interval']}"> seconds</label></p>
<p><strong>Shorter intervals increase processing time and storage use.</strong> At 10 seconds, an hour of video yields about 360 frames.</p>
<fieldset id="response-limits"><legend>Model response limits</legend>
{controls}
<details id="manual-tokens"{" open" if catalog is None or mode=="manual" else ""}><summary>Advanced · Manual limits</summary>
<p>Maximum tokens per request, including any reasoning the model uses. A higher limit allows longer answers and can increase processing time. It does not change the context window.</p>
<p><label>Text and summaries <input type="number" name="text_tokens" min="{model_responses.MINIMUM}" max="{model_responses.MAXIMUM}" step="1" value="{limits['text_tokens']}" required> tokens</label></p>
<p><label>Images, PDF pages and video frames <input type="number" name="vision_tokens" min="{model_responses.MINIMUM}" max="{model_responses.MAXIMUM}" step="1" value="{limits['vision_tokens']}" required> tokens</label></p>
<p>Choose {model_responses.MINIMUM:,}–{model_responses.MAXIMUM:,} tokens. Both default to {model_responses.DEFAULT:,}. A cut-off answer stops the job under <strong>Processing → Needs attention</strong>. Saved work is preserved.</p>
</details>
<script>
document.getElementById('context-mode')?.addEventListener('change', function() {{
  document.getElementById('manual-context').open = this.value === 'manual';
}});
document.getElementById('token-mode')?.addEventListener('change', function() {{
  document.getElementById('manual-tokens').open = this.value === 'manual';
}});
</script>
</fieldset>
<button type="submit">Save defaults</button>
<button type="submit" name="reset_defaults" value="1" formnovalidate>Restore built-in defaults</button>
</form></section>"""


def processing_setup(database, output):
    from html import escape
    selected = media_support.selection()
    fallback = escape(selected["path"]) if selected else "None selected"
    if selected and not selected.get("probe_sha256"):
        fallback += " · Choose again to authorize FFprobe for metadata."
    clear = '<button name="media" value="clear">Remove selection</button>' if selected else ""
    tools = {"ocrmypdf": "scanned PDFs", "tesseract": "text recognition",
             "/usr/bin/textutil": "legacy Word files"}
    packages = {"PIL": "images", "pymupdf": "PDFs", "striprtf": "RTF",
                "mlx_whisper": "transcription"}
    missing = [f"{Path(name).name} ({use})" for name, use in tools.items() if not shutil.which(name)]
    missing.extend(f"{name} ({use})" for name, use in packages.items()
                   if importlib.util.find_spec(name) is None)
    result = ("Not found: " + ", ".join(missing)) if missing else "All listed components found."
    ai_note = ("This Intel trial supports local text analysis with llama.cpp. OCR and speech transcription are unavailable."
               if managed_engine.intel_trial() else "Local AI targets Apple silicon with macOS 14 or later.")
    return f"""<section class="panel"><h2>Processing setup</h2>
<p><a href="/storage">View storage report</a> · Review processing files, backups and workspace history.</p>
<p><strong>Database drive</strong> · {free_space(database.parent)}</p>
<p><strong>Processing output</strong> · {free_space(output)}<br>
<code style="overflow-wrap:anywhere">{escape(str(output))}</code></p>
<p>Folders on the same drive share free space. Video processing can use substantial space.</p>
<p><strong>{result}</strong></p>
<p>{ai_note} You can browse, search, organize
and export an archive without an AI server or MLX Whisper.</p>
<details><summary>What was checked?</summary>
<p>OCRmyPDF, Tesseract, textutil, Pillow, PyMuPDF, striprtf and MLX Whisper.
This checks availability only. It does not run the tools or load models.</p></details>
</section>
<section class="panel"><h2>Audio, video and HEIC photos</h2>
<p>F.A.R.T. uses macOS first for media details, frame extraction, photos and speech audio.
For unsupported files, you can select your own FFmpeg installation. No codecs are downloaded.</p>
<p>Optional FFmpeg · <code style="overflow-wrap:anywhere">{fallback}</code></p>
<p>Choose a trusted <code>ffmpeg</code> with <code>ffprobe</code> in the same folder. Both run immediately to check their versions.
Press ⇧⌘G in the picker to enter a path such as <code>/opt/homebrew/bin/ffmpeg</code>.
This setting applies to all archives on this Mac. Choose again after updating FFmpeg.</p>
<form method="post" action="/settings/media"><button name="media" value="choose">Choose FFmpeg…</button> {clear}</form>
</section>"""


def settings_page(path, inbox, error="", message="", locked=False, draft=None, *, output=None, defaults=None, network_panel=""):
    from html import escape
    def esc(value):
        return escape(str(value))

    disabled = " disabled" if locked else ""
    try:
        recent = read_preferences()["recent"]
    except (OSError, ValueError) as exc:
        recent = []
        error = f"Cannot read {PREFERENCES}. {exc}"
    heading = "Settings" if path else "Welcome to F.A.R.T."
    intro = (f"Settings for <strong>{esc(path.name)}</strong>. Switching archives changes the database for every open tab."
             if path else "Create an archive or open an existing one. Your database holds cards, analyses, transcripts, workspaces and notes. Original documents and media stay in place.")
    body = f'<div class="settings"><h1>{heading}</h1><p>{intro}</p>'
    body += ('<p>Free software · <a href="/license" target="_blank" rel="noopener">'
             'GNU AGPL version 3 only</a> · Provided without warranty.</p>')
    if (app_paths.RESOURCES / "docs" / "Third-party-notices.html").is_file():
        body += '<p><a href="/notices" target="_blank" rel="noopener">Third-party notices</a> · Available offline</p>'
    if not path and managed_engine.available():
        body += ('<p class="notice"><strong>AI models are downloaded separately.</strong> '
                 'After opening your first archive, choose a model or skip to the Inbox. '
                 'You can register and organize files without a model.</p>')
    elif (path and local_ai.active.provider == "builtin" and not local_ai.active.configured
          and not (defaults and (defaults.get("text") or defaults.get("vision")))):
        body += ('<p class="notice"><strong>Choose a model before AI analysis.</strong> '
                 'The installer includes the engine. Models download separately for each Mac user. '
                 '<a href="/models?setup=1">Set up local AI</a> to download or test an installed model. '
                 'Registration works without a model.</p>')
    if error:
        body += f'<p class="notice" role="alert">{esc(error)}</p>'
    if message:
        body += f'<p class="inbox-database" role="status">{esc(message)}</p>'
    if locked:
        body += '<p class="notice">Wait for all queued and running jobs to finish before changing archives or making a backup. <a href="/processing">View processing</a></p>'
    if path:
        tabs = [("database", "Database & backup"), ("archives", "Create or open"), ("inbox", "Inbox")]
        if defaults is not None:
            tabs.extend([("ai", "Local AI"), ("defaults", "Processing defaults")])
        if output is not None:
            tabs.append(("storage", "Storage & tools"))
        if network_panel:
            tabs.append(("network", "Local network"))
        links = "".join(f'<a href="#{key}">{esc(title)}</a>' for key, title in tabs)
        body += f'<nav class="settings-tabs" aria-label="Settings sections" hidden>{links}</nav>'
        body += '<div data-settings="database">'
        with closing(readonly(path)) as db:
            items = db.execute(f"""SELECT count(*) FROM files
                                  WHERE id NOT IN (SELECT derivative_file_id FROM derivatives)
                                    AND id NOT IN (SELECT copy_id FROM ({PENDING_OCR}))""").fetchone()[0]
            workspaces = db.execute("SELECT count(*) FROM investigation_workspaces").fetchone()[0]
            analyses = db.execute("SELECT count(*) FROM analysis_outputs").fetchone()[0]
            documents = documents_enabled(db)
            version = db.execute("SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1").fetchone()
        stat = path.stat()
        created = getattr(stat, "st_birthtime", None)
        date = datetime.fromtimestamp(created).strftime("%b %d, %Y") if created else "Unavailable"
        body += f"""<section class="inbox-database">
<h2><span>Active database</span>{esc(path.name)}</h2><code>{esc(path)}</code>
<p>{items:,} items · {workspaces:,} workspaces · {analyses:,} analysis outputs</p>
<p>{stat.st_size / 1048576:,.2f} MB · File created {date} · Schema {version[0] if version else "v1 compatible (version unrecorded)"}</p></section>
<section class="panel"><h2>Database backup</h2>
<p>Save a verified SQLite copy of this database. Original media, external files and Workspace History folders need separate backups.</p>
<form method="post" action="/settings/backup">
<label for="backup">Backup folder</label>
<div class="toolbar"><input id="backup" name="folder" required value="{esc(app_paths.archive_folder(path, 'Backups'))}">
<button type="button" data-pick="backup">Choose folder…</button>
<button type="submit"{disabled}>Create backup</button></div></form></section>"""
        if documents:
            body += """<section class="panel" id="documents"><h2>Text and Word documents</h2>
<p><strong>Enabled for this archive.</strong> You can register TXT, Markdown, DOCX, DOC, ODT and RTF files.</p>
<a href="/inbox">Open Inbox</a> to scan for documents.</section>"""
        else:
            body += f"""<section class="panel" id="documents"><h2>Text and Word documents</h2>
<p>Enable TXT, Markdown, DOCX, DOC, ODT and RTF registration for this archive. A verified database backup will be saved in
{esc(app_paths.archive_folder(path, "Backups"))} before updating the database format. Older app versions may not understand document entries.</p>
<form method="post" action="/settings/documents"><button type="submit"{disabled}>Back up and enable documents</button></form></section>"""
        body += '</div><div data-settings="archives">'
    folder, name, proposed_inbox, problem = draft or (DEFAULT_FOLDER, "My Research Archive", DEFAULT_INBOX, "")
    feedback = ""
    if draft:
        feedback = (f'<p class="notice" role="alert" tabindex="-1" autofocus style="overflow-wrap:anywhere">'
                    f'<strong>Archive review failed. Nothing was created.</strong><br>{esc(problem)}</p>')
    body += f"""<section class="panel"><h2>Create a new archive</h2>{feedback}
<form method="post" action="/settings/preview">
<label for="archive-name">Archive name</label><div class="toolbar">
<input id="archive-name" name="name" value="{esc(name)}" maxlength="100" required></div>
<label for="destination">Database folder</label>
<div class="toolbar"><input id="destination" name="folder" required value="{esc(folder)}">
<button type="button" data-pick="destination">Choose folder…</button></div>
<div class="archive-preview"><strong>Proposed database path</strong>
<output id="archive-path" for="archive-name destination" data-home="{esc(Path.home())}" aria-live="polite"></output></div>
<label for="new-inbox">Default Inbox</label>
<div class="toolbar"><input id="new-inbox" name="inbox" required value="{esc(proposed_inbox)}">
<button type="button" data-pick="new-inbox">Choose folder…</button></div>
<p>Confirming creates any missing default folders. For custom locations, choose existing folders.</p>
<button type="submit"{disabled}>Review new archive</button></form></section>
<section class="panel"><h2>Open an existing archive</h2>
<form method="post" action="/settings/open"><label for="existing">Database file</label>
<div class="toolbar"><input id="existing" name="path" placeholder="Full path to an archive database" required>
<button type="button" data-pick="existing">Choose file…</button>
<button type="submit"{disabled}>Open archive</button></div></form>"""
    previous_default = SCHEMA.parent / "interface_test.db"
    if not app_paths.FROZEN and not path and previous_default.is_file() and str(previous_default) not in recent:
        body += f"""<h3>Existing test archive</h3>
<form class="toolbar" method="post" action="/settings/open">
<input type="hidden" name="path" value="{esc(previous_default)}">
<button type="submit"{disabled}>Open test archive</button><span>{esc(previous_default)}</span></form>"""
    others = [p for p in recent if p != str(path)]
    if others:
        body += '<h3>Recent archives</h3>'
        for previous in others:
            body += f"""<form class="toolbar" method="post" action="/settings/open">
<input type="hidden" name="path" value="{esc(previous)}">
<button type="submit"{disabled}>Open</button><span>{esc(previous)}</span></form>"""
    body += '</section>'
    if path:
        body += '</div><div data-settings="inbox">'
        body += f"""<section class="panel"><h2>Default Inbox</h2>
<p>This folder is remembered for {esc(path.name)}. Place files here or <a href="/inbox">open the Inbox</a> to scan another folder. Saving a folder never registers files.</p>
<form method="post" action="/settings/inbox">
<label for="default-inbox">Inbox folder</label>
<div class="toolbar"><input id="default-inbox" name="folder" required value="{esc(inbox)}">
<button type="button" data-pick="default-inbox">Choose folder…</button>
<button type="submit">Save Inbox</button></div></form></section>"""
        if defaults is not None:
            import model_manager
            catalog = model_manager.Catalog() if local_ai.active.provider == "builtin" else None
            body += f'</div><div data-settings="ai">{connection_form(locked, catalog)}'
            body += f'</div><div data-settings="defaults">{defaults_form(defaults, catalog)}'
        if output is not None:
            with closing(readonly(path)) as db:
                frames = frame_gallery.storage(db)
            body += f'</div><div data-settings="storage">{frames}{processing_setup(path, output)}'
        if network_panel:
            body += f'</div><div data-settings="network">{network_panel}'
        body += '</div>'
    return body + r"""<p id="picker-message" role="status"></p>
<script>
const settingsNav = document.querySelector('.settings-tabs');
if (settingsNav) {
  const groups = Array.from(document.querySelectorAll('[data-settings]'));
  const action = location.pathname.split('/').pop();
  const initial = ['preview', 'create', 'open'].includes(action) ? 'archives'
    : action.startsWith('ai') ? 'ai' : action === 'media' ? 'storage' : action;
  function showSettings() {
    const hash = location.hash.slice(1);
    const target = hash && document.getElementById(hash);
    const section = target && target.closest('[data-settings]');
    const key = section ? section.dataset.settings : hash || initial;
    const active = groups.find(group => group.dataset.settings === key) || groups[0];
    for (const group of groups) group.hidden = group !== active;
    for (const link of settingsNav.querySelectorAll('a')) {
      if (link.hash === '#' + active.dataset.settings) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    }
    if (section) target.scrollIntoView({block:'nearest'});
  }
  settingsNav.hidden = false;
  showSettings();
  window.addEventListener('hashchange', showSettings);
}
const provider = document.getElementById('ai-provider');
if (provider) provider.addEventListener('change', () => {
  document.getElementById('ai-port').value = provider.selectedOptions[0].dataset.port;
  const builtin = provider.value === 'builtin';
  document.getElementById('gguf-fields').hidden = !builtin;
  document.getElementById('gguf-download').hidden = !builtin;
  document.getElementById('external-help').hidden = builtin;
});
if (provider && new URLSearchParams(location.search).get('choose') === 'gguf'
    && provider.querySelector('option[value="builtin"]') && provider.value !== 'builtin') {
  provider.value = 'builtin';
  provider.dispatchEvent(new Event('change'));
}
const studioCheck = document.getElementById('check-studio');
if (studioCheck) studioCheck.addEventListener('click', async () => {
  const status = document.getElementById('studio-status');
  studioCheck.disabled = true;
  status.textContent = 'Checking saved connection…';
  try {
    const response = await fetch('/lm-models', {cache:'no-store'});
    const data = await response.json();
    if (data.error) { status.textContent = data.error; return; }
    if (!response.ok || !Array.isArray(data.models)) throw new Error();
    const loaded = data.models.filter(model => model.loaded).length;
    status.textContent = data.models.length
      ? 'Connected · ' + data.models.length + ' models listed' + (data.models[0].loaded === null ? '' : ' · ' + loaded + ' loaded')
      : 'Connected · No language models listed. Load a model in the selected server.';
  } catch {
    status.textContent = 'Model list unavailable. Check the saved port and start the selected server.';
  } finally {
    studioCheck.disabled = false;
  }
});
const archiveName = document.getElementById('archive-name');
const destination = document.getElementById('destination');
const preview = document.getElementById('archive-path');
function updateArchivePath() {
  const name = archiveName.value.trim().replace(/\.db$/i, '').trim();
  const folder = destination.value.trim().replace(/^~(?=\/|$)/, () => preview.dataset.home);
  if (!name || name.startsWith('.') || /[\/\\:]/.test(name)) {
    preview.textContent = 'Enter an archive name without a path or leading dot.';
  } else if (!folder.startsWith('/')) {
    preview.textContent = 'Choose a database folder or enter its full path.';
  } else {
    preview.textContent = folder.replace(/\/+$/, '') + '/' + name + '.db';
  }
}
archiveName.addEventListener('input', updateArchivePath);
destination.addEventListener('input', updateArchivePath);
window.addEventListener('pageshow', updateArchivePath);
updateArchivePath();
document.querySelectorAll('[data-pick]').forEach(button => {
  button.addEventListener('click', async () => {
    const target = document.getElementById(button.dataset.pick);
    const message = document.getElementById('picker-message');
    button.disabled = true;
    try {
      const body = new URLSearchParams({kind: (target.id === 'existing' || target.id.startsWith('gguf-')) ? 'file' : 'folder',
        archive_token: button.form.elements.archive_token.value});
      const result = await fetch('/settings/pick', {method: 'POST', body});
      if (!result.ok) throw new Error();
      const value = await result.text();
      if (value) {
        target.value = value;
        if (target === destination) updateArchivePath();
      }
      message.textContent = '';
    } catch {
      message.textContent = 'The chooser is unavailable. Enter the full path or refresh Settings.';
      message.scrollIntoView({block:'nearest'});
    } finally {button.disabled = false;}
  });
});
</script></div>"""

OLD_TYPES = "media_type IN ('pdf','image','video','audio')"
DOCUMENT_TYPES = "media_type IN ('pdf','image','video','audio','document')"


def documents_enabled(db):
    return DOCUMENT_TYPES in db.execute("SELECT sql FROM sqlite_master WHERE name='files'").fetchone()[0]


def enable_documents(path):
    """Upgrade a known v1 archive only after taking a verified SQLite snapshot."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        if documents_enabled(db):
            raise ValueError("Document support is already enabled.")
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("PRAGMA legacy_alter_table=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if busy(db):
                raise ValueError("Finish processing before upgrading this database.")
            sql = db.execute("SELECT sql FROM sqlite_master WHERE name='files'").fetchone()[0]
            # SQLite quotes the table name after ALTER TABLE ... RENAME TO files.
            if sql.startswith('CREATE TABLE "files" ('):
                sql = 'CREATE TABLE files (' + sql.removeprefix('CREATE TABLE "files" (')
            if sql.count(OLD_TYPES) != 1 or not sql.startswith("CREATE TABLE files ("):
                raise ValueError("Unrecognized archive layout. No changes made.")
            folder = app_paths.archive_folder(path, "Backups")
            folder.mkdir(mode=0o700, exist_ok=True)
            backup = destination(str(folder), path.stem + datetime.now().strftime(" before documents %Y%m%d_%H%M%S_%f"))
            write_archive(backup, path)
            definitions = db.execute("""SELECT sql FROM sqlite_master WHERE tbl_name='files'
                                        AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
            db.execute(sql.replace(OLD_TYPES, DOCUMENT_TYPES).replace("CREATE TABLE files (","CREATE TABLE files_v2 (",1))
            db.execute("INSERT INTO files_v2 SELECT * FROM files")
            if db.execute("SELECT * FROM files EXCEPT SELECT * FROM files_v2 LIMIT 1").fetchone():
                raise ValueError("File verification failed. Upgrade cancelled.")
            db.execute("DROP TABLE files")
            db.execute("ALTER TABLE files_v2 RENAME TO files")
            for definition, in definitions:
                db.execute(definition)
            db.execute("INSERT INTO schema_migrations VALUES(2,?,?)", ("documents",datetime.now(timezone.utc).isoformat()))
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Database verification failed. Upgrade cancelled.")
    return backup
