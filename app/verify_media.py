"""Offline installer acceptance check. Only model inference is substituted."""
from pathlib import Path
import argparse
import shutil
import wave
import tempfile
from unittest.mock import patch

import pymupdf
import server
from video_controller_original import extract_frames


def scan_fixture(source):
    with pymupdf.open() as text, pymupdf.open() as scan:
        page = text.new_page()
        for i in range(12):
            page.insert_text((55, 80 + 48*i), "Archive verification record 7429", fontsize=22)
        scan.new_page().insert_image(page.rect, stream=page.get_pixmap(dpi=200).tobytes("png"))
        scan.save(source)


def verify(folder, sample):
    db = folder / "Archive.db"
    server.settings.write_archive(db)
    inbox = folder / "New Files"
    inbox.mkdir()
    video = inbox / "Sample video.mp4"
    audio = inbox / "Speech input.wav"
    source = inbox / "Scanned record.pdf"
    scan_fixture(source)
    digest = server.sha256(source)
    assert not any(server.text_coverage(source))
    shutil.copyfile(sample, video)
    with server.media_support.speech_pcm(video) as pcm, wave.open(str(audio), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(pcm.read_bytes())
    modules = server.load_media_modules(server.BACKEND / "inbox_registration_sources.zip", folder)
    items = server.apply_plan(server.make_plan(inbox, db), modules)
    assert len(items) == 3 and all(item.get("id") for item in items), items
    frames = extract_frames(video, folder / "frames", 1)
    assert len(frames) == 2 and all(frame.stat().st_size for frame in frames)
    print("Passed video and audio registration, audio decoding and frame extraction", flush=True)
    with patch.object(server.pdf_generator, "ask", return_value="Test card"):
        result = server.process_pdf(db, source, ocr_dir=folder / "ocr")
        assert result["derivative_id"] != result["source_id"]
        with pymupdf.open(next((folder / "ocr").glob("*.pdf"))) as doc:
            assert "7429" in doc[0].get_text()
        assert server.pdf_fallback.enhanced_ocr(source)
    assert server.sha256(source) == digest
    print("Passed ordinary and enhanced OCR, searchable copy and source integrity")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prefix", type=Path, nargs="?", default=server.ROOT / "build/MediaTools")
    parser.add_argument("--sample", type=Path, required=True, help="Two-second H.264 MP4 with audio for headless tests")
    args = parser.parse_args()
    prefix = args.prefix.resolve(strict=True)
    server.app_paths.configure_media(prefix)
    assert not shutil.which("ffmpeg") and not shutil.which("ffprobe")
    for command in ("tesseract", "ocrmypdf"):
        path = shutil.which(command)
        if not path or Path(path).parent != prefix / "bin":
            raise RuntimeError(f"Missing {command} in the media runtime")
        print(path, flush=True)
    with tempfile.TemporaryDirectory(prefix="Archive Media ") as folder:
        verify(Path(folder).resolve(), args.sample)
