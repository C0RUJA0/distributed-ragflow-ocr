"""One-command portable node: pair, prepare OCR, and connect to the server.

Run this file on any Windows or Linux PC with Python 3.11+ and OpenSSH Client.
The first run prints a public key for one-time authorization on the server.
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

REPOSITORY = "https://github.com/C0RUJA0/distributed-ragflow-ocr/archive/refs/heads/main.zip"
FILES = ("worker.py", "launcher.py", "requirements-worker.txt")


def run(*args: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=check, text=True, **kwargs)


def workspace_default() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ProArteLabOCRNode"
    return Path.home() / ".local" / "share" / "proartelab-ocr-node"


def ssh_args(key: Path) -> list[str]:
    return ["-F", "none", "-i", str(key), "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new"]


def pair(target: str, work: Path) -> bool:
    if not shutil.which("ssh") or not shutil.which("ssh-keygen") or not shutil.which("scp"):
        raise RuntimeError("OpenSSH Client is required (ssh, ssh-keygen, scp)")
    key = work / "node_ed25519"
    if not key.exists():
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key))
    result = run("ssh", *ssh_args(key), "-o", "ConnectTimeout=8", target, "true",
                 check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
    if result.returncode == 0:
        return True
    print("\nEste computador precisa ser autorizado uma vez no servidor.")
    print("Envie somente esta chave PÚBLICA ao administrador:\n")
    print(key.with_suffix(".pub").read_text().strip())
    print("\nDepois de autorizada, execute este mesmo arquivo novamente.")
    return False


def refresh_code(work: Path):
    archive = work / "source.zip"
    with urllib.request.urlopen(REPOSITORY, timeout=60) as response, archive.open("wb") as target:
        shutil.copyfileobj(response, target)
    with zipfile.ZipFile(archive) as source:
        for name in FILES:
            matches = [item for item in source.namelist() if item.endswith("/" + name)]
            if len(matches) != 1:
                raise RuntimeError(f"File {name} is missing from project archive")
            (work / name).write_bytes(source.read(matches[0]))
    archive.unlink()


def gpu_choice() -> tuple[str, str, str]:
    result = run("nvidia-smi", "--query-gpu=compute_cap,driver_version,name", "--format=csv,noheader",
                 check=False, capture_output=True) if shutil.which("nvidia-smi") else None
    if not result or result.returncode != 0 or not result.stdout.strip():
        return "cpu", "2.11.0+cpu", "0.26.0+cpu"
    first = result.stdout.splitlines()[0]
    try:
        capability, driver, name = [part.strip() for part in first.split(",", 2)]
        major = int(driver.split(".")[0])
        compute = float(capability)
    except (ValueError, IndexError):
        return "cpu", "2.11.0+cpu", "0.26.0+cpu"
    if compute < 5.0:
        print(f"GPU {name} uses an older architecture; using CPU OCR on this node.")
        return "cpu", "2.11.0+cpu", "0.26.0+cpu"
    if major >= 570:
        print(f"GPU detected: {name}; installing CUDA 12.8 runtime.")
        return "cu128", "2.11.0+cu128", "0.26.0+cu128"
    if major >= 520:
        print(f"GPU detected: {name}; installing CUDA 11.8 runtime.")
        return "cu118", "2.7.1+cu118", "0.22.1+cu118"
    print(f"NVIDIA driver {driver} is too old for this node's PyTorch packages; using CPU OCR.")
    return "cpu", "2.11.0+cpu", "0.26.0+cpu"


def prepare_python(work: Path, platform_tag: str, torch_version: str, vision_version: str) -> Path:
    venv = work / ".venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    marker = work / "installed-runtime.txt"
    version = f"{platform_tag} {torch_version} {vision_version} easyocr-1.7.2"
    if python.exists() and marker.exists() and marker.read_text().strip() == version:
        return python
    if not python.exists():
        run(sys.executable, "-m", "venv", str(venv))
    run(str(python), "-m", "pip", "install", "--upgrade", "pip")
    run(str(python), "-m", "pip", "install", f"torch=={torch_version}",
        f"torchvision=={vision_version}", "--extra-index-url", f"https://download.pytorch.org/whl/{platform_tag}")
    run(str(python), "-m", "pip", "install", "-r", str(work / "requirements-worker.txt"))
    check = run(str(python), "-c", "import torch; print(torch.cuda.is_available())", capture_output=True)
    if platform_tag != "cpu" and check.stdout.strip() != "True":
        raise RuntimeError("GPU runtime installed, but PyTorch cannot access the GPU. Update the NVIDIA driver.")
    marker.write_text(version + "\n")
    return python


def fetch_token(target: str, work: Path):
    token = work / "server-token"
    if token.is_file() and len(token.read_text().strip()) >= 32:
        return token
    key = work / "node_ed25519"
    run("scp", *ssh_args(key), f"{target}:/mnt/homelab-data/apps/distributed-ragflow-ocr/private/token", str(token))
    if os.name != "nt":
        token.chmod(0o600)
    if len(token.read_text().strip()) < 32:
        raise RuntimeError("Server token is invalid")
    return token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default="proartelab@192.168.1.21")
    parser.add_argument("--workdir", type=Path, default=workspace_default())
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or newer is required")
    work = args.workdir.expanduser().resolve()
    work.mkdir(parents=True, exist_ok=True)
    print(f"Node: {platform.node()} | {platform.system()} | {os.cpu_count()} CPU threads")
    if not pair(args.server, work):
        return 2
    refresh_code(work)
    platform_tag, torch_version, vision_version = gpu_choice()
    python = prepare_python(work, platform_tag, torch_version, vision_version)
    token = fetch_token(args.server, work)
    print(f"Node ready ({platform_tag}). The server controls the job queue.")
    if args.prepare_only:
        return 0
    return run(str(python), str(work / "launcher.py"), "--ssh-target", args.server,
               "--identity-file", str(work / "node_ed25519"), "--token-file", str(token),
               "--worker-id", platform.node().lower(), "--model-dir", str(work / "models"),
               "--log-file", str(work / "worker.log")).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        print(f"Node setup failed: {error}", file=sys.stderr)
        raise SystemExit(1)
