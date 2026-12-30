"""Video stage choices shared by the item form, mixed batches and retries."""
from html import escape
import json
import custom_extraction

KINDS = {"frames": "video_frame_analysis", "transcript": "video_transcript",
         "summary": "video_summary", "custom": "custom_extraction"}
DEFAULT_INTERVAL = 10
DEFAULT = ["frames", "transcript", "summary"]
MODELS = {"frames": "vision_model", "transcript": "whisper_model",
          "summary": "summary_model", "custom": "custom_model"}


def parse(data):
    selected = data.get("video_stage", []) if "video_options" in data else DEFAULT
    if not selected or not set(selected) <= KINDS.keys():
        raise ValueError("Choose at least one video processing option.")
    return [stage for stage in KINDS if stage in selected]


def available(db, fid):
    return {kind: oid for kind, oid in db.execute(
        """SELECT analysis_kind, max(id) FROM analysis_outputs WHERE file_id=?
           AND analysis_kind IN ('video_frame_analysis','video_transcript','video_summary')
           AND trim(response_text)!='' GROUP BY analysis_kind""", (fid,))}


def plan(db, fid, settings, fresh=False):
    requested = settings.get("video_stages", DEFAULT)
    saved = {} if fresh else available(db, fid)
    sources = [key for key in ("frames", "transcript") if key in requested]
    if not sources:
        sources = [key for key in ("frames", "transcript") if KINDS[key] in saved]
    if not sources:
        raise ValueError("No saved video inputs. Choose frame analysis or transcription first.")
    pending = [key for key in sources if KINDS[key] not in saved]
    summary_id = saved.get("video_summary", 0)
    previous_sources = None
    if summary_id:
        previous_sources = db.execute("SELECT prompt FROM analysis_outputs WHERE id=?", (summary_id,)).fetchone()[0]
    different_sources = (previous_sources or "Sources: frames, transcript") != "Sources: " + ", ".join(sources)
    if "summary" in requested and (pending or not summary_id or different_sources or
            any(saved.get(KINDS[key], 0) > summary_id for key in sources)
            or not set(requested).intersection(("frames", "transcript"))):
        pending.append("summary")
    if "custom" in requested:
        pending.append("custom")
    if not pending:
        raise ValueError("Selected stages already saved. Open the item to run a fresh analysis.")
    reused = {KINDS[k]: saved[KINDS[k]] for k in sources if KINDS[k] in saved}
    if "custom" in pending:
        settings = dict(settings, source_edits=custom_extraction.source_edits(
            db, fid, reused, settings.get("source_version", "original")))
    return dict(settings, video_stages=list(requested), video_sources=sources, pending=pending,
                saved_inputs=reused)


def primary(settings):
    stages = settings.get("pending") or settings.get("video_stages") or DEFAULT
    return settings[MODELS[stages[0]]]


# These two worker revisions use the same frame prompt, encoding and checkpoint format.
# Only the response limit and completion checks changed.
LEGACY_WORKER = "21cb0b8c8ae0b8e5cf9eafc0e9b683ac9997ab381da5b9f3bdcea10c3594ab4b"
CHECKED_WORKER = "07b133d1a951f87960fd7cc9c3a854d5129d874a7a740ce289aac8e6835abfb0"


def compatible_worker(saved, current):
    return saved == current or (saved == LEGACY_WORKER and current == CHECKED_WORKER)


def remember(db, fid, settings, stamp):
    db.execute("""CREATE TABLE IF NOT EXISTS video_interface_configs(
        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        settings_json TEXT NOT NULL, created_utc TEXT NOT NULL)""")
    row = db.execute("SELECT settings_json FROM video_interface_configs WHERE file_id=?", (fid,)).fetchone()
    previous = json.loads(row[0]) if row else {}
    if "frames" in settings["pending"] and db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='video_frame_checkpoints'").fetchone():
        checkpoint = db.execute("SELECT 1 FROM video_frame_checkpoints WHERE file_id=? LIMIT 1", (fid,)).fetchone()
        keys = ("source_sha256", "vision_model", "frame_interval")
        if checkpoint and (any(previous.get(k) != settings.get(k) for k in keys)
                           or not compatible_worker(previous.get("frame_worker_sha256"), settings["frame_worker_sha256"])):
            raise ValueError("Use the original frame interval and vision model to resume the saved checkpoints.")
    for stage in settings["pending"]:
        previous[MODELS[stage]] = settings[MODELS[stage]]
    if "frames" in settings["pending"]:
        for key in ("source_sha256", "frame_interval", "frame_worker_sha256"):
            previous[key] = settings[key]
    db.execute("""INSERT INTO video_interface_configs VALUES(?,?,?) ON CONFLICT(file_id)
                  DO UPDATE SET settings_json=excluded.settings_json""", (fid, json.dumps(previous), stamp))


def workloads(db, ids):
    """Duration and reusable frame results, including videos without duration metadata."""
    rows = db.execute("""SELECT v.duration_seconds, EXISTS(
                     SELECT 1 FROM analysis_outputs a WHERE a.file_id=f.id
                     AND a.analysis_kind='video_frame_analysis' AND trim(a.response_text)!='')
                     FROM files f LEFT JOIN video_details v ON v.file_id=f.id
                     WHERE f.media_type='video' AND f.id IN (SELECT value FROM json_each(?))""", (json.dumps(list(ids)),))
    return [(duration, bool(saved)) for duration, saved in rows]


def controls(defaults, saved=(), batch=False, workload=()):
    labels = {"frames":"Analyze video frames", "transcript":"Transcribe audio",
              "summary":"Generate summary of highlights", "custom":"Custom extraction"}
    fields = {"frames":"vision", "transcript":"whisper", "summary":"summary", "custom":"custom_model"}
    result = ['<fieldset class="video-options"><legend>Video processing options</legend>',
              '<input type="hidden" name="video_options" value="1">',
              '<p>Saved stages are reused. Summaries and custom prompts use the selected sources. '
              'Leave both sources unchecked to use all available saved inputs.</p>']
    for key, title in labels.items():
        model = MODELS[key]
        field = model if batch else fields[key]
        badge = ' · saved' if KINDS[key] in saved and key != "custom" else ''
        checked = ' checked' if key in DEFAULT else ''
        result.append(f'<div><label><input type="checkbox" name="video_stage" value="{key}"{checked}> '
                      f'<strong>{title}</strong>{badge}</label><div data-stage="{key}">')
        if key == "frames":
            name = "frame_interval" if batch else "interval"
            details = escape(json.dumps(workload))
            result.append(f'<aside class="video-cost" data-workload="{details}">'
                          '<strong aria-live="polite">Video frame analysis can take hours.</strong>'
                          '<p>Each new frame needs a vision model pass. Long videos can take hours, especially '
                          'when generating a summary. A longer interval reduces work but can miss brief events. '
                          'For speech alone, select only Transcribe audio.</p></aside>')
            result.append(f'<label>Sample one frame every <input type="number" step="any" min="0.1" name="{name}" value="{escape(str(defaults["frame_interval"]))}" required> seconds</label>')
        purpose = "vision" if key == "frames" else "text"
        picker = '' if key == "transcript" else f'class="lm-model-input" data-purpose="{purpose}"'
        result.append(f'<label>Model <input {picker} name="{field}" value="{escape(defaults[model])}" required maxlength="200"></label>')
        if key == "custom":
            result.append(custom_extraction.version_control("video"))
            result.append('<label>Extraction instructions<textarea name="video_prompt" maxlength="4000" rows="4" required></textarea></label>')
        result.append('</div></div>')
    if saved and not batch:
        result.append('<p><label><input type="checkbox" name="fresh" value="1"> Run selected stages again and save separate results</label></p>')
    result.append('</fieldset>')
    return ''.join(result)
