"""Local-only OCR job coordinator with durable SQLite leases."""
from __future__ import annotations

import argparse
import hmac
import json
import os
import sqlite3
import tempfile
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

LEASE_SECONDS = 30 * 60
MAX_BODY = 32 * 1024 * 1024


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30, factory=ClosingConnection)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, source_id TEXT UNIQUE NOT NULL, source_path TEXT NOT NULL,
        state TEXT NOT NULL, worker TEXT, lease_until INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
        output_path TEXT, duration_seconds REAL, error TEXT, created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS workers (
        id TEXT PRIMARY KEY, last_seen INTEGER NOT NULL, cpu_threads INTEGER NOT NULL,
        gpu_name TEXT, gpu_memory_mb INTEGER, backend TEXT NOT NULL,
        completed INTEGER NOT NULL DEFAULT 0, total_seconds REAL NOT NULL DEFAULT 0
    )""")
    db.commit()
    return db


def enqueue(db: sqlite3.Connection, file: Path, source_id: str) -> str:
    file = file.resolve(strict=True)
    if not file.is_file() or file.suffix.lower() != ".pdf":
        raise ValueError("source must be an existing PDF")
    job_id = uuid.uuid4().hex
    now = int(time.time())
    db.execute("INSERT OR IGNORE INTO jobs (id,source_id,source_path,state,created_at,updated_at) VALUES (?,?,?,'pending',?,?)",
               (job_id, source_id, str(file), now, now))
    db.commit()
    row = db.execute("SELECT id FROM jobs WHERE source_id=?", (source_id,)).fetchone()
    return row["id"]


def worker_enabled(controls: Path | None, worker: str) -> bool:
    if controls is None:
        return True
    try:
        values = json.loads(controls.read_text(encoding="utf-8"))
        return values.get(worker, True) is not False
    except (OSError, ValueError, AttributeError):
        return True


def claim(db: sqlite3.Connection, worker: str, controls: Path | None = None) -> dict | None:
    now = int(time.time())
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("UPDATE jobs SET state='pending',worker=NULL,lease_until=NULL,updated_at=? WHERE state='leased' AND lease_until<?", (now, now))
        row = (db.execute("SELECT id,source_id FROM jobs WHERE state='pending' ORDER BY created_at,id LIMIT 1").fetchone()
               if worker_enabled(controls, worker) else None)
        if row:
            db.execute("UPDATE jobs SET state='leased',worker=?,lease_until=?,attempts=attempts+1,updated_at=? WHERE id=?",
                       (worker, now + LEASE_SECONDS, now, row["id"]))
        db.commit()
        return dict(row) if row else None
    except Exception:
        db.rollback()
        raise


def active_job(db: sqlite3.Connection, job_id: str, worker: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM jobs WHERE id=? AND state='leased' AND worker=? AND lease_until>=?",
                      (job_id, worker, int(time.time()))).fetchone()


def make_handler(database: Path, results: Path, token: str, controls: Path | None = None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            print("%s %s" % (self.address_string(), fmt % args), flush=True)

        def respond(self, status: int, value: dict | None = None, raw: bytes | None = None):
            body = raw if raw is not None else json.dumps(value or {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/octet-stream" if raw is not None else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self) -> bool:
            if hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                return True
            self.respond(401, {"error": "unauthorized"})
            return False

        def payload(self) -> dict:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid request size")
            return json.loads(self.rfile.read(size))

        def do_GET(self):
            if not self.authorized():
                return
            parts = urlparse(self.path).path.strip("/").split("/")
            with connect(database) as db:
                if parts == ["v1", "status"]:
                    rows = db.execute("SELECT state,COUNT(*) n FROM jobs GROUP BY state").fetchall()
                    return self.respond(200, {row["state"]: row["n"] for row in rows})
                if parts == ["v1", "workers"]:
                    rows = db.execute("SELECT * FROM workers ORDER BY last_seen DESC").fetchall()
                    return self.respond(200, {"workers": [dict(row) for row in rows]})
                if len(parts) == 4 and parts[:2] == ["v1", "jobs"] and parts[3] == "input":
                    row = db.execute("SELECT source_path FROM jobs WHERE id=? AND state='leased'", (parts[2],)).fetchone()
                    if not row:
                        return self.respond(404, {"error": "job unavailable"})
                    try:
                        return self.respond(200, raw=Path(row["source_path"]).read_bytes())
                    except OSError:
                        return self.respond(404, {"error": "source missing"})
            return self.respond(404, {"error": "unknown endpoint"})

        def do_POST(self):
            if not self.authorized():
                return
            parts = urlparse(self.path).path.strip("/").split("/")
            try:
                data = self.payload()
                worker = str(data.get("worker", ""))[:100]
                if not worker:
                    raise ValueError("worker required")
                with connect(database) as db:
                    if parts == ["v1", "register"]:
                        capabilities = data.get("capabilities", {})
                        if not isinstance(capabilities, dict):
                            raise ValueError("capabilities must be an object")
                        db.execute("""INSERT INTO workers
                            (id,last_seen,cpu_threads,gpu_name,gpu_memory_mb,backend)
                            VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                            last_seen=excluded.last_seen,cpu_threads=excluded.cpu_threads,
                            gpu_name=excluded.gpu_name,gpu_memory_mb=excluded.gpu_memory_mb,
                            backend=excluded.backend""",
                            (worker, int(time.time()), max(1, int(capabilities.get("cpu_threads") or 1)),
                             str(capabilities.get("gpu_name") or "")[:100],
                             max(0, int(capabilities.get("gpu_memory_mb") or 0)),
                             "gpu" if capabilities.get("backend") == "gpu" else "cpu"))
                        db.commit()
                        return self.respond(200, {"ok": True, "poll_seconds": 10})
                    if parts == ["v1", "claim"]:
                        db.execute("UPDATE workers SET last_seen=? WHERE id=?", (int(time.time()), worker))
                        db.commit()
                        job = claim(db, worker, controls)
                        return self.respond(200, {"job": job, "enabled": worker_enabled(controls, worker)})
                    if len(parts) != 4 or parts[:2] != ["v1", "jobs"]:
                        return self.respond(404, {"error": "unknown endpoint"})
                    job_id, action = parts[2:]
                    row = active_job(db, job_id, worker)
                    if not row:
                        return self.respond(409, {"error": "lease expired or owned by another worker"})
                    now = int(time.time())
                    if action == "heartbeat":
                        db.execute("UPDATE jobs SET lease_until=?,updated_at=? WHERE id=?", (now + LEASE_SECONDS, now, job_id))
                        db.execute("UPDATE workers SET last_seen=? WHERE id=?", (now, worker))
                    elif action == "complete":
                        text = data.get("text")
                        if not isinstance(text, str) or not text.strip():
                            raise ValueError("nonempty text required")
                        results.mkdir(parents=True, exist_ok=True)
                        target = results / (job_id + ".txt")
                        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=results, delete=False) as tmp:
                            tmp.write(text)
                            temp_path = Path(tmp.name)
                        os.replace(temp_path, target)
                        db.execute("UPDATE jobs SET state='completed',output_path=?,duration_seconds=?,worker=NULL,lease_until=NULL,updated_at=? WHERE id=?",
                                   (str(target), float(data.get("duration_seconds", 0)), now, job_id))
                        db.execute("UPDATE workers SET completed=completed+1,total_seconds=total_seconds+?,last_seen=? WHERE id=?",
                                   (float(data.get("duration_seconds", 0)), now, worker))
                    elif action == "fail":
                        next_state = "failed" if row["attempts"] >= 3 else "pending"
                        db.execute("UPDATE jobs SET state=?,worker=NULL,lease_until=NULL,error=?,updated_at=? WHERE id=?",
                                   (next_state, str(data.get("error", "failed"))[:300], now, job_id))
                    else:
                        return self.respond(404, {"error": "unknown action"})
                    db.commit()
                    return self.respond(200, {"ok": True})
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                return self.respond(400, {"error": str(exc)})

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", choices=["serve", "enqueue", "status"], default="serve")
    parser.add_argument("--database", type=Path, default=Path("queue.db"))
    parser.add_argument("--results", type=Path, default=Path("results"))
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--controls", type=Path)
    parser.add_argument("--file", type=Path)
    parser.add_argument("--source-id")
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()
    with connect(args.database) as db:
        if args.command == "enqueue":
            if not args.file or not args.source_id:
                parser.error("enqueue requires --file and --source-id")
            print(enqueue(db, args.file, args.source_id))
            return
        if args.command == "status":
            print(json.dumps({r["state"]: r["n"] for r in db.execute("SELECT state,COUNT(*) n FROM jobs GROUP BY state")}))
            return
    if not args.token_file:
        parser.error("serve requires --token-file")
    token = args.token_file.read_text().strip()
    if len(token) < 32:
        parser.error("token must contain at least 32 characters")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(args.database, args.results, token, args.controls))
    print(f"OCR coordinator listening on 127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
