"""Review sparse PDF text and recover selected pages or whole empty scans."""
from html import escape
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile

import pymupdf
from PIL import Image, ImageChops, ImageFilter
from pdf_pipeline import page_issue
import document_checkpoints as checkpoints
import document_analysis
from image_processing import analyze_image
from pdf_pipeline import generator, pdf_highlights, text_coverage
from registration import sha256

EMPTY = "OCR result has no extractable text; manual review required"
HELD = "No extractable text. Open the PDF and choose Analyze as image or Retry OCR, or review it manually."
PROMPT = ("Describe this PDF page as an image for a research archive. Transcribe legible text, "
          "distinguish observations from uncertainty and do not invent names, dates or details.")


def controls(vision, known=False):
    warning = '<p role="status"><strong>Previous OCR found no text. Choose how to proceed.</strong></p>' if known else ''
    return f"""<fieldset><legend>If OCR finds no text in the entire PDF</legend>{warning}
<label>Action <select name="pdf_fallback">
<option value="review">Mark for manual review</option>
<option value="vision">Analyze as image</option>
<option value="retry">Retry OCR with rotation and deskew</option>
</select></label>
<p><label>PDF vision model <input class="lm-model-input" data-purpose="vision" name="pdf_vision"
value="{escape(vision)}" maxlength="200"></label></p>
<p>Image analysis sends each page to the local vision model. Long PDFs can take considerable time.
Retry OCR makes one enhanced pass. If it finds no text, the PDF is held for review.</p></fieldset>"""


def parse(data):
    if "page_action" in data:
        pages = sorted(set(int(n) for n in data.get("page", [])))
        if not pages or pages[0] < 1 or data["page_action"] not in (["contrast"], ["vision"]):
            raise ValueError("Select one or more PDF pages and a recovery method.")
        model = data.get("pdf_vision", [""])[0].strip()
        if data["page_action"] == ["vision"] and not 1 <= len(model) <= 200:
            raise ValueError("Choose a vision model.")
        return dict(pdf_fallback=data["page_action"][0], pdf_pages=pages, pdf_vision=model)
    action = data.get("pdf_fallback", ["review"])[0]
    model = data.get("pdf_vision", [""])[0].strip()
    if action not in ("review", "vision", "retry"):
        raise ValueError("Choose a PDF fallback action.")
    if action == "vision" and not 1 <= len(model) <= 200:
        raise ValueError("Enter a PDF vision model.")
    return dict(pdf_fallback=action, pdf_vision=model if action == "vision" else "")


def known_empty(db, fid):
    return bool(db.execute("""SELECT 1 FROM ocr_jobs j JOIN files f ON f.id=j.source_file_id
        WHERE f.id=? AND j.source_sha256=f.sha256 AND (
        (j.status='held' AND j.last_error=?) OR (j.status='pending' AND EXISTS (
        SELECT 1 FROM processing_runs p WHERE p.file_id=f.id AND p.error_text=?)))""",
        (fid, EMPTY, EMPTY)).fetchone())


def review(db, fid, vision, vision_available, ocr_available):
    row = db.execute("""SELECT f.path,f.sha256,copy.path,copy.sha256 FROM files f
        LEFT JOIN derivatives d ON d.source_file_id=f.id AND d.kind='ocr_pdf'
        LEFT JOIN files copy ON copy.id=d.derivative_file_id
        WHERE f.id=? AND f.media_type='pdf' ORDER BY d.id DESC LIMIT 1""", (fid,)).fetchone()
    if not row:
        raise ValueError("Select a registered PDF.")
    original, digest, copy, copy_hash = row
    if sha256(Path(original)) != digest or (copy and sha256(Path(copy)) != copy_hash):
        raise ValueError("PDF changed. Review its registration first.")
    rows = []
    with pymupdf.open(copy or original) as pdf:
        for number, page in enumerate(pdf, 1):
            text = page.get_text()
            issue = page_issue(text)
            if issue:
                rows.append(f'<p><label><input type="checkbox" name="page" value="{number}"> '
                            f'<strong>Page {number} · {issue}</strong></label><br>{escape(text[:240])}</p>')
    body = (f'<h1>Review PDF pages</h1><a href="/?id={fid}">Return to PDF</a>'
            '<p>Check the original. A page may contain a photograph, a heading or faint writing '
            'even if text extraction found little. Only flagged pages are listed.</p>')
    if not rows:
        return body + '<p>No low-text or garbled pages detected.</p>'
    body += f"""<form id="pdf-recovery" method="post" action="/process-pdf">
<input type="hidden" name="file_id" value="{fid}">
<div class="toolbar" id="pdf-selection" style="align-items:center">
<button type="button" id="pdf-select-all">Select all</button>
<button type="button" id="pdf-clear">Clear selection</button>
<span role="status" id="pdf-count">0 of {len(rows)} flagged pages selected</span>
</div>
<div id="pdf-flagged" role="region" aria-label="Flagged PDF pages" tabindex="0"
style="max-height:45vh;overflow:auto;padding:0 .75rem;border:1px solid #aeb9bd;border-radius:.4rem">
{"".join(rows)}</div>
<p>Choose pages to recover. Results go to Saved analyses. Check all readings against the original.</p>"""
    if ocr_available:
        body += ('<button name="page_action" value="contrast">Retry OCR with local contrast</button>'
                 '<p>Reduces speckling on faded pages. May lose fine details. No model required.</p>')
    if vision_available:
        body += f"""<label>Vision model <input class="lm-model-input" data-purpose="vision"
name="pdf_vision" value="{escape(vision)}"></label>
<button name="page_action" value="vision">Analyze selected pages as images</button>"""
    else:
        body += '<p>Image analysis needs a compatible vision model. You can still review the original.</p>'
    return body + """</form>
<script>
(() => {
  const list = document.getElementById('pdf-flagged');
  const pages = list.querySelectorAll('input[name="page"]');
  const count = document.getElementById('pdf-count');
  function update() {
    const checked = list.querySelectorAll('input[name="page"]:checked').length;
    count.textContent = checked + ' of ' + pages.length + ' flagged pages selected';
    for (const button of document.querySelectorAll('#pdf-recovery button[name="page_action"]')) {
      button.disabled = checked === 0;
    }
  }
  function select(checked) {
    for (const page of pages) page.checked = checked;
    update();
  }
  document.getElementById('pdf-select-all').onclick = () => select(true);
  document.getElementById('pdf-clear').onclick = () => select(false);
  list.addEventListener('change', update);
  window.addEventListener('pageshow', update);
  update();
})();
</script>"""


def contrast_ocr(page):
    scale = 3200 / max(page.rect.width, page.rect.height)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY, alpha=False)
    gray = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    # Compare smoothed ink to its local background to handle uneven exposure.
    ink = ImageChops.subtract(gray.filter(ImageFilter.GaussianBlur(1.5)),
                              gray.filter(ImageFilter.GaussianBlur(16)), offset=180)
    with BytesIO() as data:
        ink.point(lambda value: 255 if value > 167 else 0).save(data, "PNG")
        result = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "3"],
                                input=data.getvalue(), capture_output=True, timeout=120, check=True)
    return result.stdout.decode().strip()


def describe(source, model, selected=None, *, contrast=False, checkpoint=None):
    pages = []
    with pymupdf.open(source) as pdf:
        if selected and max(selected) > len(pdf):
            raise ValueError("Selected page is outside the PDF.")
        for number in selected or range(1, len(pdf) + 1):
            page = pdf[number - 1]
            if contrast:
                pages.append(f"Page {number}\n{contrast_ocr(page) or 'No text recovered.'}")
                continue
            scale = 1600 / max(page.rect.width, page.rect.height)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            with BytesIO(pix.tobytes("png")) as image:
                answer = analyze_image(image, model, prompt=PROMPT)
            pages.append(f"Page {number}\n{answer}")
            if checkpoint:
                checkpoint(number, len(pdf), pages[-1])
    if contrast:
        return "Contrast-adjusted OCR · Verify against the original.\n\n" + "\n\n".join(pages)
    return "Visual analysis of original PDF · Verify against the original.\n\n" + "\n\n".join(pages)


def enhanced_ocr(source, checkpoint=None):
    with tempfile.TemporaryDirectory(prefix="archive-ocr-") as folder:
        copy = Path(folder) / "retry.pdf"
        result = subprocess.run(["ocrmypdf", "--force-ocr", "--rotate-pages", "--deskew",
                                 "--output-type", "pdf", str(source), str(copy)],
                                capture_output=True, timeout=600)
        if result.returncode:
            raise ValueError(f"Enhanced OCR failed (exit {result.returncode}). Check OCRmyPDF or choose image analysis.")
        coverage = text_coverage(copy)
        if not any(coverage):
            return None
        sections = generator.sections(copy, by_page=True)
        if not sections:
            return None
        text = pdf_highlights(sections, checkpoint)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("The PDF model returned an empty response.")
        missing = [str(i) for i, n in enumerate(coverage, 1) if not n]
        warning = "Incomplete OCR. Check pages " + ", ".join(missing) + ".\n" if missing else ""
        return warning + text


def recover(connect, now, run_id, source, digest, text_model):
    with connect() as db:
        fid, raw = db.execute("SELECT file_id,settings_json FROM processing_runs WHERE id=?", (run_id,)).fetchone()
        config = json.loads(raw)
        selected = config.get("pdf_pages")
        if not selected:
            db.execute("""UPDATE ocr_jobs SET status='held',last_error=?,updated_utc=?
                      WHERE source_file_id=? AND source_sha256=? AND status IN ('pending','held')""",
                   (EMPTY, now(), fid, digest))
    action = config.get("pdf_fallback", "review")
    answer = None
    if sha256(source) != digest:
        raise ValueError("PDF changed before recovery.")
    mode = config.get("document_mode", "quick")
    checkpoint = checkpoints.Recorder(connect, run_id, digest, pdf=True, mode=mode)
    if action == "vision":
        model = config["pdf_vision"]
        prompt = "Source: original PDF rendered as images. " + PROMPT
        if selected or mode == "quick":
            answer = describe(source, model, selected)
        else:
            notes = describe(source, model, checkpoint=checkpoint)
            prompt += f" Page descriptions by {model}. Final synthesis by {text_model}."
            model = text_model
            answer = document_analysis.synthesize(document_analysis.INTRO + notes, generator.ask,
                                                  lambda message: None, save_step=checkpoint.step)
    elif action == "contrast" and selected:
        model = "Tesseract"
        prompt = "Selected original pages with local contrast adjustment."
        answer = describe(source, model, selected, contrast=True)
    elif action == "retry":
        model = text_model
        prompt = "Source: original PDF with temporary enhanced OCR (force, rotation and deskew)."
        answer = enhanced_ocr(source, checkpoint)
    if sha256(source) != digest:
        raise ValueError("PDF changed during recovery.")
    with connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT path,sha256 FROM files WHERE id=? AND media_type='pdf'", (fid,)).fetchone()
        if not row or row[1] != digest or Path(row[0]).resolve(strict=True) != source:
            raise ValueError("PDF registration changed during recovery.")
        stamp = now()
        if answer is None:
            db.execute("""INSERT OR IGNORE INTO archive_item_reviews(file_id,status,updated_utc)
                          VALUES(?,'needs_further_review',?)""", (fid, stamp))
            db.execute("UPDATE processing_runs SET status='held',finished_utc=?,error_text=? WHERE id=?",
                       (stamp, HELD, run_id))
            return
        db.execute("""INSERT INTO analysis_outputs(file_id,processing_run_id,analysis_kind,model_id,prompt,response_text,created_utc)
                      VALUES(?,?,'pdf_analysis',?,?,?,?)""", (fid, run_id, model, prompt, answer, stamp))
        db.execute("""INSERT INTO cards(file_id,editable_card,review_status,generated_utc,model_id)
            SELECT ?,?,'needs_further_review',?,? WHERE ? AND NOT EXISTS (
            SELECT 1 FROM cards WHERE file_id=? OR file_id IN (
              SELECT derivative_file_id FROM derivatives WHERE source_file_id=? AND kind='ocr_pdf'))""",
                   (fid, answer, stamp, model, not selected, fid, fid))
        db.execute("UPDATE processing_runs SET status='completed',model_id=?,finished_utc=?,notes=? WHERE id=?",
                   (model, stamp, prompt, run_id))
