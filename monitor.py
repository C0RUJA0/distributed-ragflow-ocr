"""Drive import status page with per-worker pause controls."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
INVENTORY = Path(os.environ.get("MONITOR_INVENTORY", "/data/drive/eligible-files.jsonl"))
INDEXED = Path(os.environ.get("MONITOR_INDEXED", "/data/drive/indexed.json"))
ERRORS = Path(os.environ.get("MONITOR_ERRORS", "/data/drive/errors.json"))
SKIPPED = Path(os.environ.get("MONITOR_SKIPPED", "/data/drive/skipped.json"))
NO_CONTENT = Path(os.environ.get("MONITOR_NO_CONTENT", "/data/drive/no-content.json"))
RAG_STATUS = Path(os.environ.get("MONITOR_RAG_STATUS", "/data/drive/ragflow-status.json"))
GPU_INDEXED = Path(os.environ.get("MONITOR_GPU_INDEXED", "/data/ocr/gpu-indexed.json"))
QUEUE = Path(os.environ.get("MONITOR_QUEUE", "/data/ocr/queue.db"))
CONTROLS = Path(os.environ.get("MONITOR_CONTROLS", "/data/control/workers.json"))
DISKS = [("Dados", "sdb", Path("/disks/homelab")), ("Índice", "sdc", Path("/disks/storage"))]
LOCK = threading.Lock()
CACHE: dict = {"at": 0, "value": None}
SAMPLE: dict = {"at": None, "disks": {}, "cpu": None}


def read_json(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as stream:
            result = json.load(stream)
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def set_worker_enabled(worker: str, enabled: bool) -> None:
    with LOCK:
        with sqlite3.connect(f"file:{QUEUE}?mode=ro", uri=True, timeout=3) as db:
            if db.execute("SELECT 1 FROM workers WHERE id=?", (worker,)).fetchone() is None:
                raise ValueError("Computador não encontrado")
        values = read_json(CONTROLS)
        values[worker] = enabled
        CONTROLS.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=CONTROLS.parent, delete=False) as stream:
            json.dump(values, stream)
            temporary = Path(stream.name)
        os.replace(temporary, CONTROLS)
        CACHE.update(at=0, value=None)


def inventory_ids() -> set[str]:
    ids: set[str] = set()
    try:
        with INVENTORY.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                    if item.get("id"):
                        ids.add(str(item["id"]))
                except ValueError:
                    continue
    except OSError:
        pass
    return ids


def error_kind(value: object) -> str:
    message = str(value.get("error", "") if isinstance(value, dict) else value).lower()
    if "failed to save metadata" in message:
        return "Metadados do RAGFlow"
    if "not been supported" in message:
        return "Formato não suportado"
    if "maximum allowed size" in message:
        return "Arquivo grande demais"
    if "yielded no text" in message:
        return "Sem texto extraível"
    if "403" in message or "permission" in message:
        return "Permissão no Drive"
    if "timeout" in message or "timed out" in message:
        return "Tempo esgotado"
    return "Outros"


def device_load() -> tuple[dict[str, float], float | None]:
    now = time.monotonic()
    counters = {}
    try:
        for line in Path("/proc/diskstats").read_text().splitlines():
            fields = line.split()
            if fields[2] in {disk[1] for disk in DISKS}:
                counters[fields[2]] = int(fields[12])
    except (OSError, ValueError, IndexError):
        pass
    cpu = None
    try:
        fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        ticks = [int(x) for x in fields]
        cpu = (sum(ticks), ticks[3] + ticks[4])
    except (OSError, ValueError, IndexError):
        pass
    elapsed = now - SAMPLE["at"] if SAMPLE["at"] is not None else 0
    disk_busy = ({name: round(min(100, max(0, (ms - SAMPLE["disks"][name]) / (elapsed * 10))), 1)
                  for name, ms in counters.items() if elapsed > 0 and name in SAMPLE["disks"]})
    cpu_busy = None
    if cpu and SAMPLE["cpu"]:
        total = cpu[0] - SAMPLE["cpu"][0]
        idle = cpu[1] - SAMPLE["cpu"][1]
        if total > 0:
            cpu_busy = round(100 * (1 - idle / total), 1)
    SAMPLE.update(at=now, disks=counters, cpu=cpu)
    return disk_busy, cpu_busy


def disk_info(busy: dict[str, float]) -> list[dict]:
    output = []
    for name, device, path in DISKS:
        try:
            stat = os.statvfs(path)
            size = stat.f_blocks * stat.f_frsize
            free = stat.f_bavail * stat.f_frsize
            output.append({"name": name, "used_percent": round(100 * (size - free) / size, 1),
                           "busy_percent": busy.get(device), "free_gb": round(free / 10**9, 1)})
        except (OSError, ZeroDivisionError):
            pass
    return output


def io_pressure() -> float | None:
    try:
        for line in Path("/proc/pressure/io").read_text().splitlines():
            if line.startswith("some "):
                return round(float(next(p[6:] for p in line.split() if p.startswith("avg60="))), 1)
    except (OSError, ValueError, StopIteration):
        pass
    return None


def status() -> dict:
    with LOCK:
        if CACHE["value"] is not None and time.time() - CACHE["at"] < 8:
            return CACHE["value"]
        now = int(time.time())
        eligible = inventory_ids()
        legacy_state = read_json(INDEXED)
        gpu_state = read_json(GPU_INDEXED)
        legacy = set(legacy_state)
        gpu = set(gpu_state)
        no_content = eligible & set(read_json(NO_CONTENT))
        controls = read_json(CONTROLS)
        uploaded = eligible & (legacy | gpu)
        status_snapshot = read_json(RAG_STATUS)
        exceptions = status_snapshot.get("exceptions", {})
        source_by_document = {value.get("document_id"): source for source, value in
                              {**legacy_state, **gpu_state}.items() if source in eligible and isinstance(value, dict)}
        failed = {source_by_document[doc] for doc, state in exceptions.items()
                  if state == "FAILED" and doc in source_by_document}
        empty = {source_by_document[doc] for doc, state in exceptions.items()
                 if state == "EMPTY" and doc in source_by_document} - no_content
        processing = {source_by_document[doc] for doc, state in exceptions.items()
                      if state not in ("FAILED", "EMPTY") and doc in source_by_document}
        imported = uploaded - failed - empty - processing - no_content
        skipped = (eligible & set(read_json(SKIPPED))) - uploaded
        remaining = eligible - imported - skipped - no_content
        errors = read_json(ERRORS)
        outstanding = {key: error_kind(value) for key, value in errors.items() if key in remaining and key not in uploaded}
        error_counts = Counter(outstanding.values())
        if failed:
            error_counts["Processamento no RAGFlow"] = len(failed)
        if empty:
            error_counts["Sem trechos indexados"] = len(empty)
        jobs: dict[str, int] = {}
        workers = []
        active_jobs: dict[str, int] = {}
        recent_completed = 0
        try:
            with sqlite3.connect(f"file:{QUEUE}?mode=ro", uri=True, timeout=3) as db:
                jobs = dict(db.execute("SELECT state,COUNT(*) FROM jobs GROUP BY state"))
                jobs["failed_total"] = jobs.get("failed", 0)
                jobs["failed"] = sum(source_id in remaining
                                     for (source_id,) in db.execute("SELECT source_id FROM jobs WHERE state='failed'"))
                active_jobs = dict(db.execute("SELECT worker,COUNT(*) FROM jobs WHERE state='leased' GROUP BY worker"))
                recent_completed = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('completed','ingested') AND updated_at>=?", (now - 3600,)).fetchone()[0]
                for row in db.execute("SELECT id,last_seen,cpu_threads,gpu_name,gpu_memory_mb,backend,completed,total_seconds FROM workers ORDER BY last_seen DESC"):
                    worker_id, seen, threads, gpu_name, gpu_memory, backend, completed, seconds = row
                    workers.append({"id": worker_id, "online": now - seen <= 60, "last_seen_seconds": max(0, now - seen),
                                    "enabled": controls.get(worker_id, True) is not False,
                                    "active_jobs": active_jobs.get(worker_id, 0), "cpu_threads": threads,
                                    "gpu_name": gpu_name or None, "gpu_memory_mb": gpu_memory,
                                    "backend": backend, "completed": completed,
                                    "average_seconds": round(seconds / completed, 1) if completed else None})
        except sqlite3.Error:
            pass
        pressure = io_pressure()
        disk_busy, cpu_busy = device_load()
        disks = disk_info(disk_busy)
        alerts = []
        if pressure is not None and pressure >= 15:
            alerts.append({"level": "warning", "title": "Discos sob carga", "detail": f"Espera por I/O: {pressure}% na média de 1 minuto."})
        for disk in disks:
            if disk["busy_percent"] is not None and disk["busy_percent"] >= 85:
                alerts.append({"level": "warning", "title": f"Disco de {disk['name']} ocupado",
                               "detail": f"O dispositivo ficou ocupado {disk['busy_percent']}% dos últimos 15 segundos."})
        if error_counts.get("Metadados do RAGFlow", 0):
            alerts.append({"level": "warning", "title": "Falhas de metadados", "detail": f"{error_counts['Metadados do RAGFlow']:,} arquivos pendentes; o envio tenta novamente."})
        if error_counts.get("Permissão no Drive", 0):
            alerts.append({"level": "warning", "title": "Arquivos bloqueados no Drive",
                           "detail": f"{error_counts['Permissão no Drive']} arquivos não podem ser baixados ou exportados pela conta conectada."})
        if error_counts.get("Sem texto extraível", 0):
            alerts.append({"level": "warning", "title": "Arquivo sem conteúdo extraível",
                           "detail": f"{error_counts['Sem texto extraível']} arquivo não contém texto para indexação."})
        if failed:
            alerts.append({"level": "warning", "title": "Falhas no RAGFlow",
                           "detail": f"{len(failed)} arquivos foram enviados, mas o processamento interno falhou."})
        if empty:
            alerts.append({"level": "warning", "title": "Documentos sem trechos",
                           "detail": f"{len(empty)} arquivos terminaram sem conteúdo pesquisável."})
        if status_snapshot.get("updated_at", 0) < now - 300:
            alerts.append({"level": "warning", "title": "Estado do RAGFlow desatualizado",
                           "detail": "A confirmação do processamento ainda não foi atualizada."})
        if jobs.get("failed", 0):
            alerts.append({"level": "warning", "title": "OCR com falhas", "detail": f"{jobs['failed']} tarefas esgotaram as tentativas."})
        if not any(w["online"] for w in workers):
            alerts.append({"level": "warning", "title": "Sem PCs conectados", "detail": "O processamento de PDFs digitalizados depende de um trabalhador ativo."})
        value = {"updated_at": now, "progress": {"eligible": len(eligible), "imported": len(imported),
                 "uploaded": len(uploaded), "failed": len(failed), "processing": len(processing),
                 "empty": len(empty), "no_content": len(no_content),
                 "skipped": len(skipped), "remaining": len(remaining),
                 "percent": round(100 * (len(imported) + len(skipped) + len(no_content)) / len(eligible), 2) if eligible else 0},
                 "errors": {"pending": len(outstanding) + len(failed) + len(empty), "categories": [{"name": name, "count": count} for name, count in error_counts.most_common()]},
                 "queue": jobs, "recent_completed_hour": recent_completed, "workers": workers,
                 "resources": {"io_wait_percent": pressure, "cpu_busy_percent": cpu_busy, "disks": disks}, "alerts": alerts}
        CACHE.update(at=time.time(), value=value)
        return value


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/health":
            return self.send(200, b"ok", "text/plain")
        if self.headers.get("X-ProArte-Role") != "admin":
            return self.send(403, b"Acesso restrito a administradores", "text/plain")
        if self.path.split("?", 1)[0] == "/api/status":
            return self.send(200, json.dumps(status(), ensure_ascii=False).encode(), "application/json")
        if self.path in ("/", "/index.html"):
            return self.send(200, (HERE / "monitor.html").read_bytes(), "text/html; charset=utf-8")
        return self.send(404, b"", "text/plain")

    def do_POST(self) -> None:
        if self.headers.get("X-ProArte-Role") != "admin" or self.headers.get("X-Requested-With") != "ProArteLab":
            return self.send(403, b"Acesso negado", "text/plain")
        parts = self.path.strip("/").split("/")
        if len(parts) != 4 or parts[:2] != ["api", "workers"] or parts[3] != "enabled":
            return self.send(404, b"", "text/plain")
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 128:
                raise ValueError("Requisição inválida")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data.get("enabled"), bool):
                raise ValueError("Estado inválido")
            set_worker_enabled(parts[2], data["enabled"])
            return self.send(200, b'{"ok":true}', "application/json")
        except (ValueError, OSError, sqlite3.Error) as exc:
            return self.send(400, json.dumps({"error": str(exc)}, ensure_ascii=False).encode(), "application/json")

    def send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'self' https://proartelab.com")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
