"""Isolated local diarizer environments: install explicitly, infer offline.

NeMo Sortformer and native Transformers Nemotron need incompatible library
versions. They must never be installed into the transcription interpreter.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

RUNTIME_VERSION = 1
PACKAGES = {
    "nemotron_local": ["torch==2.14.1", "transformers==5.19.0", "librosa==0.11.0",
                       "numpy", "scipy", "soundfile", "onnxruntime"],
    "sortformer": ["nemo-toolkit==2.5.3", "torch==2.11.0", "torchaudio==2.11.0",
                   "lightning==2.4.0", "pytorch-lightning==2.4.0", "transformers==4.53.3",
                   "tokenizers==0.21.4", "huggingface-hub==0.36.2", "datasets==3.6.0",
                   "nv_one_logger_core==2.3.1", "nv_one_logger_training_telemetry==2.3.1",
                   "nv_one_logger_pytorch_lightning_integration==2.3.1", "StrEnum==0.4.15",
                   "overrides==7.7.0", "toml==0.10.2", "ml_dtypes==0.6.0", "onnx==1.22.0", "numpy==2.5.4",
                   "hydra-core==1.3.7", "fiddle==0.3.0", "braceexpand==0.1.7", "webdataset==1.0.2",
                   "ijson==3.6.0", "editdistance==0.8.1", "lhotse==1.33.0", "cloudpickle==3.1.2",
                   "wandb==0.30.0", "sentencepiece==0.2.2", "text-unidecode==1.3", "g2p-en==2.1.0",
                   "inflect==7.5.0", "pyannote.core==6.0.1", "pyannote.metrics==4.1", "einops==0.8.2",
                   "jiwer==4.0.0", "matplotlib==3.11.2", "texterrors==1.1.9", "ipython==9.17.1",
                   "onnxruntime==1.31.0", "librosa==1.0.0", "soundfile", "scipy"],
}


def runtime_root(backend):
    if backend not in PACKAGES:
        raise ValueError(f"Unknown local diarizer: {backend}")
    return Path.home() / "HiDock" / "Model Runtimes" / backend


def runtime_python(backend):
    root = runtime_root(backend) / "venv"
    return root / ("Scripts/python.exe" if os.name == "nt" else "bin/python3")


def available(backend):
    root = runtime_root(backend)
    try:
        marker = json.loads((root / "ready.json").read_text())
        weights_present = ((root / "model.nemo").is_file() if backend == "sortformer" else
                           (root / "model" / "config.json").is_file()
                           and any((root / "model").glob("*.safetensors")))
        return (runtime_python(backend).is_file() and weights_present
                and marker == {"version": RUNTIME_VERSION, "packages": PACKAGES[backend]})
    except (OSError, ValueError):
        return False


def _environment(*, offline=True):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    env["TOKENIZERS_PARALLELISM"] = "false"
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    env.pop("HIDOCK_NEMOTRON_TOKEN", None)
    env.pop("HIDOCK_NEMOTRON_ENDPOINT", None)
    if offline:
        env["HF_HUB_OFFLINE"] = "1"
        env["TRANSFORMERS_OFFLINE"] = "1"
        env["HIDOCK_MODELS_OFFLINE"] = "1"
    else:
        env.pop("HF_HUB_OFFLINE", None)
        env.pop("TRANSFORMERS_OFFLINE", None)
        env.pop("HIDOCK_MODELS_OFFLINE", None)
    return env


def _base_python():
    if sys.version_info >= (3, 12):
        return sys.executable
    for name in ("python3.13", "python3.12"):
        candidate = shutil.which(name)
        if candidate:
            return candidate
    raise RuntimeError("Local diarization needs Python 3.12 or newer installed on this Mac")


def install(backend):
    """Install weights and verify inference; failed installs cannot look ready."""
    root = runtime_root(backend)
    root.mkdir(parents=True, exist_ok=True)
    (root / "ready.json").unlink(missing_ok=True)
    subprocess.run([_base_python(), "-m", "venv", str(root / "venv")], check=True)
    python = str(runtime_python(backend))
    subprocess.run([python, "-m", "pip", "install", *PACKAGES[backend]],
                   check=True, stdout=sys.stderr)
    subprocess.run([python, "-m", "shared.diarization_worker", "prepare", backend],
                   check=True, env=_environment(offline=False), stdout=sys.stderr)
    subprocess.run([python, "-m", "shared.diarization_worker", "check", backend],
                   check=True, env=_environment(), stdout=sys.stderr)
    marker = root / "ready.tmp"
    marker.write_text(json.dumps({"version": RUNTIME_VERSION, "packages": PACKAGES[backend]}))
    marker.replace(root / "ready.json")


def delete(backend):
    root = runtime_root(backend)
    if not root.exists():
        return False
    shutil.rmtree(root)
    return True


def _context_json(context):
    return dataclasses.asdict(context) if context is not None else None


def _json_default(value):
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def diarize(backend, audio_path, segments, n_speakers=None, calendar_context=None, **options):
    if not available(backend):
        raise RuntimeError(f"{backend} local runtime is not installed; install it in Models")
    with tempfile.TemporaryDirectory(prefix="hidock-diarize-") as directory:
        request = Path(directory) / "request.json"
        output = Path(directory) / "result.json"
        request.write_text(json.dumps({"audio_path": str(audio_path), "segments": segments,
                                     "n_speakers": n_speakers, "context": _context_json(calendar_context),
                                     "options": options}, default=_json_default))
        result = subprocess.run(
            [str(runtime_python(backend)), "-m", "shared.diarization_worker", "run", backend,
             str(request), str(output)], check=False, env=_environment(), capture_output=True, text=True,
            timeout=7200,
        )
        if result.returncode:
            # Keep transcript contents and identity-match logs out of exception metadata.
            log = runtime_root(backend) / "last-error.log"
            with log.open("w") as handle:
                os.chmod(log, 0o600)
                handle.write((result.stderr + result.stdout)[-128_000:])
            raise RuntimeError(f"{backend} local inference failed (exit {result.returncode}); see {log}")
        return json.loads(output.read_text())
