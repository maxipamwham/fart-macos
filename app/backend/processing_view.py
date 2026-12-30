"""Read processing history and render the queue without invoking workers."""
from datetime import datetime, timezone
from ai_notice import REMINDER
from html import escape
import json
import video_options
import pdf_fallback
import document_analysis
import document_checkpoints as checkpoints

from mixed_processing import CANCELLED, batch_counts, finish_if_settled, outcome

GROUPS = {
    "active": ("Active", ("running", "queued")),
    "completed": ("Completed", ("completed",)),
    "failed": ("Needs attention", ("failed", "interrupted", "held")),
}
LABELS = {"ai_index": "PDF indexing", "custom_extraction": "Custom extraction"}
for media in ("image", "audio", "video", "pdf", "document"):
    title = "PDF" if media == "pdf" else media.title()
    LABELS[media + "_interface"] = title + " analysis"
    LABELS[media + "_reanalysis"] = title + " reanalysis"


def label(kind):
    return LABELS.get(kind, kind.replace("_", " ").capitalize())


def state(status, notes):
    return "Cancelled" if status == "held" and notes == CANCELLED else status.replace("_", " ").capitalize()


def has_batches(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interface_batch_items'").fetchone())


def has_priorities(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='queue_priority'").fetchone())


def priority_order(db):
    if not has_priorities(db):
        return "p.id"
    return "(SELECT rank FROM queue_priority WHERE run_id=p.id) DESC, p.id"


def priorities(db):
    if not has_priorities(db):
        return []
    return [r[0] for r in db.execute("""SELECT q.run_id FROM queue_priority q
        JOIN processing_runs p ON p.id=q.run_id WHERE p.status='queued' ORDER BY q.rank DESC""")]


def promote(db, rid):
    db.execute("BEGIN IMMEDIATE")
    if not waiting(db, f"job-{rid}"):
        raise ValueError("Job is no longer waiting.")
    db.execute("""CREATE TABLE IF NOT EXISTS queue_priority (
        rank INTEGER PRIMARY KEY, run_id INTEGER UNIQUE NOT NULL REFERENCES processing_runs(id) ON DELETE CASCADE)""")
    db.execute("""DELETE FROM queue_priority WHERE run_id=?
        OR run_id NOT IN (SELECT id FROM processing_runs WHERE status='queued')""", (rid,))
    db.execute("INSERT INTO queue_priority(run_id) VALUES (?)", (rid,))
    return priorities(db)


def waiting(db, scope="all"):
    query = """SELECT p.id, p.job_type, f.filename FROM processing_runs p
               LEFT JOIN files f ON f.id=p.file_id
               WHERE p.status='queued' AND p.job_type!='registration'"""
    params = ()
    if scope != "all":
        kind, _, raw = scope.partition("-")
        if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
            raise ValueError("Invalid queue selection.")
        params = (int(raw),)
        if kind == "job":
            query += " AND p.id=?"
        elif kind == "batch" and has_batches(db):
            query += " AND p.id IN (SELECT run_id FROM interface_batch_items WHERE batch_id=?)"
        else:
            raise ValueError("Invalid queue selection.")
    return db.execute(query + " ORDER BY " + priority_order(db), params).fetchall()


def cancel(db, reviewed, timestamp, scope="all"):
    db.execute("BEGIN IMMEDIATE")
    current = [r["id"] for r in waiting(db, scope)]
    if not current or current != reviewed:
        raise ValueError("The queue changed. Review the waiting files again. Nothing was cancelled.")
    db.executemany("""UPDATE processing_runs SET status='held', notes=?,finished_utc=?
                      WHERE id=? AND status='queued'""", [(CANCELLED, timestamp, rid) for rid in current])
    if has_batches(db):
        for batch_id, in db.execute("SELECT id FROM interface_batches WHERE status IN ('running','queued')").fetchall():
            finish_if_settled(db, batch_id)
    return not waiting(db)


def batch_label(status, counts):
    # Older versions marked fully skipped batches completed.
    if status == "completed" and counts["skipped"]:
        status = outcome(counts)
    return status.replace("_", " ").capitalize()


def breakdown(counts):
    return " · ".join(f"{counts[key]} {key}" for key in
                      ("completed", "running", "queued", "skipped", "failed", "interrupted",
                       "cancelled", "held", "missing") if counts[key])


def elapsed(start, finish):
    try:
        end = datetime.fromisoformat(finish) if finish else datetime.now(timezone.utc)
        seconds = max(0, int((end - datetime.fromisoformat(start)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return ""
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return (f"{hours}h " if hours else "") + f"{minutes}m {seconds:02d}s"


def models(row):
    config = json.loads(row["settings_json"] or "{}")
    kind = row["job_type"].split("_")[0]
    values = []
    if kind == "video" and config.get("video_stages"):
        for stage in config.get("pending", config["video_stages"]):
            values.append(stage.capitalize() + " · " + str(config.get(video_options.MODELS[stage], "")))
    elif kind in ("audio", "video"):
        if kind == "audio":
            config = dict(config, whisper_model=config.get("audio_whisper") or config.get("whisper_model"),
                          summary_model=config.get("audio_summary") or config.get("summary_model"))
        for key, name in [("vision_model", "Frames"), ("whisper_model", "Transcript"), ("summary_model", "Summary")]:
            if config.get(key) and (key != "vision_model" or kind == "video"):
                values.append(name + " · " + str(config[key]))
    if not values and row["model_id"]:
        values.append("Model · " + row["model_id"])
    if kind in ("pdf", "document") and config.get("document_mode") in document_analysis.MODES:
        values.append("Mode · " + document_analysis.MODES[config["document_mode"]])
    if "resume_document" in config:
        values.append(checkpoints.provenance(config))
    server = config.get("local_ai")
    if isinstance(server, dict):
        values.append(f"AI server · {server.get('provider')} · port {server.get('port')}")
    limits = config.get("response_limits")
    if limits and limits.get("token_mode") == "auto":
        values.append("Token limits · Automatic")
    elif limits:
        values.append(f"Token limits · Text {limits['text_tokens']:,} · Vision {limits['vision_tokens']:,}")
    if limits and "reasoning" in limits:
        values.append("Reasoning · " + ("Off" if limits["reasoning"] == "off" else "Model default"))
    if limits and "context_mode" in limits:
        window = "Automatic" if limits["context_mode"] == "auto" else f"Manual · {limits['context_tokens']:,} tokens"
        values.append("Context window · " + window)
    budget = config.get("last_budget")
    if budget:
        values.append(f"Last {budget['kind']} request · {budget['limit']:,} token limit · "
                      f"{budget['context']:,} context")
    return "<br>".join(map(escape, values))


def progress(done, total, issues=0):
    if not total:
        return "<p>No files queued for this batch.</p>"
    extra = f" · {issues} unsuccessful or cancelled" if issues else ""
    return (f'<p>{done} of {total} {"file" if total == 1 else "files"} completed{extra}</p>'
            f'<progress aria-label="Files completed" value="{done}" max="{total}"></progress>')


def advice(error):
    text = (error or "").lower()
    if "reasoning" in text or "empty model response" in text:
        return "Check Reasoning in Processing defaults or try a different model before retrying."
    if "response cut off" in text:
        return "Save new limits before retrying. The retry will use the current archive settings."
    if "changed" in text or "hash" in text:
        return "Check the original against its registered copy before retrying."
    if any(word in text for word in ("missing", "unavailable", "not found", "no such file")):
        return "Check the source path and reconnect any external drive before retrying."
    if any(word in text for word in ("connection", "timed out", "model", "http error")):
        return "Check the local AI server and selected model in Settings before retrying."
    return "Review the item and its processing settings before starting another run."


def retry_form(row):
    kind = row["job_type"]
    media = kind.split("_")[0]
    config = json.loads(row["settings_json"] or "{}")
    if media == "pdf" and (row["error_text"] in (pdf_fallback.EMPTY, pdf_fallback.HELD)
                           or config.get("pdf_fallback") in ("vision", "retry")):
        return f'<a href="/?id={row["file_id"]}">Review PDF processing options</a>'
    params = {"file_id": row["file_id"]}
    multiple = []
    if kind == "custom_extraction":
        route = "custom-extraction"
        params.update(model=row["model_id"], prompt=config.get("prompt"))
        if config.get("media") == "video":
            params["choose_sources"] = 1
            multiple = [("video_source", k) for k in config["outputs"]]
    elif kind in LABELS and kind.endswith(("_interface", "_reanalysis")):
        repeat = kind.endswith("_reanalysis")
        route = ("reanalyze-" if repeat else "process-") + media
        if media in ("audio", "video"):
            if repeat:
                route = "reanalyze-media"
                params["kind"] = media
            if media == "video":
                params["video_options"] = 1
                for stage in config.get("video_stages", video_options.DEFAULT):
                    multiple.append(("video_stage", stage))
                    key = {"frames":"vision","transcript":"whisper","summary":"summary","custom":"custom_model"}[stage]
                    params[key] = config.get(video_options.MODELS[stage])
                    if stage == "frames":
                        params["interval"] = config.get("frame_interval")
                    if stage == "custom":
                        params["video_prompt"] = config.get("video_prompt")
            else:
                params.update(whisper=config.get("audio_whisper") or config.get("whisper_model"),
                              summary=config.get("audio_summary") or config.get("summary_model"))
        else:
            if media in ("pdf", "document"):
                params["document_mode"] = config.get("document_mode", "quick")
            params["pdf_model_single" if route == "process-pdf" else "model"] = row["model_id"]
    else:
        return ""
    if not all(params.values()):
        return ""
    if kind == "custom_extraction" or "custom" in config.get("video_stages", []):
        params["source_version"] = config.get("source_version", "original")
    fields = "".join(f'<input type="hidden" name="{key}" value="{escape(str(value))}">' for key, value in [*params.items(), *multiple])
    version_note = ""
    if "source_version" in params and (kind != "custom_extraction" or config.get("media") in ("video", "audio")):
        version_note = ("<p>Use edits when available.</p>" if params["source_version"] == "edited"
                        else "<p>Original machine text only.</p>")
    instructions = params.get("prompt") or params.get("video_prompt")
    prompt = f'<p>Prompt · {escape(instructions)}</p>' if instructions else ""
    retry_label = "Reprocess entire document" if kind == "document_interface" else "Retry this file"
    return f"""<details id="retry-{row['id']}"><summary>Review retry</summary>
<p>Start a new run with the settings below and the currently available inputs. The previous job stays in history.</p>
<p>{models(row)}</p>{version_note}{prompt}
<form method="post" action="/{route}">{fields}<button type="submit">{retry_label}</button></form></details>"""


def document_recovery(db, row):
    """Display recovery status without changing the stored job or batch outcome."""
    if (row["job_type"] != "document_interface" or not row["file_id"]
            or row["status"] not in ("failed", "interrupted")):
        return None
    fid = row["file_id"]
    owner = json.loads(row["settings_json"] or "{}").get("resume_document", row["id"])
    info = checkpoints.overview(db, owner, fid)
    result = checkpoints.recovered(db, owner, fid)
    if result:
        return ("recovered", "Summary recovered",
                f'<p>Job {result["id"]} saved the final summary using {escape(result["model_id"])}. '
                f'<a href="/saved-analysis?file_id={fid}&amp;output_id={result["output_id"]}">View saved summary</a></p>')

    if not info:
        return None
    url = f'/document-sections?job={owner}&amp;file_id={fid}'
    model = escape(row["model_id"] or "Unknown model")
    ready = info["ready"] and info["done"] == info["total"]
    error = row["error_text"] or ""
    issue = checkpoints.response_issue(error)
    if row["status"] == "interrupted":
        reason = "Processing was interrupted before the final summary was saved."
    elif not ready:
        reason = "Processing stopped before the final step."
    elif issue:
        reason = issue
    elif "changed" in error.lower() or "checkpoint" in error.lower():
        reason = "The document or saved progress could not be verified. Check the original file before retrying."
    else:
        reason = "The final summary could not be saved. Check the technical details before retrying."
    body = (f'<p><strong>{info["done"]} of {info["total"]} section summaries saved.</strong> {reason}</p>'
            f'<p class="muted">Model · {model}</p>')
    busy = db.execute("SELECT 1 FROM processing_runs WHERE file_id=? AND status IN ('running','queued')",
                      (fid,)).fetchone()
    actions = (f'<a href="{url}">View section summaries</a>'
               f'<a href="{url}&amp;download=1">Download summaries</a>')
    if busy:
        body += '<p>A job for this document is already in progress.</p>'
    elif ready:
        attempts = checkpoints.failed_attempts(db, owner, row) if issue else 0
        if attempts >= 2:
            body += (f'<p class="switch-advice"><strong>{model} failed to finish this summary '
                     f'{attempts} times.</strong> Try another text model with the saved sections.</p>')
        body += ('<p>Retry just the final step using current settings. '
                 'Section analyses remain available after a successful retry.</p>')
        actions += f"""<form method="post" action="/process-document">
<input type="hidden" name="file_id" value="{fid}">
<input type="hidden" name="resume_document" value="{owner}">
<input type="hidden" name="model" value="{model}">
<button type="submit">Retry final summary</button></form>
<a href="{url}&amp;choose=1#choose-model">Choose another model</a>"""
    else:
        body += '<p>Download the saved sections before starting the document again.</p>'
    body += f'<div class="toolbar recovery-actions">{actions}</div>'
    if not busy and not ready:
        body += retry_form(row)
    return "partial", "Analysis partially completed", body


def recovery_details(row, outcome):
    error = escape(row["error_text"] or "No error message recorded.")
    return (outcome[2] + '<details><summary>Technical details</summary>'
            f'<p>{models(row)}</p><p>{escape(row["notes"] or "")}</p>'
            f'<p role="note">{error}</p></details>')


def checkpoint_link(db, row):
    if row["job_type"] not in ("document_interface","pdf_interface","pdf_reanalysis") or not row["file_id"]:
        return ""
    owner = json.loads(row["settings_json"] or "{}").get("resume_document", row["id"])
    info = checkpoints.overview(db, owner, row["file_id"])
    if not info:
        return ""
    title = "View saved sections"
    return (f'<p><a href="/document-sections?job={owner}&amp;file_id={row["file_id"]}">{title}</a>'
            f' · {info["done"]} of {info["total"]} saved</p>')


def section_page(db, owner, file_id, *, choose=False, reasoning_off=False):
    info = checkpoints.overview(db, owner, file_id)
    if not info:
        return None
    filename = db.execute("SELECT filename FROM files WHERE id=?", (file_id,)).fetchone()[0]
    body = f"""<section class="panel"><h1>Saved section summaries</h1>{REMINDER}
<p>{escape(filename)} · Job {owner} · {escape(info['model_id'])}</p>
<p>{info['done']} of {info['total']} sections saved. These are the saved working analyses for this document. Check them against the original.</p>
<p><a href="/?id={file_id}">Open file record</a> · <a href="/processing?tab=failed">Needs attention</a></p>"""
    busy = db.execute("SELECT 1 FROM processing_runs WHERE file_id=? AND status IN ('running','queued')",
                      (file_id,)).fetchone()
    if (info["status"] in ("failed","interrupted") and not busy
            and not checkpoints.recovered(db, owner, file_id)):
        fields = f'<input type="hidden" name="file_id" value="{file_id}"><input type="hidden" name="resume_document" value="{owner}">'
        if info["ready"]:
            reasoning = ""
            if reasoning_off:
                reasoning = (f'<p><label><input type="checkbox" name="model_default" value="1"'
                             f'{" checked" if choose else ""}> Use model default reasoning for this retry only</label>'
                             ' · Select this for models that cannot turn reasoning off.</p>')
            body += f"""<h2 id="choose-model">{"Choose another model" if choose else "Retry final synthesis"}</h2>
<p>Reuse the saved summaries with the current processing settings. Choose the same model or a different text model. Section analyses remain available after a successful retry.</p>
<form method="post" action="/process-document">{fields}
<label>Final text model <input class="lm-model-input" data-purpose="text" {"data-choose-model" if choose else ""} name="model" value="{"" if choose else escape(info['model_id'])}" required></label>
{reasoning}
<button type="submit">Retry final synthesis</button></form>"""
        else:
            body += '<p>Final synthesis is unavailable because the first pass did not finish. Use Review retry in Needs attention to process the entire file.</p>'
        body += f"""<details><summary>Discard saved sections…</summary>
<p>This permanently removes the checkpoint for job {owner}. It leaves the original document, index card and saved analyses unchanged.</p>
<form method="post" action="/discard-document-checkpoint">{fields}<button type="submit">Discard checkpoint</button></form></details>"""
    if info["ready"]:
        material = db.execute("SELECT summary FROM document_checkpoints WHERE run_id=? AND part=0",
                              (owner,)).fetchone()[0]
        body += (f'<details><summary>Exact input for final synthesis</summary>'
                 f'<pre style="white-space:pre-wrap;overflow-wrap:anywhere">{escape(material)}</pre></details>')
    steps = db.execute("""SELECT part,summary FROM document_checkpoints WHERE run_id=?
                          AND part<0 ORDER BY part DESC""", (owner,)).fetchall()
    def render_parts(rows):
        return "\n\n".join(f'<span id="section-{row["part"]}">{escape(row["summary"])}</span>'
                            for row in rows)

    combined = "\n\n".join(row["summary"] for row in steps)
    if combined:
        body += (f'<details><summary>Intermediate synthesis steps</summary>'
                 f'<pre style="white-space:pre-wrap;overflow-wrap:anywhere">{render_parts(steps)}</pre></details>')
    sections = db.execute("""SELECT part,summary FROM document_checkpoints
                             WHERE run_id=? AND part>0 ORDER BY part""", (owner,)).fetchall()
    text = "\n\n".join(row["summary"] for row in sections)
    body += f"""<p><a href="/document-sections?job={owner}&amp;file_id={file_id}&amp;download=1">Download summaries (.txt)</a></p>
<pre style="white-space:pre-wrap;overflow-wrap:anywhere;font:inherit">{render_parts(sections)}</pre></section>"""
    if combined:
        text += "\n\nIntermediate synthesis steps\n\n" + combined
    return body, f"{filename}\nJob {owner} · {info['model_id']} · Working summaries\n\n{text}\n"


def dashboard(db, args, controls, format_time):
    tab = args.get("tab", ["active"])[0]
    if tab not in GROUPS:
        tab = "active"
    try:
        page = max(1, int(args.get("page", ["1"])[0]))
    except ValueError:
        page = 1
    db.execute("BEGIN")
    counts = dict(db.execute("""SELECT status,count(*) FROM processing_runs
                               WHERE job_type!='registration' GROUP BY status"""))
    totals = {key: sum(counts.get(st, 0) for st in statuses) for key, (_, statuses) in GROUPS.items()}
    statuses = GROUPS[tab][1]
    pages = max(1, (totals[tab] + 99) // 100)
    page = min(page, pages)
    batch = "(SELECT batch_id FROM interface_batch_items WHERE run_id=p.id LIMIT 1)" if has_batches(db) else "NULL"
    order = "(p.status='running') DESC," + priority_order(db) if tab == "active" else "p.id DESC"
    rows = db.execute(f"""SELECT p.*, f.filename, {batch} AS batch_id FROM processing_runs p
                         LEFT JOIN files f ON f.id=p.file_id WHERE p.job_type!='registration'
                         AND p.status IN ({','.join('?' for _ in statuses)})
                         ORDER BY {order} LIMIT 100 OFFSET ?""", (*statuses, (page - 1)*100)).fetchall()
    links = "".join(f'<a href="/processing?tab={key}"' + (' aria-current="page"' if key == tab else '') +
                    f'>{title} ({totals[key]})</a>' for key, (title, _) in GROUPS.items())
    queued = counts.get("queued", 0)
    cancel_link = f'<a class="cancel-link" href="/review-queue">Cancel all waiting jobs ({queued})…</a>' if queued else ""
    body = f"""<div class="jobs-top"><h1>Processing</h1><a href="/batches">View batches</a>
<a href="/processing?tab={tab}&amp;page={page}">Refresh status</a></div>
{controls}<div class="job-tabs" role="navigation" aria-label="Processing status">{links}{cancel_link}</div>"""
    displayed = set()
    queue_number = max(0, (page-1)*100 - counts.get("running", 0))
    if not rows:
        body += '<p class="panel">No jobs in this view.</p>'
    for row in rows:
        status = row["status"]
        running = status == "running"
        title = state(status, row["notes"])
        recovery = document_recovery(db, row) if tab == "failed" else None
        style = status
        if recovery:
            style, title = recovery[:2]
        if status == "queued":
            queue_number += 1
            title = f"Waiting · {queue_number} of {queued}"
        filename = escape(row["filename"] or "Unavailable file")
        if row["file_id"]:
            filename = f'<a href="/?id={row["file_id"]}">{filename}</a>'
        bid = row["batch_id"]
        link = f' · <a href="/batch-status?id={bid}">Batch {bid}</a>' if bid else ""
        body += f"""<article class="panel job {style}" id="job-{row['id']}">
<strong class="job-state">{"Currently processing" if running else title}</strong>
<span class="muted">{escape(label(row["job_type"]))} · Job {row["id"]}{link}</span>
<h2>{filename}</h2>"""
        if status == "queued":
            body += '<div class="toolbar" style="margin-top:.6rem">'
            if queue_number > 1:
                body += f"""<form method="post" action="/move-to-top">
<input type="hidden" name="run_id" value="{row['id']}">
<button type="submit" aria-label="Move job {row['id']} to top of queue">Move to top</button></form>"""
            body += f'<a href="/review-queue?scope=job-{row["id"]}">Cancel this waiting job…</a></div>'
        if not recovery and row["notes"] and row["notes"] != CANCELLED:
            body += f'<p class="job-stage">{escape(row["notes"])}</p>'
        times = []
        for key, prefix in [("started_utc", "Started"), ("finished_utc", "Finished")]:
            if row[key]:
                times.append(prefix + " " + escape(format_time(row[key])))
        if running or row["finished_utc"]:
            duration = elapsed(row["started_utc"], row["finished_utc"])
            if duration:
                times.append(("Elapsed " if running else "Duration ") + duration)
        if times:
            body += '<p class="muted">' + ' · '.join(times) + '</p>'
        if recovery:
            body += recovery_details(row, recovery) + "</article>"
            continue
        model = models(row)
        if model:
            body += f'<p class="muted">{model}</p>'
        body += checkpoint_link(db, row)
        if bid and tab == "active" and bid not in displayed:
            displayed.add(bid)
            counts = batch_counts(db, bid)
            body += progress(counts["completed"], sum(counts.values()) - counts["skipped"])
            body += f'<p>{breakdown(counts)}</p>'
            if counts["queued"]:
                body += f'<a href="/review-queue?scope=batch-{bid}">Cancel waiting jobs in batch {bid}…</a>'
        if tab == "failed":
            if row["error_text"]:
                body += f'<p role="note">{escape(row["error_text"])}</p>'
            if "response limit" in (row["error_text"] or "").lower():
                body += '<p><a href="/settings#response-limits">Adjust response limits</a></p>'
            if row["notes"] != CANCELLED:
                body += f'<p>{advice(row["error_text"])}</p>'
            body += retry_form(row)
        body += "</article>"
    if pages > 1:
        if page > 1:
            body += f'<a href="/processing?tab={tab}&amp;page={page-1}">Previous</a> '
        body += f' Page {page} of {pages} '
        if page < pages:
            body += f'<a href="/processing?tab={tab}&amp;page={page+1}">Next</a>'
    return body, bool(totals["active"] and tab == "active")


def live(body, active):
    return f"""<div class="jobs">
<div id="job-view" data-active="{int(active)}">{body}</div>
<p class="muted" id="refresh-status" role="status">{"Updates every five seconds." if active else ""}</p>
</div>""" + """
<script>
(() => {
  const status = document.getElementById('refresh-status');
  let view = document.getElementById('job-view');
  async function refresh() {
    if (view.dataset.active !== '1') return;
    try {
      if (document.hidden || view.contains(document.activeElement) || view.querySelector('details[open]') || window.getSelection().toString()) return;
      const response = await fetch(location.href, {cache:'no-store'});
      if (!response.ok) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const next = doc.getElementById('job-view');
      const session = el => el.querySelector('[name=archive_token]')?.value;
      if (!next || session(next) !== session(view)) {
        status.textContent = 'Archive session changed. Reload to view current jobs.';
        view.dataset.active = '0';
        return;
      }
      if (view.contains(document.activeElement) || view.querySelector('details[open]') || window.getSelection().toString()) return;
      const anchor = [...view.querySelectorAll('article')].find(el => el.getBoundingClientRect().bottom > 0);
      const top = anchor?.getBoundingClientRect().top;
      const y = window.scrollY;
      view.replaceWith(next);
      view = next;
      const match = anchor && document.getElementById(anchor.id);
      if (y && match) window.scrollBy(0, match.getBoundingClientRect().top - top);
      else window.scrollTo(0, y);
      status.textContent = view.dataset.active === '1' ? 'Updates every five seconds.' : 'Processing finished. Check completed jobs and items needing attention.';
    } catch {
      status.textContent = 'Unable to refresh. Showing the last known status. Retrying…';
    } finally {
      if (view.dataset.active === '1') setTimeout(refresh, 5000);
    }
  }
  if (view.dataset.active === '1') setTimeout(refresh, 5000);
})();
</script>"""
