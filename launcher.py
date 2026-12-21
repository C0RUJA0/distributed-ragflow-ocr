"""Keep an SSH tunnel and OCR worker running on Windows or Linux."""
from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import time
from pathlib import Path


def wait_port(port: int, tunnel: subprocess.Popen, seconds: int = 15) -> bool:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if tunnel.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-target", required=True, help="SSH user@server")
    parser.add_argument("--identity-file", type=Path, help="Dedicated SSH key for this node")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--log-file", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()
    args.log_file.parent.mkdir(parents=True, exist_ok=True)
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with args.log_file.open("a", encoding="utf-8", buffering=1) as log:
        while True:
            ssh = ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
                "-L", f"{args.port}:127.0.0.1:{args.port}"]
            if args.identity_file:
                ssh.extend(["-F", "none", "-i", str(args.identity_file),
                            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none"])
            ssh.append(args.ssh_target)
            tunnel = subprocess.Popen(ssh, stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=hidden)
            try:
                if wait_port(args.port, tunnel):
                    print("Tunnel ready; starting worker", file=log, flush=True)
                    worker = subprocess.Popen([
                        sys.executable, str(Path(__file__).with_name("worker.py")),
                        "--server", f"http://127.0.0.1:{args.port}",
                        "--token-file", str(args.token_file),
                        "--worker-id", args.worker_id,
                        "--model-dir", str(args.model_dir),
                    ], stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=hidden)
                    try:
                        worker.wait()
                    except KeyboardInterrupt:
                        worker.terminate()
                        worker.wait(timeout=5)
                        raise
                    print(f"Worker exited with code {worker.returncode}; reconnecting", file=log, flush=True)
                else:
                    print("SSH tunnel unavailable; retrying", file=log, flush=True)
            finally:
                if tunnel.poll() is None:
                    tunnel.terminate()
                    try:
                        tunnel.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        tunnel.kill()
            time.sleep(5)


if __name__ == "__main__":
    main()
