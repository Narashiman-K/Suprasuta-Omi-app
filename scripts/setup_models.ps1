# Downloads the speech models into runtime\models (all on D:). Safe to re-run.
$ErrorActionPreference = 'Stop'
$R = Split-Path -Parent $PSScriptRoot
$T = "$R\runtime"; $M = "$T\models"
New-Item -ItemType Directory -Force $M | Out-Null
$env:UV_CACHE_DIR = "$T\cache\uv"; $env:VIRTUAL_ENV = "$T\venv"; $env:HF_HOME = "$T\cache\hf"
& "$T\bin\uv.exe" pip install transformers accelerate indic-transliteration
$ProgressPreference = 'SilentlyContinue'
$base = 'https://github.com/k2-fsa/sherpa-onnx/releases/download'
$files = @{
  'silero_vad.onnx' = "$base/asr-models/silero_vad.onnx"
  'segmentation.tar.bz2' = "$base/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
  'speaker_embedding.onnx' = "$base/speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
}
foreach ($k in $files.Keys) {
  if (-not (Test-Path "$M\$k")) { Write-Host "Downloading $k"; Invoke-WebRequest $files[$k] -OutFile "$M\$k" }
}
if (-not (Test-Path "$M\sherpa-onnx-pyannote-segmentation-3-0")) { tar -xjf "$M\segmentation.tar.bz2" -C "$M" }
Write-Host 'Downloading Whisper large-v3-turbo (about 1.6 GB)'
& "$T\venv\Scripts\python.exe" -c "from huggingface_hub import snapshot_download as s; print(s('openai/whisper-large-v3-turbo', allow_patterns=['*.json','*.safetensors','*.txt']))"
Write-Host 'MODELS READY'
