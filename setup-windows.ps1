param(
    [string]$PythonVersion = '3.11'
)

$ErrorActionPreference = 'Stop'
$venv = Join-Path $PSScriptRoot '.venv'
$python = Join-Path $venv 'Scripts\python.exe'

if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    throw 'Python Launcher (py) is missing. Install Python 3.11 first.'
}
if (-not (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) {
    throw 'NVIDIA driver or nvidia-smi is missing.'
}

& py "-$PythonVersion" -m venv $venv
if ($LASTEXITCODE -ne 0) { throw 'Could not create Python environment.' }
& $python -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw 'Could not upgrade pip.' }
& $python -m pip install 'torch==2.11.0+cu128' 'torchvision==0.26.0+cu128' --extra-index-url https://download.pytorch.org/whl/cu128
if ($LASTEXITCODE -ne 0) { throw 'Could not install CUDA-enabled PyTorch.' }
& $python -m pip install -r (Join-Path $PSScriptRoot 'requirements-worker.txt')
if ($LASTEXITCODE -ne 0) { throw 'Could not install OCR dependencies.' }
& $python -c 'import torch; assert torch.cuda.is_available(), "CUDA is unavailable"; print(torch.cuda.get_device_name(0))'
if ($LASTEXITCODE -ne 0) { throw 'PyTorch cannot use the NVIDIA GPU on this computer.' }

Write-Output "Worker environment is ready: $venv"
