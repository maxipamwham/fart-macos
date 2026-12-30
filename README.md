<img src="docs/branding/logo.png" width="680" alt="Quill the Kingfisher, mascot of File Archive Research Tool">

# File Archive Research Tool · F.A.R.T.

**Version 0.2.4 · Build 29**

This source snapshot includes the application and tests. Run it from source using the steps below. Installers, models and third-party runtimes are separate.

Meet **Quill the Kingfisher** 👑🎣, our official mascot.

A local macOS research archive for documents, photographs, audio and video. Register files where they live, organize them into workspaces, and review model-generated cards alongside the source. Check AI output against the original before citing it.

## Guiding principles

> **Research requires curiosity, courage and a willingness to question everything, including the tools we use.**
>
> F.A.R.T. is designed to assist your investigation. The responsibility for determining what is true remains yours.

- **Transparency.** Explain what the software does, what it sends to other services, and where its limitations lie.
- **Provenance.** Preserve original evidence and distinguish it from interpretation.
- **Accountability.** Record which models, prompts, and processes produced each result.
- **Privacy.** Keep research under the researcher’s control.
- **Accessibility.** Make useful research tools available regardless of financial means.
- **Skepticism.** Treat AI-generated conclusions as leads that require verification.

## Human–AI collaboration

F.A.R.T. grew out of a collaboration between the project’s creator and OpenAI’s Codex. The creator directs the project and tests it against real research tasks. Codex has contributed code, tests, documentation and technical reviews. The maintainer makes the final release decisions.

## License

File Archive Research Tool is free software under the [GNU Affero General Public License, version 3 only](LICENSE) (`AGPL-3.0-only`). You may use, study, modify and redistribute it under those terms. It comes without warranty.

The license covers the project’s own code. Third-party components retain their own licenses. See [credits and third-party notices](THIRD_PARTY_NOTICES.md). Using the application does not change the rights in your documents, media or research notes.

## Development setup

The beta targets macOS 13 or later for the core archive on Intel and Apple silicon. Local AI targets macOS 14 or later on Apple silicon. Both minimum versions still need testing on the target systems. See the [compatibility review](docs/installer_and_setup.md#macos-compatibility-targets).

Use Python 3.13 for compatibility testing. For the core archive alone, install `requirements-core.txt` in place of `requirements.txt` below. Development requires SQLite with FTS5, Swift and macOS textutil, and OCRmyPDF for scanned PDFs. Local text and vision analysis use the built-in llama.cpp engine or an optional external provider. Speech transcription uses MLX Whisper. Media metadata, sampled frames and audio decoding use macOS first. For additional formats, select a trusted external FFmpeg installation with FFprobe in Settings → Storage & tools. Neither tool is bundled. Models may require a separate download.

From the repository root, with the external tools installed, use an isolated Python environment.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -B app/server.py
```

Open [Settings](http://127.0.0.1:8766/settings). Check the active database before registering anything. A normal launch can open the last archive used by another checkout on the same Mac. For a new archive, review both paths before creation. Confirmation creates the default Databases and Inbox folders under `~/AI Research Archive`. You can also choose existing folders. Start with a small TXT file and **Register only**.

For Ventura packaging, see the [isolated media runtime and offline acceptance check](docs/installer_and_setup.md#ventura-media-and-ocr-trial).

## Local inference

On Apple silicon with macOS 14 or later, run `.venv/bin/python -B app/stage_llama.py` once to stage the pinned [llama.cpp](https://github.com/ggml-org/llama.cpp) release in `build/llama.cpp`. A previously downloaded release archive can be supplied with `--archive`. The tool verifies the release checksum and refuses to replace an existing installation.

Under **Settings → Local AI server**, select **Built-in llama.cpp**. Open **Model Manager** to select an installed GGUF, review recommendations or browse public Hugging Face models with the **Fits my Mac** filter. LM Studio, external llama.cpp and Ollama remain optional. See the [model guide](docs/reanalysis_and_model_selection.md).

## macOS development launcher

Run `.venv/bin/python -B app/build_launcher.py` to build the [development launcher](docs/installer_and_setup.md#development-launcher-and-compatibility). It uses this checkout and virtual environment. Stop any existing server safely before opening the app.

## Documentation and tests

- Open [the illustrated manual](docs/FART_User_Guide.html) locally in a browser or use [Help](http://127.0.0.1:8766/help) while the server is running.
- Read the [technical reference](docs/Technical_Reference.md) for dependencies, storage and restart recovery.
- Run automated tests from the project root with the server port available for local test listeners.

```sh
.venv/bin/python -B -Walways::ResourceWarning -m unittest discover -s tests
```

## Data boundaries

This repository contains the application, SQL schemas, tests, documentation and the required Inbox registration source bundle. Keep databases, preferences, original research, model files, exports, backups and generated outputs outside version control. Inspect staged changes before committing. Database backups and original file backups are separate responsibilities.

## Project information

- [Build 29 changelog](CHANGELOG.md) and [project credits](AUTHORS.md)
- [Privacy and storage](PRIVACY.md) and [security reporting](SECURITY.md)
- [Model sources and licenses](MODEL-LICENSES.md) and [contributing](CONTRIBUTING.md)
