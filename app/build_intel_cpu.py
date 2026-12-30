"""Compile and stage the Intel CPU engine from its pinned source archive."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import tarfile

SOURCE_HASH = "0da32fdfc51202ce86b6d6fdf26ae02289b19306f078e237780cc26c67716dd4"


def verify(path, expected):
    with path.open("rb") as reader:
        if hashlib.file_digest(reader, "sha256").hexdigest() != expected:
            raise ValueError(f"Unexpected build input: {path}")


def compile_cpu(work):
    archive = work / "source.tar.gz"
    verify(archive, SOURCE_HASH)
    (work / "src").mkdir()
    with tarfile.open(archive) as source:
        source.extractall(work / "src", filter="data")
    source_dir, = (work / "src").iterdir()
    source_dir.rename(work / "source")
    flags = """-DCMAKE_OSX_ARCHITECTURES=x86_64 -DCMAKE_OSX_DEPLOYMENT_TARGET=11.0
        -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF
        -DGGML_METAL=OFF -DGGML_OPENMP=OFF -DGGML_BLAS=OFF -DGGML_ACCELERATE=OFF
        -DGGML_AVX=OFF -DGGML_AVX2=OFF -DGGML_BMI2=OFF -DGGML_F16C=OFF -DGGML_FMA=OFF
        -DGGML_SSE42=ON -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF -DLLAMA_BUILD_APP=OFF
        -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_OPENSSL=OFF
        -DLLAMA_BUILD_NUMBER=13269 -DLLAMA_BUILD_COMMIT=467be7e23 -DLLAMA_SUBPROCESS=OFF
        -DGGML_CCACHE=OFF""".split()
    # Map __FILE__ strings and compiler debug paths before they reach the binary.
    prefix_map = f"-ffile-prefix-map={work.resolve()}=."
    flags.extend([f"-DCMAKE_C_FLAGS={prefix_map}", f"-DCMAKE_CXX_FLAGS={prefix_map}"])
    subprocess.run(["cmake", "-S", work / "source", "-B", work / "out", "-G", "Ninja",
                    "-DCMAKE_CXX_FLAGS_RELEASE=-O1 -DNDEBUG", *flags], check=True)
    subprocess.run(["cmake", "--build", work / "out", "--target", "llama-server", "--parallel", "6"], check=True)


def stage_engine(work, engine):
    engine.mkdir()
    binary = engine / "llama-server"
    shutil.copy2(work / "out/bin/llama-server", binary)
    shutil.copy2(work / "source/LICENSE", engine / "LICENSE")
    shutil.copytree(work / "source/licenses", engine / "licenses")
    subprocess.run(["xcrun", "lipo", binary, "-verify_arch", "x86_64"], check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", binary], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    compile_cpu(parser.parse_args().work.resolve(strict=True))
