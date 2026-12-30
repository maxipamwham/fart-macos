# F.A.R.T. technical reference

Source preview · macOS

[User guide](FART_User_Guide.html) · [Setup notes](installer_and_setup.md)

## Launch and shutdown

The commands below start the development server from the repository root after following the [README](../README.md).

```sh
.venv/bin/python -B app/server.py
```

Open [the local interface](http://127.0.0.1:8766/). Confirm the database banner before registering files. A normal start reads the most recent archive from preferences. An explicit absolute path in the FART_DATABASE environment variable takes precedence. Unset the override when returning to normal launch. No special handoff is needed to recover waiting work on a normal restart.

Before shutdown check for an active workspace ZIP export. Pause after the current job and wait until nothing is running. Use Control-C in the server terminal. Relaunch with the same archive and verify the queue before resuming. A restart invalidates forms in old tabs. Refresh them before submitting.

## Runtime and data locations

| Component | Responsibility |
| --- | --- |
| app/server.py | Local HTTP interface at 127.0.0.1 port 8766, form session checks, worker dispatch and recovery. The fixed /help route serves the self-contained guide even before database setup. |
| docs/FART_User_Guide.html | Required runtime asset for Help. Opens directly without the server. No external scripts, fonts or styles. |
| app/backend/archive_settings.py | Validation, exclusive archive creation, backup, per-archive Inbox selection and session identity. |
| db/schema_audio_v1.sql | Base schema used by archive creation. Review archive_settings.write_archive and document enablement when validating an upgrade. |
| app/backend/unified_inbox.py and registration.py | Folder scans, metadata and SHA-256 registration. Preserve inbox_registration_sources.zip in the backend directory. |
| app/backend/archive_items.py | Temporary original and OCR views, search, membership identity and reconnection. |
| app/backend/processing_gate.py, mixed_processing.py and processing_view.py | Serial scheduling, pause, batch membership, progress, cancellation and priority. |
| app/backend/custom_extraction.py and video_options.py | Prompt library, saved input versions, stage selection and reuse. |
| app/backend/workspace_history.py | Workspace history records and verification. |

Preferences live in `~/Library/Application Support/FART/archives.json`. The current suggested database directory is `~/AI Research Archive/Databases`. The default Inbox is `~/AI Research Archive/Inbox`. Existing choices take precedence. Backups, Exports and Workspace History go under the research folder for standard archives. Existing folders beside a database and custom archive locations retain the earlier layout. See [database management](database_management.md).

The schema, Help and backend resources resolve through `app/backend/app_paths.py`. OCR and reanalysis files use `~/AI Research Archive/Processing/<key>/`. Temporary frames use `~/Library/Caches/FART/<key>/video_frames/`. Keep legacy `test_output` folders containing linked OCR copies. The key is the first 16 hexadecimal digits of SHA-256 over the active database path string. Moving or renaming a database can change this location. Preserve old directories, linked OCR paths, video checkpoints and reanalysis workspaces until references have been checked. A SQLite backup includes database records, not source files or these external directories.

## Storage and recovery model

Settings → View storage report scans the current output folders, legacy shared folders and default sibling folders on demand. Sizes are logical file sizes. OCR counts include distinct paths from derivatives and OCR jobs for the open database only. Other databases, custom destinations and older path keys may hold further references.

New frame extractions use private temporary folders. After normal completion or handled failure the JPEGs are discarded. On retry, the worker regenerates them and checks their hashes against SQLite checkpoints. Fresh media runs keep their temporary analysis database on failure. After a successful commit, the worker compares the published rows with its temporary results before removing the new scratch database and empty run folder. Unexpected files prevent that cleanup. No historical folders are purged.

- The files table holds paths and checksums. Derivatives relate OCR copies to originals. A search or workspace membership can resolve a copy back to its original.
- Cards, archive item reviews, analysis outputs and editable copies have separate lifecycles. Keep original model outputs when editing or reprocessing. See [review status](item_review_and_timestamps.md), [saved analyses](saved_analyses.md) and [editing](analysis_edit_and_export.md).
- Processing runs hold job state and settings. Interface batches and batch items map jobs and skipped selections. The queue_priority table is created on first promotion. The extraction_prompts table is created when saving a prompt. Both belong to the selected archive.
- A restart restores waiting jobs paused and marks previously running jobs interrupted. Review failed or interrupted work before retrying. See [queue controls](processing_pause.md).
- Workspace files link records. A ZIP is a portable research copy. A preserved deletion creates a readable history. Neither restores an entire archive. See [workspace controls](workspace_picker.md).

## Dependencies and diagnostics

With an archive open, Settings → Processing setup shows free space for the database and processing output. If the output folder does not exist, the check uses its nearest existing parent. Refresh Settings to update the figures. The component check looks for executables and Python modules. Choose **Check LM Studio** to request the local model list and see how many are loaded. This does not run inference.

Use the configured Python environment. Key components include SQLite, PyMuPDF for PDFs, Pillow for images, striprtf for RTF, macOS textutil for legacy DOC, FFmpeg and FFprobe for media, OCRmyPDF for OCR and mlx_whisper for speech. Keep the packaged registration archive and the original video worker modules during cleanup. Test on a clean Mac before treating this list as a distribution manifest.

The per-archive connection is saved in archives.json. Built-in llama.cpp runs on demand on loopback port 18080 by default with an ephemeral API key, one slot and a 16,384-token context. It exits on unload, provider or archive switch, or orderly application shutdown. External providers use /v1/models except for LM Studio, which uses /api/v1/models. Chat and discovery bypass HTTP proxies and reject redirects. Text and vision inference use the local chat completions endpoint. Verify that required model weights are available before offline processing. Settings → Processing defaults stores text, vision, MLX Whisper and sampling preferences in archives.json keyed by archive path. Saved item choices take precedence. Each submitted job retains its own settings. The built-in defaults are ministral-3-14b-instruct-2512 for text, qwen2.5-vl-7b-instruct for vision and mlx-community/whisper-large-v3-mlx for speech. New video runs default to ten seconds per sample. Saved settings can differ. See [model choices](reanalysis_and_model_selection.md).

For a failed registration check the [Inbox workflow](inbox_folder_selection.md). For a failed job capture its ID, stage, source type, model and exact error. Avoid sharing prompts, private source paths and transcripts in diagnostics.

### Model completion checks

Archive submissions snapshot text and vision limits in the job’s settings_json under response_limits. Each batch shares one pair. Changing a default affects subsequent submissions, including retries. Both default to 2,048 tokens per request, including reasoning where applicable. The response limit overrides the shorter standalone worker budgets. Concise prompts still target short summaries.

model_responses.py checks finish_reason before reading content. Length stops, filtered answers, tool calls and empty results fail the job. For older providers without a finish reason, completion_tokens at or above the requested limit also signals truncation. No guessing from punctuation or automatic repeat requests. Only the affected response is discarded. Existing history is not rescanned.

## Verification

Run from the development directory with permission to bind loopback test servers.

```sh
.venv/bin/python -B -Walways::ResourceWarning -m unittest discover -s tests
```

Automated tests use temporary archives and simulated model responses for many workflows. They cannot establish model quality, actual hardware throughput or clean-machine readiness.
