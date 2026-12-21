# Distributed RAGFlow OCR

A server-managed queue for processing scanned PDFs on several computers. The server owns jobs and results; workers request a job when ready, so faster machines naturally complete more jobs. An interrupted job returns to the queue when its lease expires.

The project currently provides the queue and GPU-capable OCR worker. An integration with a document source and RAGFlow can read completed `.txt` files from the result directory. No account credentials or documents belong in this repository.

## Requirements

- Python 3.11 or newer on the server and each worker.
- Workers: PyTorch and torchvision with CUDA support, then `pip install -r requirements-worker.txt`. On Windows, install PyTorch first using the [official CUDA selector](https://pytorch.org/get-started/locally/).
- The server needs only Python's standard library for the queue.
- An SSH connection from each worker to the server. The coordinator listens on `127.0.0.1`, never on a public interface.

## Start the coordinator

```sh
python server.py --database /srv/ocr/queue.db --results /srv/ocr/results --token-file /srv/ocr/token
```

The token file must contain a random secret readable only by the service account. The server binds to `127.0.0.1:18765` by default. Queue a PDF already present on the server:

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

The server stores one UTF-8 `.txt` file per completed job in its results directory. Use `--model-dir` to keep downloaded EasyOCR models in a persistent location. A job is leased for 30 minutes and renewed by the worker every 20 seconds while processing.

## Scope and licensing

This repository contains generic queue and OCR code. It does not contain Google Drive OAuth credentials, RAGFlow API keys, private files, or a public network endpoint. The source is publicly visible and licensed for noncommercial use under PolyForm Noncommercial 1.0.0. This restriction means it is **source-available, not OSI open source**.
