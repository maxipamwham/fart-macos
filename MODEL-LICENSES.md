# Model licenses and sources

The Build 29 source release contains no model weights. F.A.R.T.’s [AGPL-3.0-only license](LICENSE) covers its own code. Each model, conversion, adapter and projector has its own provenance. The table identifies the files requested by Build 29. License labels reflect earlier publisher declarations where available. Check the exact revision before reuse.

## Recommended downloads

| Task | Publisher and reviewed files | Declared terms |
| --- | --- | --- |
| Text | [Qwen 2.5 1.5B Instruct GGUF](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/tree/91cad51170dc346986eccefdc2dd33a9da36ead9) · Q4_K_M | Apache 2.0, consistent with [Qwen’s original model](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct) |
| Text and vision | [ggml-org Qwen 2.5 VL 7B Instruct GGUF](https://huggingface.co/ggml-org/Qwen2.5-VL-7B-Instruct-GGUF/tree/508edd0afaa66bb9e9f40587acc2184f02daf1f6) · Q4_K_M and the matching F16 projector | Apache 2.0 at repository level, consistent with [Qwen’s original model](https://huggingface.co/Qwen/Qwen2.5-VL-7B-Instruct). No separate projector terms were listed. |
| Document text | [turintech Nemotron 3.5 Bolt E4B Artemis GGUF](https://huggingface.co/turintech/Nemotron-3.5-Bolt-E4B-Artemis-GGUF/tree/05bdadeeeab4678c065cf425ba7368c56f5dd224) · IQ2_M and mmproj-F16.gguf | Unverified. Check the conversion, base model and projector terms separately before use or redistribution. |

The recommended downloader pins these revisions. Compare the filenames, sizes and SHA-256 values in [model_download.py](app/backend/model_download.py) before substituting files. The vision projector is a companion file and cannot run alone.

## Speech and OCR

**Speech.** The reviewed [MLX community Whisper large-v3 conversion](https://huggingface.co/mlx-community/whisper-large-v3-mlx/tree/49e6aa286ad60c14352c404340ded53710378a11) declares MIT. The default speech workflow requests the repository by name, so a future download may differ. [OpenAI’s original Whisper release](https://github.com/openai/whisper#license) covers code and weights under MIT. The [separate Transformers distribution](https://huggingface.co/openai/whisper-large-v3) declares Apache 2.0. Verify conversion provenance before redistributing any weights.

**OCR.** OCR language files are external to Build 29. One source of language files is [Tesseract tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast), distributed under [Apache 2.0](https://github.com/tesseract-ocr/tessdata_fast/blob/main/LICENSE). Check the actual language packs if you install OCR separately.

## Other downloads and redistribution

The Hugging Face browser displays publisher metadata when available. A license label, a file hash or a successful load cannot establish that every file is cleared for redistribution. For imported files, record the publisher, base model, conversion, revision, file hashes and license. Check adapters, projectors and any additional use terms separately. When terms are missing or conflict, resolve them with the publisher before sharing.

For network and storage behavior, see [Privacy](PRIVACY.md). For choosing a model, see [Model Manager](docs/reanalysis_and_model_selection.md).
