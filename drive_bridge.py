"""Queue scanned Google Drive PDFs and import OCR text into RAGFlow.

All credentials are read from private paths supplied on the command line.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

import requests

from server import connect, enqueue


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        json.dump(value, tmp, ensure_ascii=False)
        tmp.write("\n")
        temporary = Path(tmp.name)
    temporary.chmod(0o600)
    temporary.replace(path)


def access_token(oauth_path: Path) -> str:
    creds = read_json(oauth_path)
    response = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": creds["client_id"], "client_secret": creds["client_secret"],
        "refresh_token": creds["refresh_token"], "grant_type": "refresh_token"}, timeout=30)
    response.raise_for_status()
    return response.json()["access_token"]


def rag(method: str, url: str, key: str, **kwargs):
    response = requests.request(method, url, headers={"Authorization": "Bearer " + key}, timeout=120, **kwargs)
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 0:
        raise RuntimeError(payload.get("message", "RAGFlow request failed"))
    return payload.get("data")


def file_name(item: dict) -> str:
    stem = re.sub(r"[^\w.-]+", "_", Path(item["name"]).stem, flags=re.UNICODE)[:65]
    return f"{stem}-{item['id']}.txt"


def sync(args):
    skipped = read_json(args.inventory.parent / "skipped.json")
    items = {x["id"]: x for x in (json.loads(line) for line in args.inventory.open(encoding="utf-8"))
             if x["mimeType"] == "application/pdf" and x["id"] not in skipped}
    legacy = read_json(args.legacy_state)
    gpu = read_json(args.gpu_state)
    scanned = read_json(args.scan_state)
    key = args.ragflow_key.read_text().strip()
    base = args.ragflow_url.rstrip("/") + "/api/v1/datasets/" + args.dataset

    with connect(args.database) as db:
        # Recover from a restart between saving the RAGFlow ID and marking the queue row.
        for row in db.execute("SELECT id,source_id FROM jobs WHERE state='completed'").fetchall():
            if row["source_id"] in gpu:
                db.execute("UPDATE jobs SET state='ingested' WHERE id=?", (row["id"],))
        db.commit()
        # Import results before fetching more PDFs.
        docs = (rag("GET", base + "/documents?page_size=100", key) or {}).get("docs", [])
        pending = sum(d.get("ingestion_status") in ("SCHEDULED", "RUNNING", "PENDING") for d in docs)
        room = max(0, args.max_rag_pending - pending)
        completed = db.execute("SELECT id,source_id,output_path FROM jobs WHERE state='completed' ORDER BY updated_at LIMIT ?", (room,)).fetchall()
        imported = 0
        for job in completed:
            file_id = job["source_id"]
            if file_id in gpu or file_id not in items:
                continue
            item = items[file_id]
            output = Path(job["output_path"])
            if not output.is_file():
                continue
            with output.open("rb") as source:
                uploaded = rag("POST", base + "/documents", key,
                               files={"file": (file_name(item), source, "text/plain")})
            records = uploaded if isinstance(uploaded, list) else uploaded.get("documents", [uploaded])
            doc_id = records[0]["id"]
            try:
                rag("POST", base + "/metadata/update", key, json={
                    "selector": {"document_ids": [doc_id]},
                    "updates": [
                        {"key": "drive_file_id", "value": file_id, "value_type": "string"},
                        {"key": "source_url", "value": item.get("webViewLink") or f"https://drive.google.com/open?id={file_id}", "value_type": "string"}
                    ]})
                rag("POST", base + "/chunks", key, json={"document_ids": [doc_id]})
            except Exception:
                rag("DELETE", base + "/documents", key, json={"ids": [doc_id]})
                raise
            gpu[file_id] = {"document_id": doc_id, "name": item["name"], "mimeType": item["mimeType"],
                            "modifiedTime": item.get("modifiedTime"), "webViewLink": item.get("webViewLink")}
            write_json(args.gpu_state, gpu)
            db.execute("UPDATE jobs SET state='ingested',updated_at=? WHERE id=?", (int(time.time()), job["id"]))
            db.commit()
            imported += 1
            room -= 1
            if room <= 0:
                break
        # Keep the common source-link map usable by retrieval filters.
        links = read_json(args.links)
        for file_id, record in gpu.items():
            links[record["document_id"]] = {"name": record["name"],
                                              "url": record.get("webViewLink") or f"https://drive.google.com/open?id={file_id}"}
        if gpu:
            write_json(args.links, links)

        active = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('pending','leased','completed')").fetchone()[0]
        slots = max(0, min(args.fetch_limit, args.max_queued - active))
        print("RAG_PENDING", pending, "IMPORTED", imported, "OCR_QUEUE", active, "FETCH_SLOTS", slots, flush=True)
        if not slots:
            return
        token = access_token(args.oauth)
        candidates = sorted(items.values(), key=lambda x: (int(x.get("size") or 0) > 20 * 2**20,
                                                            int(x.get("size") or 0)))
        fetched = 0
        checked = 0
        for item in candidates:
            if fetched >= slots or checked >= args.fetch_limit * 4:
                break
            file_id = item["id"]
            if file_id in legacy or file_id in gpu:
                continue
            prior = scanned.get(file_id, {})
            if prior.get("modifiedTime") == item.get("modifiedTime") and prior.get("kind") in ("empty", "invalid-pdf", "download-forbidden", "not-found"):
                continue
            if db.execute("SELECT 1 FROM jobs WHERE source_id=?", (file_id,)).fetchone():
                continue
            checked += 1
            if int(item.get("size") or 0) == 0:
                scanned[file_id] = {"modifiedTime": item.get("modifiedTime"), "kind": "empty"}
                write_json(args.scan_state, scanned)
                continue
            response = requests.get(f"https://www.googleapis.com/drive/v3/files/{file_id}",
                                    params={"alt": "media"}, headers={"Authorization": "Bearer " + token},
                                    timeout=120)
            if response.status_code in (403, 404):
                scanned[file_id] = {"modifiedTime": item.get("modifiedTime"),
                                    "kind": "download-forbidden" if response.status_code == 403 else "not-found"}
                write_json(args.scan_state, scanned)
                print("SKIPPED_DRIVE_HTTP", response.status_code, flush=True)
                continue
            response.raise_for_status()
            with tempfile.NamedTemporaryFile("wb", suffix=".pdf", dir=args.staging, delete=False) as tmp:
                tmp.write(response.content)
                path = Path(tmp.name)
            try:
                if len(response.content) < 100 or not response.content.startswith(b"%PDF"):
                    scanned[file_id] = {"modifiedTime": item.get("modifiedTime"), "kind": "invalid-pdf"}
                    write_json(args.scan_state, scanned)
                    path.unlink()
                    continue
                check = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"],
                                       capture_output=True, timeout=90)
                if check.returncode == 0 and len(b"".join(check.stdout.split())) >= 200:
                    target = args.staging / (file_id + ".pdf")
                    path.replace(target)
                    job_id = enqueue(db, target, file_id)
                    args.results.mkdir(parents=True, exist_ok=True)
                    result = args.results / (job_id + ".txt")
                    result.write_bytes(check.stdout)
                    db.execute("UPDATE jobs SET state='completed',output_path=?,duration_seconds=0,updated_at=? WHERE id=?",
                               (str(result), int(time.time()), job_id))
                    db.commit()
                    fetched += 1
                    print("QUEUED_TEXT_PDF", len(response.content), flush=True)
                    continue
                target = args.staging / (file_id + ".pdf")
                path.replace(target)
                enqueue(db, target, file_id)
                fetched += 1
                print("QUEUED_SCANNED_PDF", len(response.content), flush=True)
            except Exception:
                path.unlink(missing_ok=True)
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("inventory", "legacy-state", "gpu-state", "scan-state", "database", "staging", "results",
                 "oauth", "ragflow-key", "links"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--ragflow-url", default="http://127.0.0.1:18180")
    parser.add_argument("--max-rag-pending", type=int, default=12)
    parser.add_argument("--max-queued", type=int, default=16)
    parser.add_argument("--fetch-limit", type=int, default=4)
    args = parser.parse_args()
    args.staging.mkdir(parents=True, exist_ok=True)
    sync(args)


if __name__ == "__main__":
    main()
