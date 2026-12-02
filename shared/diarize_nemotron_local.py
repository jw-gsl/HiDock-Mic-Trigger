"""CPU Nemotron via native Transformers, independent of the CUDA/NeMo service."""
from __future__ import annotations

import os
import time
from pathlib import Path

MODEL_ID = "nvidia/Nemotron-3-Diarization"


def load_model(model_path, *, download=False):
    import torch
    from transformers import AutoModelForAudioFrameClassification, AutoProcessor

    torch.set_num_threads(min(8, os.cpu_count() or 1))
    source = MODEL_ID if download else str(model_path)
    options = {} if download else {"local_files_only": True}
    processor = AutoProcessor.from_pretrained(source, **options)
    model = AutoModelForAudioFrameClassification.from_pretrained(source, **options).to("cpu").eval()
    return processor, model


def predict(audio, processor, model):
    import torch

    inputs = processor(audio, sampling_rate=16000).to(model.device, dtype=model.dtype)
    started = time.monotonic()
    with torch.inference_mode():
        logits = model(**inputs).logits
    rows = processor.extract_speaker_dict(logits, inputs.attention_mask)[0]
    return {
        "turns": [{"start": float(row["Start"]), "end": float(row["End"]),
                   "speaker": f"speaker_{row['Speaker']}"} for row in rows],
        "inference_s": round(time.monotonic() - started, 2),
    }


def prepare(model_path):
    """Download once and exercise real inference before declaring readiness."""
    import numpy as np

    processor, model = load_model(model_path, download=True)
    predict(np.zeros(16000, dtype=np.float32), processor, model)
    Path(model_path).mkdir(parents=True, exist_ok=True)
    processor.save_pretrained(model_path)
    model.save_pretrained(model_path)


def diarize(audio_path, whisper_segments, n_speakers=None, calendar_context=None, **_options):
    from shared.audio_utils import load_audio
    from shared.diarization_runtime import runtime_root
    from shared.diarize_nemotron import format_result

    audio = load_audio(audio_path, sr=16000)
    processor, model = load_model(runtime_root("nemotron_local") / "model")
    response = predict(audio, processor, model)
    return format_result(audio_path, audio, whisper_segments, response, n_speakers,
                         calendar_context, backend="nemotron_local")
