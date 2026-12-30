# Privacy in File Archive Research Tool

**You can register and search files without downloading an AI model.** Use **Register only** in the Inbox. Before adding sensitive material, open Settings and check the active database, Inbox and local AI server. Different copies of F.A.R.T. on the same Mac account can reopen the same archive.

This statement covers the macOS Build 29 source release. It describes the application’s own behavior. Your browser, operating system, backup service and separately configured model servers have their own settings.

## What the app stores locally

| Action | Information created or used |
| --- | --- |
| Register a file | F.A.R.T. reads the file, calculates a SHA-256 fingerprint and records its path and metadata in SQLite. The original stays where you put it. Paths, filenames and embedded metadata can identify people or locations. |
| Run analysis | Depending on the task, the app may create OCR copies, extracted text, sampled frames, audio derivatives and checkpoints. The database can hold prompts, model identifiers, responses, transcripts, edits, review decisions and notes. |
| Search or review | Archive searches run locally. Search terms and paths in request URLs may remain in browser history or server logs. The interface uses browser session storage to remember list position. |
| Back up or export | Database backups can include private text and analysis. Back up originals separately. A workspace ZIP can include original files, metadata, prompts, notes and both original and edited text. **Workspace ZIPs are unencrypted.** |

**Reanalysis and video frames.** Previous cards and section summaries can remain available after another analysis. By default the database also retains sampled JPEG frames for video analyses. Turning off retention affects future runs. Use the saved analysis to remove existing frames. Earlier backups may still contain them.

## Where to look

The standard starting location is `~/AI Research Archive/`. Check Settings for your actual paths. Existing installations may use an older folder name or another drive.

- `Databases/` holds archives by default. `Inbox/` is the default intake folder. Processing files can remain in `Processing/` or beside a custom database.
- `~/Library/Application Support/FART/archives.json` records preferences such as recent archive paths, Inbox locations and model settings. Managed model files live under `~/Library/Application Support/FART/Models/`.
- Check `~/Library/Caches/FART/`, model-provider caches, your chosen export and backup locations, and any browser downloads separately.

F.A.R.T. does not add a password or encryption layer to the archive. Anyone who can read those files may be able to read the research. Choose storage outside shared or automatically synced folders if you want local-only copies.

## When information moves

**Local analysis.** The archive interface listens on `127.0.0.1:8766`. The built-in llama.cpp engine runs in offline mode. If you choose another local server, it receives the material required for that task, which can include prompts, document text, photos, page images, sampled frames or transcripts. A local endpoint can still log requests or forward them to a cloud service. Check the provider before using confidential data.

**Optional network reader.** If you enable sharing, a separate HTTPS service on port 8768 lets one paired browser search the entire active archive and read paths, cards, analyses and workspace notes. Sharing is broader than the selected workspace. Editing and opening originals stay on the Mac. Use a trusted private network and compare the temporary certificate fingerprint with the one on the Mac. Sharing ends after eight hours, when you stop it, switch archives or quit. Pages already viewed or copied can remain on the other device.

**Internet requests.** Searching the model catalog sends the search terms to Hugging Face. Keep names, case numbers and other private details out of this search box. The model downloader requests repository metadata and selected files. It does not attach archive records. Speech transcription can fetch missing model files automatically. Installing dependencies and staging the optional engine can contact package hosts and GitHub. Hosts may receive your IP address and request details.

**Sharing.** Review exports before sending them. A workspace file index can expose full paths and file fingerprints. Opening external links or sharing a diagnostic report also discloses information outside the app. Build 29 has no built-in usage analytics or automatic crash-report submission.

## Retention and removal

Removing an item from a workspace leaves its archive record, analyses and originals intact. Deleting a workspace can create an export. Removing a model leaves saved analyses intact. Closing the browser does not stop the server.

To retire an archive, finish active jobs, verify any backups you intend to keep and quit the server. Inventory the database, processing copies, exports, synced copies and backups before removing anything. Other archives can refer to the same originals. Deleting one copy does not erase the others.

For a suspected disclosure, follow [Security reporting](SECURITY.md). See also [workspaces and exports](docs/workspace_picker.md) and [model selection](docs/reanalysis_and_model_selection.md).
