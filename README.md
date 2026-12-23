# Distributed RAGFlow OCR

A server-managed queue for processing scanned PDFs on several computers. The server owns jobs and results; workers request a job when ready, so faster machines naturally complete more jobs. An interrupted job returns to the queue when its lease expires.

The project provides the queue, a portable node connector, a GPU-capable OCR worker, and an optional Google Drive to RAGFlow bridge. No account credentials or documents belong in this repository.

## One file on any PC

Copy [`node.py`](node.py) to any Windows or Linux PC on the server's network and run `py node.py` on Windows or `python3 node.py` on Linux. The first run creates a dedicated SSH key and prints **only the public key** for the server administrator to authorize. Run the same file again after authorization. It then downloads the public worker code, installs an isolated OCR runtime, opens an outbound SSH tunnel, detects GPU/CPU, and connects to the server. The server owns the queue and tracks each node's hardware and progress. No incoming connection or known IP is needed on the PC. The server's dedicated `ocr-node` account permits only SFTP and forwarding to the OCR coordinator; it has no administrative shell.

Python 3.11+ and OpenSSH Client are the only prerequisites for the one-file connector. An NVIDIA driver is needed for GPU OCR; otherwise the connector uses CPU. Installation downloads several gigabytes. The node's private key and server token stay in its local application data directory and are never published.

## Requirements

- Python 3.11 or newer on the server and each worker.
- Workers: PyTorch and torchvision with CUDA support, then `pip install -r requirements-worker.txt`. On Windows, install PyTorch first using the [official CUDA selector](https://pytorch.org/get-started/locally/).
- The server needs only Python's standard library for the queue.
- An SSH connection from each worker to the server. The coordinator listens on `127.0.0.1`, never on a public interface.

For manual setup from a full clone on Windows 11, run `powershell -ExecutionPolicy Bypass -File .\setup-windows.ps1`. This creates an isolated environment and verifies that PyTorch sees the GPU.

## Start the coordinator

```sh
python server.py --database /srv/ocr/queue.db --results /srv/ocr/results --token-file /srv/ocr/token
```

The token file must contain a random secret readable only by the service account. The server binds to `127.0.0.1:18765` by default. Queue a PDF already present on the server:

To enable persistent pause controls per worker, add `--controls /srv/ocr/control/workers.json`. The file is a JSON object keyed by worker ID, for example `{"workstation-1": false}`. A paused worker stays connected and reports its status but receives no new jobs. A job already in progress finishes before the pause takes effect.

```sh
python server.py enqueue --database /srv/ocr/queue.db --file /srv/ocr/staging/example.pdf --source-id example
python server.py status --database /srv/ocr/queue.db
```

## Connect a worker

Create an SSH tunnel from the worker computer:

```sh
ssh -N -L 18765:127.0.0.1:18765 user@your-server
```

Copy the server token into a private file on the worker, then start:

```sh
python worker.py --server http://127.0.0.1:18765 --token-file ./token --worker-id workstation-1
```

Start the same worker on another computer with a different `--worker-id`. Use `--once` for a single-job test. Workers with a CUDA-enabled PyTorch use their GPU; `--cpu` is available for a CPU comparison. Each PDF page is checked for extractable text before OCR, so searchable PDFs do not consume GPU time.

For a worker that reconnects automatically, use `launcher.py`. It opens the SSH tunnel and restarts the worker if the connection drops:

```sh
python launcher.py --ssh-target user@your-server --token-file ./token \
  --worker-id workstation-1 --model-dir ./models --log-file ./worker.log
```

The SSH key must already work without an interactive password prompt. On Windows, this command can be run at user logon through Task Scheduler. Use a distinct worker ID and private token file on each computer.

The server stores one UTF-8 `.txt` file per completed job in its results directory. Use `--model-dir` to keep downloaded EasyOCR models in a persistent location. A job is leased for 30 minutes and renewed by the worker every 20 seconds while processing.

## Web monitor

`monitor.py` and `monitor.html` provide a dashboard for import progress, errors, connected workers, queue stages and disk pressure. The monitor reads the inventory and import-state files, so its percentage means **delivered to RAGFlow**, not necessarily finished indexing. It can pause or resume each worker through the controls JSON file. The worker releases its OCR model from GPU memory while paused. The page polls every 5 seconds, refreshes immediately when brought back into view, and retries a timed-out request automatically; server snapshots are cached for up to 8 seconds.

`monitor.compose.yaml` is the ProArteLab deployment example. Update its bind mounts for your own inventory, state files and disks. Expose the monitor only behind an authenticated reverse proxy that sets `X-ProArte-Role: admin`; the service does not publish a host port. The queue directory is writable because SQLite needs to create its WAL shared-memory file, but the monitor's only write operation changes the controls JSON. Configure the coordinator with the same controls file, and start the worker launcher at login or boot to keep it connected while paused.

## Optional Drive to RAGFlow bridge

`drive_bridge.py` reads an existing JSONL Drive inventory, a private OAuth refresh-token file, and a RAGFlow API key. It downloads candidate PDFs to server staging. PDFs with selectable text go directly to RAGFlow; scanned PDFs are queued for workers. The bridge keeps its own JSON state so repeated runs do not duplicate documents. Run it periodically through your service manager; its settings and secret paths are command-line arguments, not repository files.

```sh
python drive_bridge.py \
  --inventory /private/drive/eligible-files.jsonl \
  --legacy-state /private/drive/indexed.json \
  --gpu-state /private/ocr/gpu-indexed.json \
  --scan-state /private/ocr/scan-state.json \
  --database /private/ocr/queue.db \
  --staging /private/ocr/staging \
  --results /private/ocr/results \
  --oauth /private/drive/oauth.json \
  --ragflow-key /private/ragflow/api-key \
  --links /private/drive/drive-links.json \
  --dataset YOUR_DATASET_ID
```

Install `requests` on the server and `pdftotext` from Poppler before running the bridge. The `legacy-state` file is optional in a new deployment; it lets the bridge avoid documents already imported by another process. If that other process is still running, configure it to skip IDs present in `gpu-indexed.json` as well.

## Scope and licensing

This repository contains generic queue and OCR code. It does not contain Google Drive OAuth credentials, RAGFlow API keys, private files, or a public network endpoint. The source is publicly visible and licensed for noncommercial use under PolyForm Noncommercial 1.0.0. This restriction means it is **source-available, not OSI open source**.
