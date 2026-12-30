"""Per-item extractions. Only processing history and machine outputs are written."""
import hashlib
import json
import local_ai
from pathlib import Path

import generate_long_index as generator
from image_processing import analyze_image
from highlights import SOURCE_GUIDANCE
from registration import sha256

SOURCES = {
    "document": "Document body text. Embedded pictures and page layout are excluded.",
    "pdf": "Text from the latest OCR copy if available, otherwise the original PDF. Pages without text are skipped.",
    "image": "The original image, resized for a vision model.",
    "audio": "The latest saved audio transcript.",
    "video": "Choose the latest saved video inputs. Each source is analyzed separately.",
}


def version_control(media):
    sources = "transcript" if media == "audio" else "transcript and frame descriptions"
    return f"""<p><label>Custom extraction source
<select name="source_version">
<option value="edited">Use edits when available</option>
<option value="original">Original machine text only</option>
</select></label><br>Applies to the latest {sources}.
Sources without edits use the original text.</p>"""


def source_edits(db, file_id, outputs, version):
    """Pin edits at submission without duplicating long transcripts in job history."""
    if version == "original":
        return {}
    if version != "edited":
        raise ValueError("Choose a valid extraction source version.")
    edits = {}
    for kind, oid in outputs.items():
        row = db.execute("""SELECT edited_text,edited_utc FROM analysis_output_edits
                            WHERE source_file_id=? AND output_id=?""", (file_id, oid)).fetchone()
        if row:
            if not row[0].strip():
                raise ValueError("The edited copy is empty. Restore its text or choose original machine text.")
            edits[kind] = {"edited_utc": row[1], "sha256": hashlib.sha256(row[0].encode()).hexdigest()}
    return edits


def source_details(config):
    details = []
    for kind, oid in config.get("outputs", {}).items():
        edit = config.get("source_edits", {}).get(kind)
        version = "Edited copy saved " + edit["edited_utc"] if edit else "Original machine text"
        details.append(f"{kind.replace('_', ' ').capitalize()} #{oid} · {version}")
    return details


def queue(db, file_id, model, prompt, video_sources=None, source_version="edited"):
    if not model or len(model) > 200 or not prompt or len(prompt) > 4000:
        raise ValueError("Enter a model name (up to 200 characters) and instructions (up to 4,000 characters).")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    item = db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not item or item["media_type"] not in SOURCES or item["path"].startswith("sample://"):
        raise ValueError("Choose a registered document, image, audio or video file.")
    if db.execute("SELECT 1 FROM processing_runs WHERE file_id=? AND status IN ('queued','running')", (file_id,)).fetchone():
        raise ValueError("This item already has a queued or running job.")
    settings = {"prompt": prompt, "media": item["media_type"], "sha256": item["sha256"]}
    if settings["media"] == "pdf":
        ocr = db.execute("""SELECT derivative_file_id FROM derivatives
                            WHERE source_file_id=? AND kind='ocr_pdf' ORDER BY id DESC LIMIT 1""",
                         (file_id,)).fetchone()
        settings["input_id"] = ocr[0] if ocr else file_id
    elif settings["media"] in ("audio", "video"):
        kinds = [settings["media"] + "_transcript"]
        if settings["media"] == "video":
            kinds.append("video_frame_analysis")
            if video_sources is not None:
                if not video_sources or not set(video_sources).issubset(kinds):
                    raise ValueError("Choose a saved transcript or frame descriptions.")
                kinds = list(dict.fromkeys(video_sources))
        settings["outputs"] = {}
        for kind in kinds:
            row = db.execute("""SELECT id FROM analysis_outputs WHERE file_id=? AND analysis_kind=?
                                AND trim(response_text)!='' ORDER BY id DESC LIMIT 1""", (file_id, kind)).fetchone()
            if not row and settings["media"] == "video" and video_sources is None:
                continue
            if not row:
                raise ValueError(f"Missing {kind.replace('_', ' ')}. Process this item first.")
            settings["outputs"][kind] = row[0]
        if not settings["outputs"]:
            raise ValueError("No saved transcript or frame descriptions. Process a video stage first.")
        settings["source_version"] = source_version
        settings["source_edits"] = source_edits(db, file_id, settings["outputs"], source_version)
    return db.execute("""INSERT INTO processing_runs(file_id,job_type,tool,model_id,status,settings_json)
                         VALUES(?,'custom_extraction',?,?,'queued',?)""",
                      (file_id, local_ai.active.name, model, json.dumps(settings))).lastrowid


def inputs(db, file_id, settings):
    item = db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if not item or item["sha256"] != settings["sha256"] or item["media_type"] != settings["media"]:
        raise ValueError("Item registration changed.")
    if "outputs" in settings:
        parts = []
        for kind, output_id in settings["outputs"].items():
            row = db.execute("""SELECT response_text FROM analysis_outputs
                                WHERE file_id=? AND id=? AND analysis_kind=?""",
                             (file_id, output_id, kind)).fetchone()
            if not row or not (row[0] or "").strip():
                raise ValueError("Saved source analysis is unavailable.")
            text = row[0]
            edit = settings.get("source_edits", {}).get(kind)
            if edit:
                saved = db.execute("""SELECT edited_text, edited_utc FROM analysis_output_edits
                                      WHERE source_file_id=? AND output_id=?""", (file_id, output_id)).fetchone()
                if (not saved or saved[1] != edit["edited_utc"] or
                        hashlib.sha256(saved[0].encode()).hexdigest() != edit["sha256"]):
                    raise ValueError("Edited source changed after submission. Review the latest copy and retry.")
                text = saved[0]
            for start in range(0, len(text), generator.CHUNK_SIZE):
                parts.append((kind.replace("_", " "), text[start:start + generator.CHUNK_SIZE]))
        return parts
    label = "Original"
    if settings.get("input_id", file_id) != file_id:
        label = "OCR copy"
        item = db.execute("""SELECT f.* FROM derivatives d JOIN files f ON f.id=d.derivative_file_id
                             WHERE d.source_file_id=? AND f.id=? AND d.kind='ocr_pdf'""",
                          (file_id, settings["input_id"])).fetchone()
        if not item:
            raise ValueError("OCR registration changed.")
    path = Path(item["path"])
    if not path.is_file() or sha256(path) != item["sha256"]:
        raise ValueError(f"{label} missing or changed.")
    if settings["media"] == "document":
        from text_documents import parts as document_parts
        return document_parts(path)
    if settings["media"] == "image":
        return [(label, path)]
    parts = [(f"{label}, pages {section['pages']}", section["text"]) for section in generator.sections(path)]
    if not parts:
        raise ValueError("No extractable text. Run OCR first.")
    return parts


def extract(parts, media, model, prompt, report):
    instruction = SOURCE_GUIDANCE + prompt
    answers = []
    for n, (label, content) in enumerate(parts, 1):
        report(f"Extracting part {n} of {len(parts)} · {label}")
        if media == "image":
            answer = analyze_image(content, model, prompt=instruction)
        else:
            answer = generator.ask(instruction, label + "\n" + content, model=model)
        if len(parts) > 1:
            answer = f"Part {n} of {len(parts)} — {label}\n{answer}"
        answers.append(answer)
    return "\n\n".join(answers)


def run(connect, now, run_id):
    try:
        with connect() as db:
            if not db.execute("""UPDATE processing_runs SET status='running',started_utc=?
                                 WHERE id=? AND status='queued' AND job_type='custom_extraction'""",
                              (now(), run_id)).rowcount:
                return
            job = db.execute("SELECT * FROM processing_runs WHERE id=?", (run_id,)).fetchone()
        settings = json.loads(job["settings_json"])
        model, file_id = job["model_id"], job["file_id"]
        with connect() as db:
            parts = inputs(db, file_id, settings)
        def report(message):
            with connect() as db:
                db.execute("UPDATE processing_runs SET notes=? WHERE id=? AND status='running'", (message, run_id))
        result = extract(parts, settings["media"], model, settings["prompt"], report)
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if inputs(db, file_id, settings) != parts:
                raise ValueError("Source changed during extraction.")
            if not db.execute("""UPDATE processing_runs SET status='completed',finished_utc=?,notes=?
                                 WHERE id=? AND status='running'""",
                              (now(), f"{len(parts)} part(s). See Saved analyses.", run_id)).rowcount:
                return
            db.execute("""INSERT INTO analysis_outputs
                          (file_id,processing_run_id,analysis_kind,model_id,prompt,response_text,created_utc)
                          VALUES(?,?,'custom_extraction',?,?,?,?)""",
                       (file_id, run_id, model, settings["prompt"], result, now()))
    except Exception as error:
        with connect() as db:
            db.execute("""UPDATE processing_runs SET status='failed',finished_utc=?,error_text=?
                          WHERE id=? AND status IN ('running','queued')""", (now(), str(error), run_id))


def library(db, name=None, prompt=None):
    """Named instructions live with their archive, independent of run history."""
    if name is not None:
        if not 1 <= len(name) <= 100 or not prompt or len(prompt) > 4000:
            raise ValueError("Enter a prompt name and up to 4,000 characters of instructions.")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS extraction_prompts (
                     name TEXT PRIMARY KEY COLLATE NOCASE, instructions TEXT NOT NULL)""")
        if not db.execute("INSERT OR IGNORE INTO extraction_prompts VALUES(?,?)", (name, prompt)).rowcount:
            raise ValueError("That name is already in use. Choose another name to keep both versions.")
    elif not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='extraction_prompts'").fetchone():
        return []
    return [tuple(row) for row in db.execute("SELECT name,instructions FROM extraction_prompts ORDER BY name")]


def library_controls(prompts):
    from html import escape
    return '<div id="prompt-library" hidden data-prompts="' + escape(json.dumps(prompts)) + '''"></div>
<script>
document.addEventListener("DOMContentLoaded", () => {
  let prompts = JSON.parse(document.getElementById("prompt-library").dataset.prompts);
  const menus = [];
  function populate(menu) {
    menu.replaceChildren(new Option("Choose a saved prompt", ""));
    prompts.forEach(([name], index) => menu.add(new Option(name, String(index))));
  }
  for (const field of document.querySelectorAll('textarea[name="prompt"], textarea[name="video_prompt"]')) {
    const tools = document.createElement("div");
    tools.className = "toolbar";
    const menu = document.createElement("select");
    menu.setAttribute("aria-label", "Saved prompts in this archive");
    menus.push(menu);
    populate(menu);
    menu.addEventListener("change", () => {
      if (menu.value === "") return;
      const text = prompts[Number(menu.value)][1];
      if (!field.value.trim() || field.value === text || confirm("Replace the current instructions with this saved prompt?")) {
        field.value = text;
        field.focus();
      }
      menu.value = "";
    });
    const save = document.createElement("button");
    save.type = "button";
    save.textContent = "Save prompt to archive";
    const status = document.createElement("span");
    status.setAttribute("role", "status");
    save.addEventListener("click", async () => {
      const instructions = field.value.trim();
      if (!instructions) { status.textContent = "Enter instructions first."; field.focus(); return; }
      const name = window.prompt("Name this prompt (up to 100 characters)");
      if (!name) return;
      save.disabled = true;
      try {
        const body = new URLSearchParams({name, instructions, archive_token:field.form.elements.archive_token.value});
        const response = await fetch("/save-prompt", {method:"POST", body});
        if (!response.headers.get("Content-Type")?.includes("application/json")) throw new Error();
        const result = await response.json();
        if (result.error) { status.textContent = result.error; return; }
        prompts = result.prompts;
        menus.forEach(populate);
        status.textContent = "Prompt saved in this archive.";
      } catch {
        status.textContent = "Could not save. Check the active archive and refresh the page.";
      } finally { save.disabled = false; }
    });
    tools.append(menu, save, status);
    (field.closest("label") || field).after(tools);
  }
});
</script>'''
