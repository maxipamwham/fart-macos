# Running the source preview

## macOS compatibility targets

Use the [development setup](../README.md#development-setup) to run the local server. The core archive targets macOS 13 or newer. Apple silicon local AI targets macOS 14 or newer. Testing on the minimum versions is incomplete.

## Development launcher and compatibility

From the checkout, run `.venv/bin/python -B app/build_launcher.py` with Xcode command line tools installed. The development launcher records local interpreter and checkout paths. Keep it on the development machine. Stop other local instances before opening the launcher. Verify the archive banner before registering files.

## Ventura media and OCR trial

The [media recipe](../app/media-runtime.yml) describes dependencies for OCR. FFmpeg and FFprobe are optional external tools. Verify tool availability in Settings. Use a disposable archive to test registration, source viewing, backup, and reopening before using real documents. Download models only after checking their source and terms.

## Packaging scope

Historical build helpers depend on separately staged runtimes and private trial packages. The notice preview requires a reviewed inventory and notices archive. These inputs are excluded from this source preview. It is intended for running and testing the application from source. Existing installer packages require separate matching materials.
