"""Model download management for shared speech processing modules.

Handles downloading and caching models used for speech processing:
- Silero VAD for voice activity detection
- TitaNet speaker embedding for neural speaker identification
- Whisper for speech recognition (managed by the app, cataloged here)
"""
from __future__ import annotations

import json
import os
import hashlib
import ssl
import sys
import urllib.request
from pathlib import Path

MODELS_DIR = Path.home() / "HiDock" / "Speech-to-Text"

# Silero VAD — lightweight voice activity detection (~2MB)
SILERO_VAD_FILENAME = "silero_vad.onnx"
SILERO_VAD_URL = (
    "https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx"
)

# Speaker embedding models — configurable (from minutes v0.10.0)
# Licence provenance for speaker-embedding models.
#
# This matters in a way it does not for most model choices: the strongest model
# available here (ReDimNet2-B6 `vb2+vox2`) is trained on VoxBlink2 and carries
# CC BY-NC-SA 4.0, so it is fine for personal local use and must never ship in a
# distributed build. Recording that per model — rather than in a doc someone has
# to remember to read — is what lets the app tell the user which choice is safe.
#
# `distributable` is the field to check before shipping. `licence_source` cites
# where the claim comes from; anything unverified says so rather than guessing.
SPEAKER_EMBED_LICENCES = {
    "redimnet2_b6": {
        "licence": "CC BY-NC-SA 4.0 (VoxBlink2-derived checkpoint; code is MIT)",
        "distributable": False,
        "notes": "Local benchmark/review/personal use only. Strongest measured "
                 "separation on this user's data.",
        "licence_source": "docs/BAKEOFF-redimnet2-vs-wespeaker-2026-07-25.md",
    },
    # Its own description already stated CC BY-NC-SA, but the licence registry
    # had no entry — so with the badge reading `distributable`, the model would
    # have shown *no* warning while being non-distributable. Silence has to mean
    # "unverified", never "safe", so a known restriction must be recorded here.
    "wespeaker_w2vbert2": {
        "licence": "CC BY-NC-SA 4.0 (Meta w2v-bert-2.0 + Adapter-MFA)",
        "distributable": False,
        "notes": "Non-commercial. Benchmark and personal local use only; must "
                 "never ship in a distributed build.",
        "licence_source": "Model card at https://huggingface.co/facebook/w2v-bert-2.0",
    },
    "wespeaker_resnet293": {
        "licence": "CC BY 4.0 (VoxCeleb-trained)",
        "distributable": True,
        "notes": "The bake-off names the VoxCeleb-trained class (ResNet221-LM or "
                 "CAM++) as the shippable alternative; ResNet293-LM is the same "
                 "class. Confirm the specific checkpoint's terms before shipping.",
        "licence_source": "docs/BAKEOFF-redimnet2-vs-wespeaker-2026-07-25.md",
    },
    "campp": {
        "licence": "CC BY 4.0 (3D-Speaker CAM++)",
        "distributable": True,
        "notes": "Named in the bake-off as a shippable alternative.",
        "licence_source": "docs/BAKEOFF-redimnet2-vs-wespeaker-2026-07-25.md",
    },
    "titanet": {
        "licence": None,
        "distributable": None,
        "notes": "Unverified — NeMo TitaNet Small via sherpa-onnx. Measured as "
                 "saturated on this user's data (every enrolled voice 0.97-0.99 "
                 "against any speaker), so it is a poor naming choice regardless.",
        "licence_source": None,
    },
    "eres2net": {
        "licence": None,
        "distributable": None,
        "notes": "Unverified.",
        "licence_source": None,
    },
    "wavlm_base_plus_sv": {
        "licence": None,
        "distributable": None,
        "notes": "Unverified.",
        "licence_source": None,
    },
}


def speaker_embed_licence(model_key: str) -> dict:
    """Licence facts for a speaker-embedding model.

    An unknown model is reported as unverified rather than assumed safe: for a
    shipping decision, "we do not know" and "it is fine" must not look alike.
    """
    return SPEAKER_EMBED_LICENCES.get(model_key) or {
        "licence": None,
        "distributable": None,
        "notes": "Unverified — not in the licence registry.",
        "licence_source": None,
    }


SPEAKER_EMBED_MODELS = {
    "titanet": {
        "filename": "speaker_embedding.onnx",
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/nemo_en_titanet_small.onnx",
        "dim": 192,
        "description": "NeMo TitaNet Small (192-dim, mel-spectrogram input)",
    },
    "campp": {
        "filename": "campp_speaker.onnx",
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
        "dim": 192,
        "description": "3D-Speaker CAM++ (192-dim, time-major mel-spectrogram input)",
    },
    "eres2net": {
        "filename": "eres2net_large_speaker.onnx",
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2net_large_sv_zh-cn_3dspeaker_16k.onnx",
        "dim": 512,
        "description": "3D-Speaker ERes2Net Large (512-dim, time-major mel-spectrogram input)",
    },
    "wespeaker_resnet293": {
        "filename": "wespeaker_voxceleb_resnet293_lm.onnx",
        "url": "https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet293-LM/resolve/main/voxceleb_resnet293_LM.onnx?download=true",
        "dim": 256,
        "sha256": "dbb1ccc7754caff552ebc46347a51aaee2669bb24efc740e665d1a1133d20e98",
        "description": "WeSpeaker ResNet293-LM (256-dim, Kaldi fbank input, English VoxCeleb)",
    },
    "wavlm_base_plus_sv": {
        "filename": "wavlm-base-plus-sv",
        "url": "https://huggingface.co/microsoft/wavlm-base-plus-sv",
        "dim": 512,
        "description": "Microsoft WavLM Base Plus SV (512-dim, raw 16 kHz waveform input)",
    },
}

# Default model — can be changed via config
SPEAKER_EMBED_MODEL = "titanet"
SPEAKER_EMBED_FILENAME = SPEAKER_EMBED_MODELS[SPEAKER_EMBED_MODEL]["filename"]
SPEAKER_EMBED_URL = SPEAKER_EMBED_MODELS[SPEAKER_EMBED_MODEL]["url"]

# ── Model Registry ──────────────────────────────────────────────────────────

"""Model registry keyed by registry_key, with per-model metadata.

Each entry declares which `stage` of the pipeline it belongs to, so the
Model Manager UI can group them. Stages:
  - "transcription" — speech → text (Whisper, Parakeet)
  - "diarization" — who spoke when (built-in lite pipeline, Sortformer)
  - "vad" — where is speech vs silence (Silero)
  - "voice_library" — identify known speakers across recordings (TitaNet)

For stages with alternatives (transcription, diarization), the active
backend is persisted in pipeline_backends.json and read at runtime.
The `active` field is NOT hardcoded here any more; it's derived.

Model flavours:
  - Downloadable (`filename` + `url` + `size_mb`): a file we fetch.
  - Built-in (`built_in: True`): code-only, no download, always available.
  - NeMo-managed (`nemo_model: True`): weights fetched by NeMo on first
    use, but we still need to install nemo-toolkit before it works.
"""
MODEL_REGISTRY = {
    "whisper": {
        "name": "Whisper large-v3-turbo",
        "filename": "ggml-large-v3-turbo-q5_0.bin",
        "url": "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin",
        "size_mb": 547,
        "required": True,
        "stage": "transcription",
        "stage_label": "Transcription (Speech → Text)",
        "category": "pipeline",
        "backend_key": "whisper",
        "description": "OpenAI Whisper large-v3-turbo, 99 languages. Reliable and multilingual; slower than Parakeet on English-only meetings.",
    },
    "parakeet": {
        "name": "Parakeet TDT 0.6B v2 (MLX)",
        # Managed by parakeet-mlx via HuggingFace hub cache, not MODELS_DIR.
        # filename is informational for the UI; actual weights live under
        # ~/.cache/huggingface/hub/ and are pulled on first transcription.
        "filename": "mlx-community--parakeet-tdt-0.6b-v2",
        "url": "https://huggingface.co/mlx-community/parakeet-tdt-0.6b-v2",
        "size_mb": 1200,
        "required": False,
        "platform": "darwin-arm64",
        "managed_externally": True,
        # The managing package — importable when the user has installed
        # parakeet-mlx; used as the "installed" signal in get_model_status.
        "pip_import_name": "parakeet_mlx",
        "stage": "transcription",
        "stage_label": "Transcription (Speech → Text)",
        "category": "pipeline",
        "backend_key": "parakeet",
        "experimental": True,
        "description": "NVIDIA Parakeet TDT 0.6B v2 via MLX. English only, ~60× real-time on Apple Silicon. Tops the English ASR leaderboard. Attribution: CC-BY-4.0.",
    },
    "silero_vad": {
        "name": "Silero VAD",
        "filename": "silero_vad.onnx",
        "url": "https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx",
        "size_mb": 2,
        "required": False,
        "stage": "vad",
        "stage_label": "Voice Activity Detection",
        "category": "supporting",
        # Who consumes this stage — shown in the UI so the user knows
        # why it's needed and when it becomes dead weight. If the user
        # picks Sortformer for diarization, Silero becomes unused.
        "used_by": "Built-in Lite diarizer (not used by Sortformer)",
        "backend_key": "silero",
        "description": "Neural voice activity detection. Identifies speech segments with high accuracy. The Lite diarizer has been tuned around this model and its threshold.",
    },
    # TEN VAD — from the TEN Framework (agora-io). Smaller than Silero
    # (~306 KB vs 2 MB) with reportedly sharper segment boundaries.
    # Distributed as a pip package `ten-vad` with the ONNX model
    # bundled inside. Added as an alternative so users can experiment;
    # currently the Lite diarizer assumes Silero output characteristics,
    # so swapping to TEN VAD needs a small pipeline tweak before
    # recordings work end-to-end (tracked: plumb selected VAD backend
    # into diarize_lite.detect_speech_segments).
    "ten_vad": {
        "name": "TEN VAD",
        "stage": "vad",
        "stage_label": "Voice Activity Detection",
        "category": "supporting",
        "used_by": "Built-in Lite diarizer (not used by Sortformer)",
        "backend_key": "ten",
        "nemo_model": False,
        # Treated like a pip-installed dependency — no separate model
        # download needed because the ONNX weights ship inside the
        # package. Reuse the nemo_model install plumbing by setting
        # pip_package; `installed` check reads nemo-style import.
        "pip_package": "ten-vad",
        "pip_import_name": "ten_vad",
        "size_mb": 1,  # package ships 306 KB model + tiny Python wrapper
        "experimental": True,
        "description": "TEN Framework VAD (CC-BY-4.0 model weights). 306 KB bundled ONNX — much smaller than Silero. Reports sharper segment boundaries on fast speaker turns. Installs via `pip install ten-vad`.",
    },
    # Our current diarization pipeline (diarize_lite.py). Built-in means
    # it's always available with no download — the UI still lists it so
    # the user can compare it to Sortformer and pick which one runs.
    "diarize_lite": {
        "name": "Built-in Lite (Silero + TitaNet + clustering)",
        "stage": "diarization",
        "stage_label": "Speaker Diarization",
        "category": "pipeline",
        "backend_key": "lite",
        "built_in": True,
        "size_mb": 0,   # no download — VAD + embedding models cover this
        "depends_on": "Silero VAD + TitaNet",
        "description": "Three-stage pipeline that reuses the selected VAD (Silero) + Speaker Embeddings (TitaNet) backends. Hierarchical clustering groups speakers. No extra download. Weaker on short, rapid speaker turns than Sortformer.",
    },
    # NeMo Sortformer — end-to-end neural diarization. Requires the
    # `nemo-toolkit` Python package (~2 GB including torch deps) plus the
    # Sortformer model weights which NeMo fetches from HuggingFace hub
    # on first use. The UI's "Download" action handles both steps.
    "diarize_sortformer": {
        "name": "NeMo Sortformer 4-speaker",
        "stage": "diarization",
        "stage_label": "Speaker Diarization",
        "category": "pipeline",
        "backend_key": "sortformer",
        "local_runtime": "sortformer",
        "nemo_model": True,
        "nemo_model_name": "nvidia/diar_sortformer_4spk-v1",
        "pip_package": "nemo-toolkit",
        "pip_import_name": "nemo",
        # Sortformer itself is ~250 MB; nemo-toolkit brings torch + deps
        # — budget ~2 GB total install footprint.
        "size_mb": 2000,
        "experimental": True,
        "depends_on": "Self-contained (no supporting models needed)",
        "description": "State-of-the-art end-to-end neural diarization (CC-BY-4.0). Handles up to 4 speakers with much better per-turn accuracy than the lite pipeline. Includes its own VAD and speaker representation — does not use the Silero / TitaNet entries below. CPU-only on macOS. Installing also installs the NeMo toolkit (~2 GB).",
    },
    # Nemotron 3 Diarization — remote backend for machines with an NVIDIA
    # GPU host (DGX Spark / any Ampere+ box). The Mac cannot run it (NVIDIA
    # GPUs only, per the model card); this entry drives `shared.diarize_nemotron`,
    # a thin HTTP client to the sidecar on ember over the tailnet.
    # NOT `gated` in the HF sense — OpenMDW 1.1, no licence acceptance, no
    # token. The gate here is *hardware*: the UI shows a "Do you have an
    # NVIDIA GPU host?" toggle and only enables selection once it's on.
    "diarize_nemotron": {
        "name": "NVIDIA Nemotron 3 — on your DGX Spark",
        "stage": "diarization",
        "stage_label": "Speaker Diarization",
        "category": "pipeline",
        "backend_key": "nemotron",
        "built_in": False,           # no download — runs remotely
        "remote_service": True,
        "hardware_gated": True,
        "hardware_gate_key": "has_nvidia_host",
        "gate_note": "Runs on your Spark over the network, not on this Mac. "
                     "Up to 8 speakers; a 30-minute meeting takes well under "
                     "a minute.",
        "licence": "OpenMDW 1.1 (commercial use allowed)",
        "distributable": True,
        "size_mb": 0,
        "depends_on": "Sidecar service on the NVIDIA host (see docs/REMOTE-NEMOTRON.md)",
        "description": "Open-weight 100M-param diarizer, #1 on Voice Arena Diarization-Bench (14.72% DER with overlap). Up to 8 speakers, arrival-time-ordered stable labels, strong overlap handling. Inference runs on your NVIDIA host over the local network — audio never leaves it; nothing is sent to the cloud.",
    },
    "diarize_nemotron_local": {
        "name": "Nemotron 3 — on this Mac (CPU fallback)",
        "stage": "diarization",
        "stage_label": "Speaker Diarization",
        "category": "pipeline",
        "backend_key": "nemotron_local",
        "local_runtime": "nemotron_local",
        "pip_package": "transformers",
        "pip_import_name": "transformers",
        "size_mb": 2500,
        "licence": "OpenMDW 1.1 (commercial use allowed)",
        "distributable": True,
        "depends_on": "Isolated local Python runtime, installed with this model",
        "description": "Nemotron runs on this Mac's CPU, with up to 8 speakers and no network needed after installation. Ember remains the faster primary; this is the first fallback if it fails, followed by installed Sortformer and Lite. A valid one-speaker recording does not trigger fallback.",
    },
    "speaker_embed": {
        "name": "TitaNet",
        "filename": "speaker_embedding.onnx",
        # The Hugging Face mirror (csukuangfj/sherpa-onnx-nemo-speaker-
        # verification-titanet_small) started returning 401 in Oct 2026; this
        # is the same export from sherpa-onnx's own release, as
        # SPEAKER_EMBED_MODELS["titanet"] already uses.
        "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/nemo_en_titanet_small.onnx",
        "size_mb": 10,
        "required": False,
        "stage": "embedding",
        "stage_label": "Speaker Embeddings",
        "category": "supporting",
        "used_by": "Built-in Lite diarizer + Voice Library (not used by Sortformer)",
        "backend_key": "titanet",
        "description": "Neural speaker embeddings trained on thousands of voices. Turns a speech clip into a 192-dim vector used for clustering speakers within a meeting and matching them to a personal voice library across meetings.",
    },
    "wespeaker_identity_review": {
        "name": "WeSpeaker ResNet293-LM",
        "filename": "wespeaker_voxceleb_resnet293_lm.onnx",
        "url": "https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet293-LM/resolve/main/voxceleb_resnet293_LM.onnx?download=true",
        "sha256": "dbb1ccc7754caff552ebc46347a51aaee2669bb24efc740e665d1a1133d20e98",
        "size_mb": 109,
        "required": False,
        "stage": "identity_review",
        "stage_label": "Speaker Identity Review",
        "category": "supporting",
        "used_by": "Transcript speaker verification (suggestions only)",
        "backend_key": "wespeaker_resnet293",
        "review_only": True,
        "description": "English VoxCeleb speaker-identity model selected by the local verified benchmark. It proposes evidence-backed names in the transcript review panel but never applies them automatically.",
    },
    # pyannote community-1 — candidate replacement for Sortformer as the
    # diarizer. Architecturally different in the way that matters here: it
    # segments, embeds, then clusters *globally*, so speaker count is an outcome
    # of clustering rather than a fixed per-window prediction capped at four
    # speakers. The harness measured Sortformer at a -1.25 speaker-count bias,
    # and Rec79 Part 2 showed why: a participant speaking 3.8% of a meeting,
    # straddling a 300 s window boundary, never got a cluster of its own.
    #
    # Licence is the other reason to care. Unlike ReDimNet2 (CC BY-NC-SA, local
    # use only) pyannote's pipeline and models are MIT and free for commercial
    # use, so this is a path to a *shippable* build. The HF gate is usage
    # tracking, not payment — but it does mean an accepted licence and a token.
    "pyannote_community_1": {
        "name": "pyannote community-1 (diarization)",
        "filename": "pyannote-speaker-diarization-community-1",
        "url": "https://huggingface.co/pyannote/speaker-diarization-community-1",
        "size_mb": 0,          # fetched and cached by huggingface_hub, not by us
        "required": False,
        "stage": "diarization",
        "stage_label": "Diarization (Who Spoke When)",
        "category": "pipeline",
        "backend_key": "pyannote",
        "gated": True,
        "gate_note": "Accept the licence on huggingface.co and set HF_TOKEN. "
                     "Free for research and commercial use.",
        "licence": "MIT (pipeline and models)",
        "distributable": True,
        "planned": False,
        "description": "Clusters speaker embeddings globally rather than predicting a fixed per-window speaker set, so it has no 4-speaker cap and speaker count is an outcome of clustering. Reported to improve speaker assignment and counting over pyannote 3.1. MIT — usable in a distributed build, unlike the CC BY-NC-SA identity model.",
    },
    # PalabraAI ReDimNet2-B6 — current bake-off winner on the local verified
    # benchmark (docs/BAKEOFF-redimnet2-vs-wespeaker-2026-07-25.md): 96.65%
    # archive top-1, zero false accepts on archive and recent sets, 82.9%
    # combined safe-gate coverage vs WeSpeaker's 75.49%. Vendored code clone
    # at Speech-to-Text/redimnet2-repo; torch runtime (no ONNX). Checkpoint
    # is VoxBlink2-derived: CC BY-NC-SA 4.0 — local use only.
    "redimnet2_identity_review": {
        "name": "ReDimNet2-B6 (PalabraAI)",
        "filename": "b6-vb2+vox2_v0-lm.pt",
        "url": "https://github.com/PalabraAI/redimnet2/releases/download/v1.0.0/b6-vb2%2Bvox2_v0-lm.pt",
        "sha256": "e0a7d340a92f798720d1208949aa6a6bd0cddcb0ba7d4cec33596a17a484e6a2",
        # The checkpoint needs the model's code beside it (torch, no ONNX).
        # Fetched with the weights, pinned to the commit verified against the
        # library (cosine 1.0 on saved clips, 2026-10-15) — a migration once
        # copied the weights' folder but not this clone, and naming stopped.
        "code_repo": "https://github.com/PalabraAI/redimnet2",
        "code_commit": "c5bbe0b76e37df698c403f8844e41304ceab6307",
        "code_dir": "redimnet2-repo",
        "code_check": "redimnet2/redimnet2.py",
        "size_mb": 49,
        "required": False,
        "stage": "identity_review",
        "stage_label": "Speaker Identity Review",
        "category": "supporting",
        "used_by": "Transcript speaker verification (suggestions only)",
        "backend_key": "redimnet2_b6",
        # Whether this only suggests, or also names speakers automatically, is
        # read live from ~/HiDock/Voice Library Candidates/active.json
        # (`review_only`). It is deliberately NOT hardcoded here: it was, and a
        # stale True made this description promise something untrue the moment the
        # model was promoted.
        "review_only_source": "voice_library_candidates_active_json",
        "licence": "CC BY-NC-SA 4.0 (VoxBlink2-derived checkpoint; code is MIT)",
        "distributable": False,
        "licence_note": "Personal local use only — must not ship in a distributed build.",
        "description": "Strongest speaker-identity model on the local verified benchmark (96.65% archive top-1, zero false accepts, 82.9% safe-gate coverage). Measured 62% correct automatic naming vs 2.1% for TitaNet. Personal local use only — CC BY-NC-SA 4.0, not for distribution.",
    },
    # W2V-BERT 2.0 via WeSpeaker's new official support — PLANNED,
    # review-only. Meta's facebook/w2v-bert-2.0 SSL frontend (580M params)
    # + a 6.2M-param Adapter-MFA backend. PyTorch-only (no ONNX export),
    # so there is no runtime integration yet: `planned: True` keeps it
    # unselectable in the UI, and trying it can't disturb the live
    # ResNet293 review path. Like Parakeet, weights are managed by the
    # external runtime (wespeaker) — filename/url are informational and
    # nothing lands in MODELS_DIR. CC BY-NC-SA 4.0 — non-commercial.
    "wespeaker_w2vbert2": {
        "name": "W2V-BERT 2.0 MFA-LM (WeSpeaker)",
        "filename": "wespeaker-w2vbert2",
        "url": "https://huggingface.co/facebook/w2v-bert-2.0",
        "size_mb": 2400,
        "required": False,
        "stage": "identity_review",
        "stage_label": "Speaker Identity Review",
        "category": "supporting",
        "used_by": "Planned — offline benchmark ceiling (not yet integrated)",
        "backend_key": "wespeaker_w2vbert2",
        "review_only": True,
        "experimental": True,
        "planned": True,
        "managed_externally": True,
        "pip_import_name": "wespeaker",
        "capability": "wespeaker_w2vbert2",
        "description": "SSL speaker model (Meta w2v-bert-2.0 frontend + Adapter-MFA), the strongest candidate found (0.138% Vox1-O EER under the WeSpeaker harness). PyTorch-only, no ONNX; requires ~2.4 GB download and the wespeaker runtime. CC BY-NC-SA 4.0 — non-commercial. Planned for the next bake-off.",
    },
}

# Pipeline-stage entries are the user's primary choices; supporting-stage
# entries are infrastructure that a pipeline backend depends on.
# Category drives top-level grouping in the Model Manager UI.
_DEFAULT_CATEGORY_FOR_STAGE = {
    "transcription": "pipeline",
    "diarization": "pipeline",
    "vad": "supporting",
    "embedding": "supporting",
    "identity_review": "supporting",
}


def _ssl_context() -> ssl.SSLContext:
    """Create an SSL context with fallbacks for various environments."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    try:
        ctx = ssl.create_default_context()
        # Quick test — if the default context works, use it
        return ctx
    except ssl.SSLError:
        pass
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _code_present(info: dict) -> bool:
    """Whether a model's source code (if it needs any) is beside its weights."""
    if not info.get("code_repo"):
        return True
    return (MODELS_DIR / info["code_dir"] / info["code_check"]).is_file()


def ensure_model_code(info: dict) -> None:
    """Clone a model's code at its pinned commit, if it needs code and lacks it."""
    if _code_present(info):
        return
    if os.environ.get("HIDOCK_MODELS_OFFLINE") == "1":
        raise FileNotFoundError("Model code is not installed; local inference is offline")
    import subprocess
    dest = MODELS_DIR / info["code_dir"]
    if dest.exists():
        raise OSError(f"{dest} exists but lacks {info['code_check']}; move it aside and download again")
    print(f"Fetching model code from {info['code_repo']}", file=sys.stderr)
    for command in (
        ["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", info["code_repo"], str(dest)],
        ["git", "-C", str(dest), "checkout", "--quiet", info["code_commit"]],
    ):
        result = subprocess.run(command, capture_output=True, text=True, timeout=300,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if result.returncode != 0:
            raise OSError(f"{' '.join(command[:2])} failed: {result.stderr.strip()[-300:]}")


def download_model_if_needed(
    url: str,
    filename: str,
    on_progress: callable | None = None,
    expected_sha256: str | None = None,
) -> Path:
    """Download a model file to MODELS_DIR if it does not already exist.

    Args:
        url: Remote URL to download from.
        filename: Local filename inside MODELS_DIR.
        on_progress: Optional callback receiving (downloaded_bytes, total_bytes).

    Returns:
        Path to the local model file.
    """
    dest = MODELS_DIR / filename
    if dest.exists() and dest.stat().st_size > 1000:
        if not expected_sha256 or _file_sha256(dest) == expected_sha256.lower():
            return dest
        print(f"Existing {filename} failed integrity check; downloading again", file=sys.stderr)

    if os.environ.get("HIDOCK_MODELS_OFFLINE") == "1":
        raise FileNotFoundError(f"{filename} is not installed; local inference is offline")
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".downloading")

    print(f"Downloading {filename} to {dest}...", file=sys.stderr)

    ctx = _ssl_context()
    req = urllib.request.Request(url, headers={"User-Agent": "HiDock/1.0"})
    resp = urllib.request.urlopen(req, timeout=60, context=ctx)
    total = int(resp.headers.get("Content-Length", 0))
    downloaded = 0

    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                if on_progress:
                    on_progress(downloaded, total)
                elif total > 0:
                    pct = int(downloaded * 100 / total)
                    print(f"  {pct}%", file=sys.stderr, flush=True)

        # A short body (dropped connection, truncated response) must not be
        # renamed into place — a partial model file would pass the naive
        # size>1000 "installed" check and break inference later.
        if total > 0 and downloaded != total:
            raise OSError(
                f"Incomplete download for {filename}: got {downloaded} of {total} bytes"
            )
        if expected_sha256:
            actual_sha256 = _file_sha256(tmp)
            if actual_sha256 != expected_sha256.lower():
                raise OSError(
                    f"Integrity check failed for {filename}: expected "
                    f"{expected_sha256.lower()}, got {actual_sha256}"
                )
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise

    if dest.exists():
        dest.unlink()
    tmp.rename(dest)
    print(f"Download complete: {filename}", file=sys.stderr)
    return dest


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_silero_vad() -> Path:
    """Ensure the Silero VAD ONNX model is available locally."""
    return download_model_if_needed(SILERO_VAD_URL, SILERO_VAD_FILENAME)


def ensure_speaker_embed(model_key: str | None = None) -> Path:
    """Ensure the speaker embedding ONNX model is available locally."""
    key = model_key or SPEAKER_EMBED_MODEL
    if key in SPEAKER_EMBED_MODELS:
        model = SPEAKER_EMBED_MODELS[key]
        return download_model_if_needed(
            model["url"], model["filename"], expected_sha256=model.get("sha256")
        )
    return download_model_if_needed(SPEAKER_EMBED_URL, SPEAKER_EMBED_FILENAME)


def get_speaker_embed_model_name() -> str:
    """Return the current speaker embedding model name."""
    return SPEAKER_EMBED_MODEL


def set_speaker_embed_model(key: str) -> None:
    """Switch the speaker embedding model. Clears cached session."""
    global SPEAKER_EMBED_MODEL, SPEAKER_EMBED_FILENAME, SPEAKER_EMBED_URL
    if key not in SPEAKER_EMBED_MODELS:
        raise ValueError(f"Unknown model: {key}. Choose from: {list(SPEAKER_EMBED_MODELS.keys())}")
    SPEAKER_EMBED_MODEL = key
    SPEAKER_EMBED_FILENAME = SPEAKER_EMBED_MODELS[key]["filename"]
    SPEAKER_EMBED_URL = SPEAKER_EMBED_MODELS[key]["url"]


# Backward-compatible alias
ensure_speaker_embedding_model = ensure_speaker_embed


# ── Pipeline Backend Selection ──────────────────────────────────────────────
#
# Users can pick which model runs for stages with alternatives
# (Transcription: Whisper vs Parakeet; Diarization: lite vs Sortformer).
# Selection persists in pipeline_backends.json next to state/config, so
# it survives app restarts and survives editing the Python code.

PIPELINE_BACKENDS_PATH = Path.home() / "HiDock" / "pipeline_backends.json"

_DEFAULT_BACKENDS = {
    "transcription": "whisper",
    "diarization": "lite",
    "vad": "silero",
    "embedding": "titanet",
}

# Stage renames — applied when loading a persisted config so old files
# don't carry dead keys forever. Add an entry when renaming a stage.
_STAGE_RENAMES = {
    "voice_library": "embedding",
}


def load_pipeline_backends() -> dict[str, str]:
    """Return the currently-selected backend for each stage.

    Filters unknown keys and applies stage-rename migrations so the
    returned dict only contains the set of stages our code actually
    supports today — no stale drift from old configs.
    """
    merged = dict(_DEFAULT_BACKENDS)
    if PIPELINE_BACKENDS_PATH.exists():
        try:
            persisted = json.loads(PIPELINE_BACKENDS_PATH.read_text())
            if isinstance(persisted, dict):
                known_stages = set(_DEFAULT_BACKENDS)
                migrated: dict[str, str] = {}
                for k, v in persisted.items():
                    if not isinstance(v, str):
                        continue
                    # Rename old stage keys to current names.
                    key = _STAGE_RENAMES.get(k, k)
                    if key in known_stages:
                        migrated[key] = v
                merged.update(migrated)
                # If the persisted file had dead keys or old names,
                # rewrite it now so subsequent reads are clean.
                if migrated != {k: v for k, v in persisted.items() if isinstance(v, str)}:
                    try:
                        save_pipeline_backends(merged)
                    except Exception:
                        pass
        except (json.JSONDecodeError, OSError):
            pass
    return merged


def save_pipeline_backends(backends: dict[str, str]) -> None:
    """Persist the backend selections atomically."""
    PIPELINE_BACKENDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PIPELINE_BACKENDS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(backends, indent=2))
    tmp.replace(PIPELINE_BACKENDS_PATH)


def set_active_backend(stage: str, backend_key: str) -> dict[str, str]:
    """Set the active backend for a stage; returns the new full mapping."""
    backends = load_pipeline_backends()
    backends[stage] = backend_key
    save_pipeline_backends(backends)
    return backends


# ── Hardware gate (remote GPU-host models) ───────────────────────────────────

def _ensure_repo_on_path() -> None:
    """When invoked as a plain script, the repo root isn't on sys.path —
    add it before any `shared.` import (same pattern as pipeline_dispatch
    and the `capability` CLI branch)."""
    if not __package__:
        repo_root = str(Path(__file__).resolve().parent.parent)
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)


def _hardware_gate_affirmed(key: str) -> bool:
    """Whether the user affirmed owning the hardware a gated remote model needs.

    The gate is *ownership*, not install: e.g. Nemotron 3 Diarization runs on
    an NVIDIA host and the Mac has no NVIDIA GPU, so selecting it without
    owning such a host would always fail at run time. The affirmation lives in
    the user config (`config_store`), keyed per gate — default false.
    """
    info = MODEL_REGISTRY.get(key, {})
    gate_key = info.get("hardware_gate_key")
    if not gate_key:
        return True  # not hardware-gated
    try:
        _ensure_repo_on_path()
        from shared.config_store import get_config
        return bool(get_config().get("hardware_gates", gate_key, False))
    except Exception:  # noqa: BLE001 - an unreadable config means not affirmed
        return False


def remote_service_check(key: str) -> dict:
    """Ping a remote-service backend's sidecar. Never raises.

    Returns {"reachable": bool, "detail": str}. For non-remote keys returns a
    trivially-positive result so callers don't need to special-case."""
    info = MODEL_REGISTRY.get(key, {})
    if not info.get("remote_service"):
        return {"reachable": True, "detail": "local backend"}
    backend_key = info.get("backend_key", key)
    try:
        _ensure_repo_on_path()
        if backend_key == "nemotron":
            from shared.diarize_nemotron import available
            ok, detail = available()
            return {"reachable": ok, "detail": detail}
    except Exception as exc:  # noqa: BLE001 - surfaced to the UI, not fatal
        return {"reachable": False, "detail": str(exc)}
    return {"reachable": False, "detail": f"no reachability check for {backend_key}"}


def set_hardware_gate(gate_key: str, affirmed: bool) -> dict:
    """Persist a hardware-gate affirmation for the UI toggle."""
    _ensure_repo_on_path()
    from shared.config_store import get_config
    cfg = get_config()
    cfg.set("hardware_gates", gate_key, bool(affirmed))
    cfg.save()
    return {"ok": True, "gate": gate_key, "affirmed": bool(affirmed)}


# ── Speaker Identity Review candidate switching ──────────────────────────────

# Which candidate directory each identity_review backend reviews from. Each
# holds a `review-candidate.json` (model, library, scorer, gate) that becomes
# the active candidate config when the backend is selected.
_VOICE_CANDIDATES_DIR = Path.home() / "HiDock" / "Voice Library Candidates"
_ACTIVE_CANDIDATE_PATH = _VOICE_CANDIDATES_DIR / "active.json"
_IDENTITY_CANDIDATE_DIRS = {
    "wespeaker_resnet293": "WeSpeaker-ResNet293-LM-2026-07-22",
    "redimnet2_b6": "ReDimNet2-B6-2026-07-25",
}


def active_identity_review_backend() -> str | None:
    """Which identity-review backend is live, read from the candidate config.

    `identity_review` is deliberately absent from `_DEFAULT_BACKENDS`: its
    selection is not stored in pipeline_backends.json but in the candidate
    config that `_sync_identity_review_candidate` writes. `load_pipeline_backends`
    filters unknown stages, so `backends.get("identity_review")` was always None
    and *no* identity-review model was ever marked active.

    That was not a cosmetic badge problem. On 2026-08-03 the Models page showed
    ReDimNet2-B6 with an empty radio button while it was the promoted library
    performing every automatic speaker name in the app — the page contradicted
    what was actually running, on the one row where the licence terms
    (CC BY-NC-SA, not distributable) make the answer matter most.
    """
    try:
        config = json.loads(_ACTIVE_CANDIDATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not config.get("enabled"):
        return None
    model_key = config.get("model_key")
    return str(model_key) if model_key else None


def _sync_identity_review_candidate(backend_key: str) -> dict:
    """Point the review-candidate config (active.json) at the selected
    model's candidate library, backing up the previous config first.

    The Models UI radio for Speaker Identity Review therefore genuinely
    switches the suggestion engine — not just the badge. The previous
    candidate stays fully intact on disk, so switching back is a click.
    """
    dirname = _IDENTITY_CANDIDATE_DIRS.get(backend_key)
    if not dirname:
        return {"ok": False, "error": f"no review candidate configured for backend '{backend_key}'"}
    source = _VOICE_CANDIDATES_DIR / dirname / "review-candidate.json"
    if not source.is_file():
        return {"ok": False, "error": f"candidate config not found: {source}"}
    try:
        config = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"candidate config unreadable: {exc}"}
    config["enabled"] = True
    config["review_only"] = True
    from datetime import datetime, timezone
    config["switched_at"] = datetime.now(timezone.utc).isoformat()
    if _ACTIVE_CANDIDATE_PATH.exists():
        backup = _ACTIVE_CANDIDATE_PATH.with_suffix(".json.bak")
        backup.write_text(
            _ACTIVE_CANDIDATE_PATH.read_text(encoding="utf-8"), encoding="utf-8"
        )
    tmp = _ACTIVE_CANDIDATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(_ACTIVE_CANDIDATE_PATH)
    return {"ok": True, "config_path": str(_ACTIVE_CANDIDATE_PATH)}


def _python_module_available(module_name: str) -> bool:
    """Whether a Python module is importable in the current venv.

    Used as the 'installed' signal for pip-installable registry entries
    like TEN VAD (`ten_vad`) and NeMo Sortformer (`nemo`). We don't
    actually import the module (that can be slow and have side effects)
    — `importlib.util.find_spec` is the cheap check.
    """
    if not module_name:
        return False
    try:
        import importlib.util
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


# ── Model Status & Management ───────────────────────────────────────────────


def get_model_status() -> dict[str, dict]:
    """Return the status of each registered model.

    Installed-ness and active flags are both derived, not stored in the
    registry — so adding/removing selections doesn't require code edits.
    """
    backends = load_pipeline_backends()
    _ensure_repo_on_path()
    statuses = {}
    for key, info in MODEL_REGISTRY.items():
        stage = info.get("stage", "other")
        # Decide "installed" differently per flavour:
        #   - built-in: always True (no download)
        #   - pip-installable (pip_package + pip_import_name set): the
        #     module is importable. Covers NeMo Sortformer (nemo import
        #     + HF cache model) and TEN VAD (ten_vad import with bundled
        #     ONNX weights).
        #   - regular (file + url): check MODELS_DIR.
        if info.get("built_in"):
            installed = True
            file_size = 0
            filename = None
            url = None
        elif info.get("remote_service"):
            # Runs on another machine (e.g. the Nemotron sidecar on an NVIDIA
            # host). Nothing installs locally; reachability is checked
            # on-demand by the app via the backend's available(), not here —
            # get_model_status() runs on every Models-page render.
            installed = True
            file_size = 0
            filename = None
            url = None
        elif info.get("managed_externally"):
            # Weights are managed by an external tool (e.g. parakeet-mlx via
            # the HuggingFace hub cache) — the registry `url` is an info page,
            # not a model file, and nothing lands in MODELS_DIR. Installed =
            # the managing Python package is importable.
            import_name = info.get("pip_import_name") or ""
            installed = _python_module_available(import_name)
            file_size = 0
            filename = info.get("filename")
            url = None
        elif info.get("local_runtime"):
            from shared.diarization_runtime import available
            installed = available(info["local_runtime"])
            file_size = 0
            filename = info.get("nemo_model_name") or info["local_runtime"]
            url = None
        elif info.get("pip_package"):
            import_name = info.get("pip_import_name") or info.get("pip_package")
            installed = _python_module_available(import_name)
            file_size = 0
            filename = info.get("nemo_model_name") or info.get("pip_package")
            url = None
        else:
            filepath = MODELS_DIR / info["filename"]
            installed = filepath.exists() and filepath.stat().st_size > 1000 and _code_present(info)
            file_size = filepath.stat().st_size if installed else 0
            filename = info["filename"]
            url = info.get("url")

        statuses[key] = {
            "name": info["name"],
            "description": info["description"],
            "size_mb": info.get("size_mb", 0),
            "filename": filename,
            "url": url,
            "required": info.get("required", False),
            "installed": installed,
            "file_size_bytes": file_size,
            "stage": stage,
            "stage_label": info.get("stage_label", stage.capitalize()),
            "category": info.get("category", _DEFAULT_CATEGORY_FOR_STAGE.get(stage, "pipeline")),
            "used_by": info.get("used_by", ""),
            "depends_on": info.get("depends_on", ""),
            "backend_key": info.get("backend_key", key),
            # Active = this entry's backend_key matches the persisted
            # selection for its stage. Makes the UI "ACTIVE" badge
            # reflect the live config, not a hardcoded registry flag.
            # Active = this entry's backend_key matches the persisted selection
            # for its stage. identity_review keeps its selection in the candidate
            # config rather than pipeline_backends.json, so it is resolved
            # separately — see active_identity_review_backend.
            "active": (
                active_identity_review_backend() if stage == "identity_review"
                else backends.get(stage)
            ) == info.get("backend_key", key),
            "experimental": info.get("experimental", False),
            "built_in": info.get("built_in", False),
            "nemo_model": info.get("nemo_model", False),
            "pip_package": info.get("pip_package"),
            "review_only": info.get("review_only", False),
            # Planned = listed for visibility/review but not yet wired
            # into the pipeline; the UI keeps it unselectable.
            "planned": info.get("planned", False),
            # Optional key into model_capability.CAPABILITY_REQUIREMENTS —
            # when set the UI offers a "Check compatibility" preflight.
            "capability": info.get("capability"),
            # Licence status, surfaced so the UI can badge it on the collapsed
            # row. Whether a model may ship is the fact most likely to cause real
            # harm if missed, and it was previously only reachable by reading a
            # paragraph of description text. None = unverified, which is shown as
            # such rather than assumed safe.
            "distributable": speaker_embed_licence(
                info.get("backend_key", key)
            ).get("distributable"),
            "licence": speaker_embed_licence(info.get("backend_key", key)).get("licence"),
            # Gated models authenticate their download with a Hugging Face token.
            # Surfaced so the app can read that credential only when something
            # actually needs it, instead of on every pipeline subprocess.
            "gated": info.get("gated", False),
            "gate_note": info.get("gate_note", ""),
            # Hardware-gated models (remote GPU services) are greyed out until
            # the user affirms they own the hardware — distinct from the HF
            # licence gate: no token involved, just honesty about capability.
            "hardware_gated": info.get("hardware_gated", False),
            "hardware_gate_key": info.get("hardware_gate_key", ""),
            "hardware_gate_affirmed": _hardware_gate_affirmed(key),
            # Remote backends reuse "gate_note" (above) for the endpoint note
            # the UI shows inline on the row.
            "remote_service": info.get("remote_service", False),
        }
    return statuses


def delete_model(model_key: str) -> bool:
    """Delete a downloaded model file.

    Args:
        model_key: Key from MODEL_REGISTRY (e.g. "silero_vad", "speaker_embed").

    Returns:
        True if the file was deleted, False if not found or is required.
    """
    if model_key not in MODEL_REGISTRY:
        return False
    info = MODEL_REGISTRY[model_key]
    if info.get("local_runtime"):
        _ensure_repo_on_path()
        from shared.diarization_runtime import delete
        return delete(info["local_runtime"])
    if info.get("built_in"):
        return False
    if "filename" not in info:
        return False
    filepath = MODELS_DIR / info["filename"]
    if not filepath.exists():
        return False
    filepath.unlink()
    return True


# ── CLI ──────────────────────────────────────────────────────────────────────


def _cli():
    """Command-line interface for model management."""
    if len(sys.argv) < 2:
        print("Usage: models.py {status|download <key>|delete <key>}", file=sys.stderr)
        sys.exit(1)

    command = sys.argv[1]

    if command == "status":
        statuses = get_model_status()
        print(json.dumps(statuses, indent=2))

    elif command == "download":
        if len(sys.argv) < 3:
            print("Usage: models.py download <model_key>", file=sys.stderr)
            sys.exit(1)
        key = sys.argv[2]
        if key not in MODEL_REGISTRY:
            print(json.dumps({"ok": False, "error": f"Unknown model key: {key}"}))
            sys.exit(1)
        info = MODEL_REGISTRY[key]
        try:
            if info.get("local_runtime"):
                _ensure_repo_on_path()
                from shared.diarization_runtime import install
                install(info["local_runtime"])
                print(json.dumps({"ok": True, "local_runtime_installed": info["local_runtime"]}))
                return
            # Built-in models never need downloading.
            if info.get("built_in"):
                print(json.dumps({"ok": True, "built_in": True}))
                return
            # Managed-externally models (e.g. Parakeet via parakeet-mlx)
            # have no downloadable file — the registry `url` is an HTML
            # info page. Downloading it would write HTML into MODELS_DIR
            # and report "installed" forever. Refuse with a clear message.
            if info.get("managed_externally"):
                import_name = info.get("pip_import_name") or ""
                print(json.dumps({
                    "ok": False,
                    "managed_externally": True,
                    "error": (
                        f"{info['name']} is managed externally — its weights are "
                        f"fetched automatically on first use"
                        + (f" by the '{import_name}' package" if import_name else "")
                        + ". There is no file to download here; install the managing "
                        "package (e.g. `pip install parakeet-mlx`) instead."
                    ),
                }))
                sys.exit(1)
            # pip-installable entries (TEN VAD, NeMo Sortformer) install
            # via `pip install <pkg>`. NeMo additionally relies on the
            # HuggingFace cache to fetch its model weights lazily on
            # first use; TEN VAD ships the ONNX bundled with the pip
            # package. Either way, the install action is the same.
            if info.get("pip_package"):
                pkg = info["pip_package"]
                print(f"Installing Python package: {pkg}", file=sys.stderr)
                import subprocess
                result = subprocess.run(
                    [sys.executable, "-m", "pip", "install", pkg],
                    capture_output=True, text=True,
                )
                if result.returncode != 0:
                    print(json.dumps({
                        "ok": False,
                        "error": f"pip install {pkg} failed: {result.stderr[-500:]}",
                    }))
                    sys.exit(1)
                print(json.dumps({"ok": True, "pip_package_installed": pkg}))
                return
            # Regular file download.
            path = download_model_if_needed(
                info["url"], info["filename"], expected_sha256=info.get("sha256")
            )
            ensure_model_code(info)
            print(json.dumps({"ok": True, "path": str(path)}))
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}))
            sys.exit(1)

    elif command == "set-active":
        if len(sys.argv) < 3:
            print("Usage: models.py set-active <model_key>", file=sys.stderr)
            sys.exit(1)
        key = sys.argv[2]
        if key not in MODEL_REGISTRY:
            print(json.dumps({"ok": False, "error": f"Unknown model key: {key}"}))
            sys.exit(1)
        info = MODEL_REGISTRY[key]
        stage = info.get("stage")
        backend_key = info.get("backend_key", key)
        if not stage:
            print(json.dumps({"ok": False, "error": f"Model {key} has no stage"}))
            sys.exit(1)
        # Hardware-gated remote models (e.g. Nemotron on an NVIDIA host)
        # refuse activation until the user affirmed owning the hardware AND
        # the service actually answers. A selection that can never run is
        # worse than none: the pipeline would fail mid-meeting, deep in the
        # backend's HTTP layer, instead of here at selection time.
        if info.get("hardware_gated") and not _hardware_gate_affirmed(key):
            print(json.dumps({
                "ok": False,
                "error": (info.get("gate_note")
                          or "This model needs hardware you have not confirmed owning."),
                "hardware_gate": info.get("hardware_gate_key", ""),
            }))
            sys.exit(1)
        if info.get("remote_service"):
            check = remote_service_check(key)
            if not check.get("reachable"):
                print(json.dumps({
                    "ok": False,
                    "error": (f"{info['name']} service is not reachable: "
                              f"{check.get('detail', 'unknown')}"),
                    "unreachable": True,
                }))
                sys.exit(1)
        result: dict = {}
        if stage == "identity_review":
            # Sync active.json to the chosen candidate FIRST — if it fails,
            # nothing changes (badge and suggestion engine stay consistent).
            result = _sync_identity_review_candidate(backend_key)
            if not result.get("ok"):
                print(json.dumps(result))
                sys.exit(1)
        backends = set_active_backend(stage, backend_key)
        out = {"ok": True, "backends": backends, **result}
        print(json.dumps(out))

    elif command == "backends":
        # Dump the current backend selection for debugging/inspection.
        print(json.dumps(load_pipeline_backends(), indent=2))

    elif command == "remote-check":
        if len(sys.argv) < 3:
            print("Usage: models.py remote-check <model_key>", file=sys.stderr)
            sys.exit(1)
        key = sys.argv[2]
        if key not in MODEL_REGISTRY:
            print(json.dumps({"ok": False, "error": f"Unknown model key: {key}"}))
            sys.exit(1)
        print(json.dumps(remote_service_check(key)))

    elif command == "set-hardware-gate":
        if len(sys.argv) < 4:
            print("Usage: models.py set-hardware-gate <gate_key> <true|false>",
                  file=sys.stderr)
            sys.exit(1)
        affirmed = sys.argv[3].strip().lower() in ("true", "1", "yes", "on")
        print(json.dumps(set_hardware_gate(sys.argv[2], affirmed)))

    elif command == "capability":
        if len(sys.argv) < 3:
            print("Usage: models.py capability <model_key>", file=sys.stderr)
            sys.exit(1)
        key = sys.argv[2]
        # Imported lazily inside the branch so `status` (the hot path the
        # UI polls) doesn't pay for it. When invoked as a plain script
        # (`python shared/models.py ...`) the repo root isn't on sys.path,
        # so add it before the `shared.` package import (same pattern as
        # pipeline_dispatch).
        if not __package__:
            repo_root = str(Path(__file__).resolve().parent.parent)
            if repo_root not in sys.path:
                sys.path.insert(0, repo_root)
        from shared.model_capability import check_model_capability
        print(json.dumps(check_model_capability(key), indent=2))

    elif command == "delete":
        if len(sys.argv) < 3:
            print("Usage: models.py delete <model_key>", file=sys.stderr)
            sys.exit(1)
        key = sys.argv[2]
        if key not in MODEL_REGISTRY:
            print(json.dumps({"ok": False, "error": f"Unknown model key: {key}"}))
            sys.exit(1)
        ok = delete_model(key)
        if ok:
            print(json.dumps({"ok": True}))
        else:
            print(json.dumps({"ok": False, "error": "Model file not found"}))
            sys.exit(1)

    else:
        print(f"Unknown command: {command}", file=sys.stderr)
        print("Usage: models.py {status|download <key>|delete <key>}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    _cli()
