# Recent items, model selection, and reanalysis

Recently Added starts with the 47 most recently registered originals, excluding derivatives. Filters apply within that group. The default order is newest registration first, with registration dates shown in local time. Choosing Processed sorts matches by their latest processing time. Use Archive to include older originals.

## Model Manager

Open **Settings → Open Model Manager**. **Installed** lists completed downloads from Recommended and Browse Hugging Face, GGUF files previously selected through Settings, and single-file GGUF models found under the standard LM Studio model folders. The app uses existing files in place. Confirm the matching projector before using vision. The app does not scan your entire Mac.

**Use for this archive** switches the current archive to built-in llama.cpp. **Load** starts it immediately. **Unload** releases memory without deleting files. For an unlisted model, use the link to choose its GGUF and optional projector in Settings, then save the connection.

**Recommended** offers Qwen 2.5 VL 7B for vision and text and [Qwen 2.5 1.5B Instruct](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF) for lightweight text work. Memory estimates are approximate. Review the destination and storage before starting a download. Progress and cancellation are available on all three tabs. The app verifies size and SHA-256 before installing. Cancellation removes temporary files and a retry starts from the beginning.

**Browse Hugging Face** searches public, ungated GGUF repositories when you press Search. Leave the query blank to browse popular listings. Search terms go to Hugging Face, so keep private archive details out of the query. Results cover up to eight pages of six repositories, sorted by download count. Filters apply to each page. Try Next or a more specific search if a page has no matches.

Open **Choose files** to compare quantizations and matching projector options from the same repository. Review the publisher, license and model card before selecting a file. Split models, nested files and files without a usable SHA-256 are excluded. A projector indicates potential vision support. Compatibility and output quality still need testing. The app rechecks the repository revision before starting the download. Installed files include a small local manifest for verification and removal.

**Fits my Mac** estimates the combined sizes of the weights and projector in GiB, multiplies by 1.3 and adds 2 GiB for inference. It reserves the larger of 4 GiB or one quarter of installed memory for macOS and other apps. It does not measure current memory pressure. Close unused models before loading another one. The download size filter and disk space check are separate.

Only verified downloads in the app’s Models directory have removal controls. Switch all archives using a model before removing it. The app checks folder contents and file hashes before asking Finder to move the folder to the Trash. macOS may ask for permission to control Finder. Emptying the Trash is a separate user decision.

## Local AI connections

Built-in llama.cpp uses a single local GGUF file and a matching vision projector. New archives use this option on supported installations. Older archives keep their connection until you change it. Settings are local to the Mac. The suggested [Qwen 2.5 VL 7B model and F16 projector](https://huggingface.co/ggml-org/Qwen2.5-VL-7B-Instruct-GGUF) total 6.04 GB. They are shared across archives under `~/Library/Application Support/FART/Models`. Existing recognized files can be used directly. A download is optional and starts only after confirmation.

Use **Settings → Local AI server** to choose a provider, save it, load the model and check the connection. External servers must run on this Mac and accept unauthenticated OpenAI-compatible requests. External llama.cpp normally uses port 8080, Ollama 11434 and LM Studio 1234. Check external servers for cloud forwarding before sending private material. The archive blocks provider changes during processing. Refresh old tabs after a change.

Use **Refresh available models** once per form to list text and vision models. The built-in engine and LM Studio report loaded status and vision capability. Generic providers may omit both. The manual model field remains available if the endpoint is unavailable. The MLX Whisper identifier is separate. Model selection does not guarantee a model can be loaded or that its output is accurate.

Saved analyses lists recorded outputs, model and timestamp. Open each result separately from the working card. PDF original AI cards, including OCR-derived cards, are also available. Reanalysis of previously analyzed PDF, image, video and audio is explicit and saves new outputs without changing the working card or its review status. Missing or modified sources are rejected. PDF reanalysis uses a linked OCR copy if present and warns about pages without text.

Audio/video reanalysis uses independent files and a temporary checkpoint database under the archive’s own output folder. Results are published only after a complete run. Interrupted or failed reanalyses require a new run rather than resuming; temporary data may use disk space. Review Processing for errors. Machine-generated results require correction.

Tested with disposable databases, real FFmpeg frame extraction, simulated model responses and model-list responses. Verify the selected server and model results on the Mac.

## Video processing options

New video jobs default to one frame every 10 seconds. An hour of footage yields about 360 sampled frames at this interval, compared with 720 at five seconds. The estimate updates with the interval and excludes reusable frame descriptions. Actual runtime also depends on hardware, model speed, checkpoints, transcription and summary work. Wider spacing can miss short events.

The item page and batch preview start with frames, transcription and summary checked. Custom extraction is optional. The same choices apply to all videos in a batch. Standalone audio has independent controls.

- For an interview, leave only **Transcribe audio** checked. For silent footage, leave only **Analyze video frames** checked.
- Enable **Generate summary** or **Custom extraction** to use the selected sources. A custom prompt uses its own model and saves a separate result for each video.
- To work only from saved results, clear both source boxes and select summary or custom extraction. Videos without usable inputs are skipped in a batch. The separate Custom extraction panel can use saved sources even when the original is offline.
- Completing missing stages reuses saved ones. For example, after transcription, choose both sources and summary to add frames and create a combined summary. To recompute a saved source with different settings, select **Run selected stages again** on the item. This produces separate results.

## Batch choices

**Process missing analyses** is the default. **Run fresh analyses** repeats work using the selected settings. **Custom extraction** applies one question to the selected collection, producing a separate result per eligible file. The custom batch uses saved audio and video sources. To generate video inputs in the same run, use the video stage checkboxes under standard processing. See [processing and queue controls](processing_pause.md).

## Custom extraction

Choose **Save prompt to archive** to name the current instructions without submitting a job. Names can contain up to 100 characters. Duplicate names are refused. Save revisions under new names. Use **Choose a saved prompt** in a single-item or batch form to load it. The library is stored in the active database. Select the model separately each time.

Open an archive item and expand **Custom extraction** below the index card. Choose a local model or enter its identifier. Use a vision model for images and a text-capable model for other sources. Enter up to 4,000 characters of instructions and select **Run custom extraction**. For example, “List every date and place mentioned. Include a supporting quote for each and flag uncertain readings.”

- PDFs use the most recent linked OCR PDF when present, otherwise the original text layer. Pages without text are skipped. Run OCR first for scanned documents.
- Text and Word documents use their body text.
- Images use the same resized image as standard image analysis.
- Audio uses the latest saved machine transcript. Video can use either the latest saved transcript, sampled frame descriptions, or both. Only available sources can be selected.

**Use edits when available** is the default for audio and video custom extraction, including video batches. Each selected source uses the edited copy of its latest saved output if one exists. Choose **Original machine text only** to ignore corrections. Freshly generated sources use machine text. This choice applies only to custom extraction. Standard summaries continue to use original machine outputs.

Saved extraction results list the source output numbers and whether each used original or edited text. For edits the job records the save time and a checksum, without keeping an extra transcript copy. A later edit replaces the previous editable text. If a selected edit changes while waiting or processing, review the latest text and retry. An empty edit requires restoring text or explicitly choosing original machine text.

Each source is processed in parts of up to 8,000 characters. Video transcripts and frame descriptions are processed separately. Compare the labeled parts yourself for relationships across them. The model receives the same instructions for every part.

Follow progress under **Processing**. Open **Saved analyses** on the item to read the result, prompt, model, and timestamp. You can edit a copy or download the text. Repeating a prompt creates a separate result. The working card and review status stay unchanged. If a part fails, check Needs attention and retry the extraction. No partial result is published.

## Video verification and timing

Frame analysis checks the full video against its registered SHA-256 before extraction and again before publishing frame descriptions. During processing it checks the file identity, size and modification and metadata timestamps. Even replacing the video with an identical copy can stop a job. Each sampled frame retains its own checksum. Resume verifies the extracted frames and checkpoint settings before reusing any saved responses.

On December 13, 2026, a local benchmark used a synthetic 320-second MP4 padded to 128 MiB, sampled every 10 seconds. It included real FFmpeg extraction, frame checks and SQLite writes with a fixed mock vision response. Across three runs per implementation the median frame-only job fell from 3.142 seconds to 0.153 seconds. Full source hashes fell from 66 to 2. All six runs produced identical frame descriptions. Actual savings depend on source size, sampling, storage and model time. Transcription, summaries and custom extraction retain their separate checks.

## Image-only PDF recovery

Individual and standard batch PDF jobs store the fallback choice and optional vision model in processing_runs.settings_json. A prior empty OCR result can be identified by a held OCR job or an older pending job with the corresponding empty-text error. An OCR tool error, inaccessible original or changed checksum still fails the job. A partial text layer follows normal PDF handling.

The default holds the job for review. Enhanced OCR runs once in a temporary directory. Vision renders one page at a time in memory. Successful recovery stores a pdf_analysis output with the model and source method on the original file. A first result supplies the editable card. Existing cards are preserved. The original empty OCR attempt remains held as a record of why the alternative was needed.
