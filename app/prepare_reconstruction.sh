#!/bin/bash
# Run from the repository root with an empty output location.
set -euo pipefail
work=${1:?Supply a new build directory}
mkdir "$work"
work=$(cd "$work" && pwd -P)
[[ "$work" != *" "* ]] || { echo "Choose a path without spaces" >&2; exit 1; }
export UV_CACHE_DIR="$work/uv-cache" MAMBA_ROOT_PREFIX="$work/mamba"
mkdir "$work"/{arm64,intel}
fetch() { curl -fsSL --retry 3 "$1" -o "$2"; }
fetch https://codeload.github.com/ggml-org/llama.cpp/tar.gz/refs/tags/b13269 "$work/intel/source.tar.gz"
python3 -B app/build_intel_cpu.py "$work/intel"
fetch https://github.com/ggml-org/llama.cpp/releases/download/b13269/llama-b13269-bin-macos-arm64.tar.gz "$work/arm64/engine.tar.gz"
python3 -B app/stage_llama.py --archive "$work/arm64/engine.tar.gz" --destination "$work/arm64/engine"
for label in arm64 intel; do
    cpu=aarch64
    platform=osx-arm64
    if [[ $label == intel ]]; then cpu=x86_64; platform=osx-64; fi
    export UV_PYTHON_INSTALL_DIR="$work/$label/python"
    runtime="cpython-3.13.18-macos-$cpu-none"
    uv python install --no-bin "$runtime"
    uv venv --python "$UV_PYTHON_INSTALL_DIR/$runtime/bin/python3.13" "$work/$label/core"
    uv pip install --python "$work/$label/core/bin/python" --only-binary :all: -r requirements-core.txt
    [[ $label == arm64 ]] || continue
    micromamba create --no-rc --no-pyc -y --platform "$platform" -p "$work/$label/media" \
        --relocate-prefix "/Applications/File Archive Research Tool.app/Contents/Resources/MediaTools" -f "app/locks/media-$label.lock"
done
uv pip install --target "$work/arm64/speech" --python "$work/arm64/core/bin/python" --only-binary :all: -r app/locks/speech.lock
