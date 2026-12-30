# Build 29 credits and third-party notices

## Project materials

The project creator confirms that the original video workers and all six Python modules in `app/backend/inbox_registration_sources.zip` were developed for this project. They are covered by the project’s [AGPL-3.0-only license](LICENSE). The registration bundle contains project source code.

The guide, fictional archive screenshots, Quill illustrations, logo and icon were created for this project with AI assistance. See [Quill’s origin story](docs/Quill_Provenance.txt) for the artwork history and reference credit.

## Separately obtained software

This source snapshot includes dependency specifications and build scripts. The software listed below is obtained separately. Links lead to upstream projects or package sources. License labels describe the named components. Their dependencies and optional features can have additional terms.

| Component | Purpose | Upstream license |
| --- | --- | --- |
| [CPython 3.13](https://www.python.org/downloads/) | Runtime | PSF License Version 2 and included notices |
| [SQLite](https://sqlite.org/copyright.html) | Archive database via Python | Public domain |
| [Pillow 13.0.0](https://pypi.org/project/pillow/13.0.0/) | Images | MIT-CMU |
| [PyMuPDF 1.28.2](https://pypi.org/project/PyMuPDF/1.28.2/) and [MuPDF 1.28.2](https://mupdf.com/) | PDF processing | GNU AGPL v3 option from [Artifex](https://artifex.com/licensing/) |
| [striprtf 0.0.35](https://pypi.org/project/striprtf/0.0.35/) | Rich text | BSD-3-Clause |
| [MLX Whisper 0.4.3](https://pypi.org/project/mlx-whisper/0.4.3/) | Optional speech transcription | MIT |
| [llama.cpp b13269](https://github.com/ggml-org/llama.cpp/releases/tag/b13269) | Optional local inference | MIT |
| [OCRmyPDF 17.15.1](https://github.com/ocrmypdf/OCRmyPDF) | Scanned PDFs | MPL-2.0 |
| [Tesseract 5.5.5](https://github.com/tesseract-ocr/tesseract) | OCR | Apache-2.0 |
| [pypdfium2 5.13.0](https://github.com/pypdfium2-team/pypdfium2) | OCR rendering | Apache-2.0 or BSD-3-Clause for the bindings. PDFium has separate notices. |
| [LZO 2.10](https://www.oberhumer.com/opensource/lzo/) | Indirect OCR dependency in the conda-forge recipe | GPL-2.0-or-later per package metadata |
| [FFmpeg and FFprobe](https://ffmpeg.org/download.html) | Optional user-selected media tools | [Terms depend on build configuration](https://ffmpeg.org/legal.html) |

The project uses the open-source AGPL option for PyMuPDF and MuPDF. This snapshot contains no copies or patches of either library. Apple frameworks and developer tools are supplied by Apple under their respective terms. Model weights are separate downloads governed by each model’s terms.

See [core requirements](requirements-core.txt), [optional speech requirements](requirements.txt), the [OCR recipe](app/media-runtime.yml) and [build inputs](app/locks). Anyone distributing a built application should review the actual packaged components and provide the applicable licenses, notices and source materials.
