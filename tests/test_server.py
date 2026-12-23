import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from http.server import ThreadingHTTPServer

import urllib.request
import json

from server import active_job, claim, connect, enqueue, make_handler


class QueueTest(unittest.TestCase):
    def test_paused_worker_keeps_contact_without_claiming_jobs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "sample.pdf"
            pdf.write_bytes(b"%PDF-1.4\n")
            controls = root / "workers.json"
            controls.write_text('{"worker-a": false}')
            with connect(root / "queue.db") as db:
                job_id = enqueue(db, pdf, "drive-id-pause")
                self.assertIsNone(claim(db, "worker-a", controls))
                self.assertEqual(claim(db, "worker-b", controls)["id"], job_id)

    def test_unique_claim_and_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "sample.pdf"
            pdf.write_bytes(b"%PDF-1.4\n")
            with connect(root / "queue.db") as db:
                job_id = enqueue(db, pdf, "drive-id-1")
                self.assertEqual(job_id, enqueue(db, pdf, "drive-id-1"))
                self.assertEqual(claim(db, "worker-a")["id"], job_id)
                self.assertIsNone(claim(db, "worker-b"))
                self.assertIsNotNone(active_job(db, job_id, "worker-a"))
                db.execute("UPDATE jobs SET lease_until=? WHERE id=?", (int(time.time()) - 1, job_id))
                db.commit()
                self.assertEqual(claim(db, "worker-b")["id"], job_id)
                self.assertIsNone(active_job(db, job_id, "worker-a"))
                self.assertIsNotNone(active_job(db, job_id, "worker-b"))

    def test_http_job_round_trip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "sample.pdf"
            pdf.write_bytes(b"%PDF-1.4\n")
            database = root / "queue.db"
            with connect(database) as db:
                job_id = enqueue(db, pdf, "drive-id-2")
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(database, root / "results", "x" * 40))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"

                def call(path, value=None):
                    body = json.dumps(value).encode() if value is not None else None
                    request = urllib.request.Request(base + path, body, {"Authorization": "Bearer " + "x" * 40,
                                                                        "Content-Type": "application/json"})
                    with urllib.request.urlopen(request) as response:
                        return response.read()

                call("/v1/register", {"worker": "test-worker", "capabilities": {
                    "cpu_threads": 16, "gpu_name": "Test GPU", "gpu_memory_mb": 8192, "backend": "gpu"}})
                claimed = json.loads(call("/v1/claim", {"worker": "test-worker"}))
                self.assertEqual(claimed["job"]["id"], job_id)
                self.assertEqual(call(f"/v1/jobs/{job_id}/input"), pdf.read_bytes())
                call(f"/v1/jobs/{job_id}/complete", {"worker": "test-worker", "text": "Hello OCR", "duration_seconds": 1.2})
                self.assertEqual(json.loads(call("/v1/status"))["completed"], 1)
                workers = json.loads(call("/v1/workers"))["workers"]
                self.assertEqual(workers[0]["completed"], 1)
                self.assertEqual(workers[0]["gpu_memory_mb"], 8192)
                self.assertEqual((root / "results" / f"{job_id}.txt").read_text(), "Hello OCR")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
