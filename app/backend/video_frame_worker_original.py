import argparse
import base64
import hashlib
import json
import model_responses
from datetime import datetime, timezone
from pathlib import Path

API = "http://localhost:1234/v1/chat/completions"
MODEL = "qwen2.5-vl-7b-instruct"

PROMPT = (
    "Describe only what is visible in this single video frame for an "
    "archive index. Mention visible subjects, objects, setting, and any "
    "readable text. Do not infer events before or after the frame, "
    "identify people, or invent context. Mark uncertain observations. "
    "Suggest up to five short search tags."
)


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def analyze(frame):
    encoded = base64.b64encode(frame.read_bytes()).decode("ascii")
    payload = {
        "model": MODEL,
        "temperature": 0.1,
        "max_tokens": 350,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{encoded}"
                    },
                },
            ],
        }],
    }

    return model_responses.complete(API, payload, "vision")


def main():
    parser = argparse.ArgumentParser(
        description="Analyze saved frames from a video manifest."
    )
    parser.add_argument("manifest", help="Path to manifest.json")
    parser.add_argument(
        "--resume", help="Path to an unfinished frame analysis JSON"
    )
    args = parser.parse_args()

    manifest_path = Path(args.manifest).expanduser().resolve()
    if not manifest_path.is_file():
        raise SystemExit(f"Manifest not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if manifest.get("status") != "completed":
        raise SystemExit("Frame extraction is not marked completed.")

    frames = manifest.get("frames", [])
    if not frames:
        raise SystemExit("Manifest contains no frames.")

    # Check every frame before sending any of them to the model.
    checked = []
    for item in frames:
        frame = (manifest_path.parent / item["filename"]).resolve()
        if frame.parent != manifest_path.parent:
            raise SystemExit("Frame path is outside the manifest folder.")
        if not frame.is_file() or checksum(frame) != item["sha256"]:
            raise SystemExit(f"Frame missing or changed: {frame.name}")
        checked.append((item, frame))

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    output = manifest_path.parent / f"frame_analysis_{stamp}.json"

    record = {
        "manifest": str(manifest_path),
        "source_video": manifest.get("source_video"),
        "source_sha256": manifest.get("source_sha256"),
        "model": MODEL,
        "prompt": PROMPT,
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "status": "in_progress",
        "observations": [],
    }

    def save():
        temporary = output.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(record, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(output)

    if args.resume:
        output = Path(args.resume).expanduser().resolve()
        if output.parent != manifest_path.parent or not output.is_file():
            raise SystemExit(
                "Resume file must exist in the manifest folder."
            )
        record = json.loads(output.read_text(encoding="utf-8"))
        if (
            record.get("manifest") != str(manifest_path)
            or record.get("source_sha256") != manifest.get("source_sha256")
            or record.get("model") != MODEL
            or record.get("prompt") != PROMPT
            or record.get("status") not in {"in_progress", "failed"}
        ):
            raise SystemExit("Resume file does not match this analysis.")

        observations = record.get("observations")
        if not isinstance(observations, list) or len(observations) > len(checked):
            raise SystemExit("Invalid saved observations.")

        for saved, (item, frame) in zip(observations, checked):
            if (
                saved.get("filename") != frame.name
                or saved.get("frame_sha256") != item["sha256"]
                or saved.get("timestamp_seconds") != item["timestamp_seconds"]
                or not isinstance(saved.get("model_response"), str)
                or not saved["model_response"].strip()
            ):
                raise SystemExit("Saved observations do not match the frames.")

        print(f"Resuming after {len(observations)} frames.", flush=True)
        record["status"] = "in_progress"
        record.pop("error", None)

    save()

    try:
        completed = len(record["observations"])
        for number, (item, frame) in enumerate(checked, 1):
            if number <= completed:
                continue
            seconds = item["timestamp_seconds"]
            print(
                f"\n--- Frame {number}/{len(checked)} at {seconds:.3f}s ---",
                flush=True,
            )

            # Check again immediately before reading the frame.
            if checksum(frame) != item["sha256"]:
                raise ValueError(f"Frame changed: {frame.name}")

            response = analyze(frame)
            print(response, flush=True)

            record["observations"].append({
                "timestamp_seconds": seconds,
                "filename": frame.name,
                "frame_sha256": item["sha256"],
                "model_response": response,
            })
            save()

        record["status"] = "completed"

    except Exception as error:
        record["status"] = "failed"
        record["error"] = str(error)
        save()
        raise SystemExit(f"Analysis failed: {error}")

    record["finished_utc"] = datetime.now(timezone.utc).isoformat()
    save()

    print(f"\nAnalysis saved: {output}")
    print("Test index unchanged.")


if __name__ == "__main__":
    main()
