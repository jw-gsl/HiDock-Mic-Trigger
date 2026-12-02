"""Central dispatcher for pipeline stages.

Reads `pipeline_backends.json` (managed by the Model Manager UI) and
routes calls to the right backend for each stage:

  - Voice Activity Detection  →  Silero | TEN VAD
  - Transcription             →  Whisper | Parakeet
  - Diarization               →  Ember Nemotron | local Nemotron | Sortformer | Lite | pyannote

Nemotron failures fall through installed local engines, recording the actual
backend and failed attempts in the sidecar. Other stages retain their selected
backend behavior. Successful monologues do not trigger fallback.
"""
from __future__ import annotations

import sys
from pathlib import Path

# The pipeline directory is hyphenated ("transcription-pipeline"), so its
# config module can't be imported as a package — path-insert the directory
# and `import config`, the same way transcribe.py's siblings do.
_PIPELINE_DIR = Path(__file__).resolve().parent.parent / "transcription-pipeline"


def _active(stage: str, default: str) -> str:
    """Return the persisted active backend_key for a stage, or a default."""
    try:
        from shared.models import load_pipeline_backends
        return load_pipeline_backends().get(stage, default)
    except Exception:  # noqa: BLE001 - preferences may be absent or unreadable
        return default


# ── Voice Activity Detection ────────────────────────────────────────────────


def detect_speech_segments(audio, sr: int = 16000, threshold: float = 0.5) -> list[tuple[float, float]]:
    """Dispatch to the user-selected VAD backend.

    Silero (default) and TEN VAD both return the same
    (start_s, end_s) tuple list, so this dispatcher is a thin router.
    """
    backend = _active("vad", "silero")
    if backend == "ten":
        from shared.vad_ten import detect_speech_segments as ten_detect
        return ten_detect(audio, sr=sr, threshold=threshold)
    # Silero is the in-tree default in diarize_lite.detect_speech_segments.
    from shared.diarize_lite import detect_speech_segments as silero_detect
    return silero_detect(audio, sr=sr)


# ── Transcription (ASR) ────────────────────────────────────────────────────


def transcribe_audio(audio_path: str | Path, language: str | None = None) -> dict:
    """Dispatch to the user-selected transcription backend.

    Returns the same shape regardless of backend:
        {"text": str, "segments": [{"start", "end", "text"}]}
    """
    backend = _active("transcription", "whisper")
    if backend == "parakeet":
        from shared.asr_parakeet import transcribe as parakeet_transcribe
        return parakeet_transcribe(audio_path, language=language)
    # Whisper is the historical default. Import inline to avoid pulling
    # torch at module import time when Parakeet is active.
    import whisper
    if str(_PIPELINE_DIR) not in sys.path:
        sys.path.insert(0, str(_PIPELINE_DIR))
    import config  # transcribe.py's config (transcription-pipeline/config.py)
    model = whisper.load_model(config.WHISPER_MODEL, device=config.WHISPER_DEVICE)
    return model.transcribe(str(audio_path), language=language or config.WHISPER_LANGUAGE, verbose=False)


# ── Diarization ─────────────────────────────────────────────────────────────


def diarize(
    audio_path: str | Path,
    whisper_segments: list[dict],
    n_speakers: int | None = None,
    calendar_context=None,
    **backend_options,
) -> dict:
    """Dispatch to the user-selected diarization backend.

    Returns the same shape regardless of backend:
        {"segments": [{"start", "end", "text", "speaker", ...}], ...}

    `backend_options` carries Sortformer-only refinements (`pinned_intervals`,
    `two_sided_partition`, `refine_assignments`). They are dropped for the lite
    backend rather than forwarded, so a caller opting into refinement never
    crashes on whichever backend the user happens to have selected.
    """
    backend = _active("diarization", "lite")
    if backend in ("nemotron", "nemotron_local"):
        candidates = [backend] + [name for name in _local_fallback_backends() if name != backend]
        failures = []
        last_error = None
        for candidate in candidates:
            try:
                if candidate == "nemotron":
                    from shared.diarize_nemotron import diarize as remote_diarize
                    result = remote_diarize(audio_path, whisper_segments, n_speakers=n_speakers,
                                            calendar_context=calendar_context, **backend_options)
                else:
                    result = _diarize_with(candidate, audio_path, whisper_segments, n_speakers,
                                           calendar_context, backend_options)
                _validate_diarization(result, whisper_segments)
            except Exception as exc:  # noqa: BLE001 - continue after any backend failure
                last_error = exc
                failures.append({"backend": candidate, "reason": str(exc)[:300]})
                print(f"{candidate} diarization failed; trying the next installed local backend: {exc}",
                      file=sys.stderr)
                continue
            if failures:
                result["diarization_fallback"] = {
                    "wanted": backend, "used": candidate, "reason": failures[0]["reason"],
                    "attempts": failures,
                }
            return result
        raise RuntimeError("No diarization backend succeeded") from last_error
    if backend == "pyannote":
        # Clusters embeddings globally instead of predicting a fixed speaker set
        # per window, so speaker count is an outcome rather than a capped
        # prediction. Sortformer's refinement options describe passes that only
        # make sense for its fixed-topology output, so they are accepted and
        # ignored rather than forwarded.
        from shared.diarize_pyannote import diarize as pyannote_diarize
        return pyannote_diarize(
            audio_path,
            whisper_segments,
            n_speakers=n_speakers,
            calendar_context=calendar_context,
            **backend_options,
        )
    if backend == "sortformer":
        # Sortformer's inference API is fixed-topology, but it honours an
        # explicit count post-hoc: stitched global labels are merged down to
        # n_speakers by voice similarity (see diarize_sortformer). No need to
        # reroute count-based re-detects through the lite backend anymore.
        return _diarize_with(backend, audio_path, whisper_segments, n_speakers,
                              calendar_context, backend_options)
    from shared.diarize_lite import diarize as lite_diarize
    return lite_diarize(
        audio_path,
        whisper_segments,
        n_speakers=n_speakers,
        calendar_context=calendar_context,
    )


# ── Self-describing for eval / debugging ───────────────────────────────────


def active_pipeline() -> dict[str, str]:
    """Return the currently-active backend for every stage. Useful in
    eval-report headers and in `transcribe.py`'s log output."""
    try:
        from shared.models import load_pipeline_backends
        return load_pipeline_backends()
    except Exception:  # noqa: BLE001 - preferences may be absent or unreadable
        return {
            "transcription": "whisper",
            "diarization": "lite",
            "vad": "silero",
            "embedding": "titanet",
        }


def _validate_diarization(result, whisper_segments):
    """A monologue is valid. Empty/placeholder output for known text is not."""
    if not isinstance(result, dict) or not isinstance(result.get("segments"), list):
        raise TypeError("Invalid diarization result")
    has_text = any((segment.get("text") or "").strip() for segment in whisper_segments)
    if has_text and (result.get("diarization_warning") == "no_speech_turns"
                     or not any((segment.get("text") or "").strip()
                                and (segment.get("speaker") is not None
                                     or segment.get("speaker_id") is not None)
                                for segment in result["segments"])):
        raise RuntimeError("Diarizer returned no speaker turns for transcribed speech")


def _local_fallback_backends() -> list[str]:
    """Installed local engines, ordered without downloading anything at failure time."""
    import importlib.util

    from shared.diarization_runtime import available
    candidates = ["nemotron_local"] if available("nemotron_local") else []
    if available("sortformer") or importlib.util.find_spec("nemo") is not None:
        candidates.append("sortformer")
    return candidates + ["lite"]


def _diarize_with(backend, audio_path, whisper_segments, n_speakers, calendar_context, backend_options):
    from shared.diarization_runtime import available
    from shared.diarization_runtime import diarize as local_diarize
    if backend == "nemotron_local" or (backend == "sortformer" and available("sortformer")):
        return local_diarize(backend, audio_path, whisper_segments, n_speakers=n_speakers,
                             calendar_context=calendar_context, **backend_options)
    if backend == "sortformer":
        from shared.diarize_sortformer import diarize as sortformer_diarize
        return sortformer_diarize(audio_path, whisper_segments, n_speakers=n_speakers,
                                  calendar_context=calendar_context, **backend_options)
    from shared.diarize_lite import diarize as lite_diarize
    return lite_diarize(audio_path, whisper_segments, n_speakers=n_speakers,
                        calendar_context=calendar_context)
