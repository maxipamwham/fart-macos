"""Local text extraction and indexing for registered research documents."""
import json
import subprocess
import document_checkpoints as checkpoints
import document_analysis
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile, BadZipFile

import generate_long_index as generator
import highlights
from functools import partial
from registration import sha256

EXTENSIONS = {".txt", ".md", ".markdown", ".docx", ".doc", ".rtf", ".odt"}
LIMIT = 64 * 1024 * 1024
PROMPT = highlights.DOCUMENT_CARD


def xml_text(path, word):
    with ZipFile(path) as archive:
        member = archive.getinfo("word/document.xml" if word else "content.xml")
        if member.file_size > LIMIT:
            raise ValueError("Document text exceeds 64 MiB.")
        raw = archive.read(member)
    if b"<!DOCTYPE" in raw.upper():
        raise ValueError("Unsupported document XML declaration.")
    root = ElementTree.fromstring(raw)
    paragraphs = []
    for paragraph in root.iter():
        tag = paragraph.tag.rsplit("}", 1)[-1]
        if tag not in ("p", "h"):
            continue
        if word:
            runs = []
            for elem in paragraph.iter():
                name = elem.tag.rsplit("}", 1)[-1]
                if name == "t":
                    runs.append(elem.text or "")
                elif name in ("br", "cr", "tab"):
                    runs.append("\t" if name == "tab" else "\n")
            paragraphs.append("".join(runs))
        else:
            paragraphs.append("".join(paragraph.itertext()))
    return "\n".join(paragraphs)


def read(path):
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in EXTENSIONS or path.stat().st_size > LIMIT:
        raise ValueError("Unsupported document format or file larger than 64 MiB.")
    try:
        if ext in (".docx", ".odt"):
            text = xml_text(path, ext == ".docx")
        elif ext == ".rtf":
            from striprtf.striprtf import rtf_to_text
            raw = path.read_bytes()
            if not raw.startswith(b"{\\rtf"):
                raise ValueError("Invalid RTF header.")
            text = rtf_to_text(raw.decode("cp1252"))
        elif ext == ".doc":
            result = subprocess.run(["/usr/bin/textutil", "-format", "doc", "-convert", "txt", "-stdout",
                                     "-noload", "-nostore", "--", str(path)], capture_output=True, timeout=60, check=True)
            text = result.stdout.decode("utf-8-sig")
        else:
            raw = path.read_bytes()
            text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    except (BadZipFile, KeyError, ElementTree.ParseError, UnicodeError, subprocess.SubprocessError, RuntimeError) as exc:
        raise ValueError("Cannot read this document. Try saving it as UTF-8 text or an unprotected DOCX.") from exc
    if not text.strip() or "\x00" in text:
        raise ValueError("No readable body text. Image-only documents may need OCR.")
    return text


def parts(path):
    """Independent parts for Custom Extraction only."""
    text = read(path)
    return [(f"Document section {i // generator.CHUNK_SIZE + 1}", text[i:i+generator.CHUNK_SIZE])
            for i in range(0, len(text), generator.CHUNK_SIZE)]


def run(connect, now, run_id):
    try:
        with connect() as db:
            if not db.execute("""UPDATE processing_runs SET status='running', started_utc=?
                                 WHERE id=? AND job_type='document_interface' AND status='queued'""",
                              (now(),run_id)).rowcount:
                return
            item = db.execute("""SELECT f.id,f.path,f.sha256,p.model_id,p.settings_json FROM processing_runs p
                              JOIN files f ON f.id=p.file_id WHERE p.id=? AND f.media_type='document'""",
                              (run_id,)).fetchone()
        if not item or sha256(Path(item["path"])) != item["sha256"]:
            raise ValueError("Document changed since registration.")
        model = item["model_id"]
        config = json.loads(item["settings_json"])
        owner = config.get("resume_document", run_id)
        def progress(message):
            with connect() as db:
                db.execute("UPDATE processing_runs SET notes=? WHERE id=?", (message,run_id))
        checkpoint = checkpoints.Recorder(connect, run_id, item["sha256"], owner=owner)

        ask = partial(generator.ask, model=model)
        if "resume_document" in config:
            with connect() as db:
                material, section_model = checkpoints.load(db, owner, item["id"])
            if section_model != config["section_model"]:
                raise ValueError("The section model changed. Review the checkpoint before retrying.")
            progress(f"Retrying final synthesis from job {owner}")
            output = document_analysis.synthesize(material, ask, progress, save_step=checkpoint.step)
        else:
            output = document_analysis.analyze(read(item["path"]), ask, progress, checkpoint,
                                               document_mode=config.get("document_mode", "quick"))
        if not output.strip():
            raise ValueError("Empty model response. Check the model and response limit in Settings.")
        if sha256(Path(item["path"])) != item["sha256"]:
            raise ValueError("Document changed during analysis.")
        with connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM files WHERE id=? AND path=? AND sha256=?",
                              (item["id"],item["path"],item["sha256"])).fetchone():
                raise ValueError("Document registration changed.")
            stamp = now()
            db.execute("""INSERT INTO analysis_outputs(file_id,processing_run_id,analysis_kind,model_id,prompt,response_text,created_utc)
                          VALUES(?,?,'document_analysis',?,?,?,?)""",(item["id"],run_id,model,PROMPT,output,stamp))
            db.execute("""INSERT INTO cards(file_id,original_ai_card,editable_card,review_status,generated_utc,model_id)
                          VALUES(?,?,?,'needs_further_review',?,?) ON CONFLICT(file_id) DO NOTHING""",
                       (item["id"],output,output,stamp,model))
            checkpoints.finish(db, owner)
            db.execute("UPDATE processing_runs SET status='completed',finished_utc=?,notes=? WHERE id=?",
                       (stamp,"Saved document analysis.",run_id))
    except Exception as error:
        with connect() as db:
            db.execute("UPDATE processing_runs SET status='failed',finished_utc=?,error_text=? WHERE id=? AND status='running'",
                       (now(),str(error),run_id))
