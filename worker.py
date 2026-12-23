"""GPU-capable PDF OCR worker for the local-only coordinator."""
from __future__ import annotations

import argparse
import gc
import os
import threading
import time
from pathlib import Path

import requests


class Client:
    def __init__(self, base: str, token: str, worker: str):
        self.base = base.rstrip("/")
        self.worker = worker
        self.session = requests.Session()
        self.session.headers["Authorization"] = "Bearer " + token

    def post(self, path: str, **data):
        response = self.session.post(self.base + path, json={"worker": self.worker, **data}, timeout=120)
        response.raise_for_status()
        return response.json()

    def download(self, job_id: str) -> bytes:
        response = self.session.get(self.base + f"/v1/jobs/{job_id}/input", timeout=120)
        response.raise_for_status()
        return response.content


def extract(pdf: bytes, reader, dpi: int = 180) -> tuple[str, int, int]:
    import pypdfium2
    import numpy as np

    pages = []
    ocr_pages = 0
    extracted_chars = 0
    document = pypdfium2.PdfDocument(pdf)
    count = len(document)
    for index in range(count):
        page = document[index]
        text_page = page.get_textpage()
        text = text_page.get_text_range().strip()
        text_page.close()
        if len(text) < 200:
            bitmap = page.render(scale=dpi / 72)
            lines = reader.readtext(np.asarray(bitmap.to_pil()), detail=0, paragraph=True)
            bitmap.close()
            text = "\n".join(lines).strip()
            ocr_pages += 1
        page.close()
        extracted_chars += len(text.strip())
        pages.append(f"## Page {index + 1}\n\n{text}")
    document.close()
    if extracted_chars == 0:
        raise ValueError("document yielded no text")
    return "\n\n".join(pages), count, ocr_pages


def heartbeat(client: Client, job_id: str, stop: threading.Event):
    while not stop.wait(20):
        try:
            client.post(f"/v1/jobs/{job_id}/heartbeat")
        except requests.RequestException as exc:
            print(f"Heartbeat failed for {job_id}: {exc}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default="http://127.0.0.1:18765")
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--model-dir", type=Path, default=Path("models"))
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--poll-seconds", type=int, default=10)
    args = parser.parse_args()

    import easyocr
    import torch

    gpu = not args.cpu and torch.cuda.is_available()
    if not args.cpu and not gpu:
        parser.error("CUDA unavailable; install CUDA-enabled PyTorch or use --cpu")
    print(f"Worker connected: {'GPU ' + torch.cuda.get_device_name(0) if gpu else 'CPU'}", flush=True)
    reader = None
    paused = False
    client = Client(args.server, args.token_file.read_text().strip(), args.worker_id)
    gpu_memory = 0
    if gpu:
        try:
            gpu_memory = torch.cuda.get_device_properties(0).total_memory // (1024 * 1024)
        except Exception:
            pass
    client.post("/v1/register", capabilities={
        "cpu_threads": os.cpu_count() or 1,
        "gpu_name": torch.cuda.get_device_name(0) if gpu else "",
        "gpu_memory_mb": gpu_memory,
        "backend": "gpu" if gpu else "cpu",
    })
    while True:
        claim_result = client.post("/v1/claim")
        enabled = claim_result.get("enabled", True)
        job = claim_result["job"]
        if not enabled:
            if reader is not None:
                reader = None
                gc.collect()
                if gpu:
                    torch.cuda.empty_cache()
            if not paused:
                print("Paused by ProArteLab dashboard", flush=True)
            paused = True
            time.sleep(args.poll_seconds)
            continue
        if paused:
            print("Resumed by ProArteLab dashboard", flush=True)
        paused = False
        if not job:
            if args.once:
                print("No job available", flush=True)
                return
            time.sleep(args.poll_seconds)
            continue
        job_id = job["id"]
        if reader is None:
            print("Loading OCR models", flush=True)
            reader = easyocr.Reader(["pt", "en"], gpu=gpu, model_storage_directory=str(args.model_dir), verbose=False)
        print(f"Processing {job_id}", flush=True)
        stop = threading.Event()
        thread = threading.Thread(target=heartbeat, args=(client, job_id, stop), daemon=True)
        thread.start()
        started = time.monotonic()
        try:
            pdf = client.download(job_id)
            text, pages, ocr_pages = extract(pdf, reader)
            if not text.strip():
                raise ValueError("document yielded no text")
            duration = round(time.monotonic() - started, 2)
            client.post(f"/v1/jobs/{job_id}/complete", text=text, duration_seconds=duration)
            print(f"Completed {job_id}: {pages} pages, {ocr_pages} OCR pages, {duration}s", flush=True)
        except Exception as exc:
            print(f"Failed {job_id}: {type(exc).__name__}: {exc}", flush=True)
            try:
                client.post(f"/v1/jobs/{job_id}/fail", error=f"{type(exc).__name__}: {exc}")
            except requests.RequestException:
                pass
            if args.once:
                raise
        finally:
            stop.set()
            thread.join(timeout=5)
        if args.once:
            return


if __name__ == "__main__":
    main()
