import json
import sqlite3
import model_responses
from datetime import datetime, timezone
from pathlib import Path

import pymupdf

BASE = Path(__file__).resolve().parent
DB = BASE / "discovery_index_test.db"
OUTPUTS = BASE / "long_index_outputs"
MODEL = "ministral-3-14b-instruct-2512"
API = None

# Conservative character limits; these are not token counts.
CHUNK_SIZE = 8000
REDUCE_SIZE = 12000


def now():
    return datetime.now(timezone.utc).isoformat()


def ask(instruction, text, *, model=None, max_tokens=None):
    payload = {
        "model": model or MODEL,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": instruction},
            {"role": "user", "content": text},
        ],
    }

    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    return model_responses.complete(API, payload, "text")


def sections(path, *, by_page=False):
    result = []
    current = ""
    page_numbers = set()

    with pymupdf.open(path) as doc:
        if doc.needs_pass:
            raise ValueError("PDF requires a password to open")

        for number, page in enumerate(doc, 1):
            text = page.get_text("text")
            if not text.strip():
                continue
            remaining = f"\n--- PAGE {number} ---\n{text}"

            if by_page:
                result.append({"pages": [number], "text": remaining})
                continue
            while remaining:
                space = CHUNK_SIZE - len(current)
                part = remaining[:space]
                remaining = remaining[space:]
                current += part
                page_numbers.add(number)

                if len(current) == CHUNK_SIZE:
                    result.append({
                        "pages": sorted(page_numbers),
                        "text": current,
                    })
                    current = ""
                    page_numbers = set()

    if current.strip():
        result.append({
            "pages": sorted(page_numbers),
            "text": current,
        })

    return result


def group_text(items, limit):
    groups = []
    current = ""

    for item in items:
        if len(item) > limit:
            raise ValueError("A summary exceeds the reduction limit")

        if current and len(current) + len(item) + 2 > limit:
            groups.append(current)
            current = ""

        current += ("\n\n" if current else "") + item

    if current:
        groups.append(current)

    return groups


def save_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(data, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(path)


def main():
    if not DB.is_file():
        raise SystemExit(f"Test index not found: {DB}")

    OUTPUTS.mkdir(exist_ok=True)

    with sqlite3.connect(DB) as db:
        db.execute("""
            INSERT OR IGNORE INTO analysis_types (code, name)
            VALUES ('AI_CARD', 'AI-generated index card')
        """)
        db.commit()

        files = db.execute("""
            SELECT files.id, files.filename, files.path
            FROM files
            LEFT JOIN cards ON cards.file_id = files.id
            WHERE cards.file_id IS NULL
            ORDER BY files.filename
        """).fetchall()

        print(f"Files without cards: {len(files)}", flush=True)

        for file_id, name, filename in files:
            started = now()
            output_path = None
            status = "failed"
            note = ""

            print(f"\nProcessing: {name}", flush=True)

            try:
                chunks = sections(Path(filename))
                if not chunks:
                    raise ValueError("No sections found")

                if not any(
                    chunk["text"].replace("---", "").strip()
                    for chunk in chunks
                ):
                    raise ValueError("No extractable text found")

                stamp = datetime.now(timezone.utc).strftime(
                    "%Y%m%dT%H%M%S%fZ"
                )
                output_path = OUTPUTS / f"file_{file_id}_{stamp}.json"

                record = {
                    "filename": name,
                    "source_path": filename,
                    "model": MODEL,
                    "started_utc": started,
                    "status": "in_progress",
                    "section_summaries": [],
                    "reduction_summaries": [],
                }
                save_json(output_path, record)

                summaries = []

                for number, chunk in enumerate(chunks, 1):
                    pages = chunk["pages"]
                    print(
                        f"  Section {number}/{len(chunks)}, pages {pages}",
                        flush=True,
                    )

                    summary = ask(
                        "Briefly summarize this section for a document index. "
                        "Identify main topics and notable reports. "
                        "Present the author's claims as claims; "
                        "don't add conclusions.",
                        chunk["text"],
                    )

                    entry = {
                        "section": number,
                        "pages": pages,
                        "summary": summary,
                    }
                    record["section_summaries"].append(entry)
                    save_json(output_path, record)

                    summaries.append(
                        f"Section {number}, pages {pages}:\n{summary}"
                    )

                level = 0
                while len("\n\n".join(summaries)) > REDUCE_SIZE:
                    level += 1
                    groups = group_text(summaries, REDUCE_SIZE)
                    reduced = []

                    for number, group in enumerate(groups, 1):
                        print(
                            f"  Combining summaries: level {level}, "
                            f"group {number}/{len(groups)}",
                            flush=True,
                        )

                        summary = ask(
                            "Summarize these document-section summaries "
                            "briefly for an index. Preserve the main topics. "
                            "Present the author's claims as claims; "
                            "don't add conclusions.",
                            group,
                        )
                        reduced.append(summary)
                        record["reduction_summaries"].append({
                            "level": level,
                            "group": number,
                            "summary": summary,
                        })
                        save_json(output_path, record)

                    if len("\n\n".join(reduced)) >= len(
                        "\n\n".join(summaries)
                    ):
                        raise ValueError(
                            "Summaries did not become shorter; stopped"
                        )

                    summaries = reduced

                print("  Creating file-level card", flush=True)
                card = ask(
                    "Make a short index card from these summaries. "
                    "State what the document is about, its main topics, "
                    "and anything that might warrant closer reading. "
                    "Present the author's claims as claims; "
                    "don't add conclusions.",
                    "\n\n".join(summaries),
                )

                # Protect a card added while processing was underway.
                cursor = db.execute("""
                    INSERT OR IGNORE INTO cards
                        (file_id, original_ai_card, editable_card,
                         review_status)
                    VALUES (?, ?, ?, 'preliminary')
                """, (file_id, card, card))

                if cursor.rowcount:
                    status = "completed"
                    note = f"Card created from {len(chunks)} sections."
                else:
                    status = "skipped"
                    note = "A card already exists; it was not replaced."

                record["status"] = status
                record["finished_utc"] = now()
                record["note"] = note
                save_json(output_path, record)

                print(f"  {note}", flush=True)

            except Exception as error:
                note = str(error)
                print(f"  Not completed: {note}", flush=True)

                if output_path and output_path.exists():
                    try:
                        record["status"] = "failed"
                        record["finished_utc"] = now()
                        record["note"] = note
                        save_json(output_path, record)
                    except Exception as save_error:
                        print(f"  Could not update output: {save_error}")

            db.execute("""
                INSERT INTO processing_history
                    (file_id, type_code, tool, started_utc, finished_utc,
                     status, settings, output_location, notes)
                VALUES (?, 'AI_CARD', ?, ?, ?, ?, ?, ?, ?)
            """, (
                file_id,
                MODEL,
                started,
                now(),
                status,
                json.dumps({"method": "section summaries then file card"}),
                str(output_path) if output_path else None,
                note,
            ))
            db.commit()

    print("\nBatch finished.", flush=True)


if __name__ == "__main__":
    main()
