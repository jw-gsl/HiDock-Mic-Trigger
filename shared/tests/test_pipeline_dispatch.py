"""Tests for backend routing decisions that affect user-visible controls."""
from __future__ import annotations

import pytest

from shared import pipeline_dispatch


def test_explicit_speaker_count_goes_to_sortformer_post_hoc(monkeypatch):
    """An explicit count no longer reroutes to lite: sortformer honours it
    post-hoc by merging stitched labels down by voice similarity."""
    calls = {}

    monkeypatch.setattr(
        pipeline_dispatch,
        "_active",
        lambda _stage, _default: "sortformer",
    )

    def fake_sortformer(audio_path, segments, n_speakers=None, calendar_context=None):
        calls.update(
            audio_path=audio_path,
            segments=segments,
            n_speakers=n_speakers,
            calendar_context=calendar_context,
        )
        return {"backend": "sortformer"}

    monkeypatch.setattr("shared.diarize_sortformer.diarize", fake_sortformer)

    context = object()
    result = pipeline_dispatch.diarize(
        "/tmp/meeting.mp3",
        [{"start": 0, "end": 1, "text": "hello"}],
        n_speakers=2,
        calendar_context=context,
    )

    assert result == {"backend": "sortformer"}
    assert calls == {
        "audio_path": "/tmp/meeting.mp3",
        "segments": [{"start": 0, "end": 1, "text": "hello"}],
        "n_speakers": 2,
        "calendar_context": context,
    }


def _nemotron_refused(monkeypatch):
    monkeypatch.setattr(pipeline_dispatch, "_active", lambda _stage, _default: "nemotron")

    def refused(*_args, **_kwargs):
        raise RuntimeError('nemotron sidecar HTTP 401: {"detail":"missing or invalid X-Auth-Token"}')

    monkeypatch.setattr("shared.diarize_nemotron.diarize", refused)


def test_refused_nemotron_falls_back_to_sortformer_and_says_so(monkeypatch):
    """After a migration the Keychain token is missing; that used to leave a
    whole meeting under one speaker instead of detecting speakers locally."""
    _nemotron_refused(monkeypatch)
    monkeypatch.setattr(pipeline_dispatch, "_local_fallback_backends", lambda: ["sortformer", "lite"])
    monkeypatch.setattr("shared.diarize_sortformer.diarize",
                        lambda *a, **k: {"segments": [], "backend": "sortformer"})
    result = pipeline_dispatch.diarize("/tmp/m.mp3", [])
    assert result["backend"] == "sortformer"
    assert result["diarization_fallback"]["wanted"] == "nemotron"
    assert "401" in result["diarization_fallback"]["reason"]


def test_fallback_moves_on_to_lite_when_sortformer_fails(monkeypatch):
    _nemotron_refused(monkeypatch)
    monkeypatch.setattr(pipeline_dispatch, "_local_fallback_backends", lambda: ["sortformer", "lite"])

    def broken(*_a, **_k):
        raise RuntimeError("weights not downloaded")

    monkeypatch.setattr("shared.diarize_sortformer.diarize", broken)
    monkeypatch.setattr("shared.diarize_lite.diarize", lambda *a, **k: {"segments": [], "backend": "lite"})
    result = pipeline_dispatch.diarize("/tmp/m.mp3", [])
    assert result["diarization_fallback"]["used"] == "lite"


SPEECH = [{"start": 0, "end": 1, "text": "hello"}]
MONOLOGUE = {"backend": "nemotron", "segments": [
    {"start": 0, "end": 1, "text": "hello", "speaker_id": 0}
]}


def test_valid_single_speaker_does_not_retry_even_with_count_hint(monkeypatch):
    monkeypatch.setattr(pipeline_dispatch, "_active", lambda *_: "nemotron")
    monkeypatch.setattr("shared.diarize_nemotron.diarize", lambda *a, **k: dict(MONOLOGUE))
    monkeypatch.setattr(pipeline_dispatch, "_diarize_with",
                        lambda *a, **k: pytest.fail("A monologue is not a failure"))
    assert "diarization_fallback" not in pipeline_dispatch.diarize("meeting.mp3", SPEECH, n_speakers=7)


def test_local_nemotron_is_first_fallback_and_preserves_context(monkeypatch):
    _nemotron_refused(monkeypatch)
    monkeypatch.setattr(pipeline_dispatch, "_local_fallback_backends",
                        lambda: ["nemotron_local", "sortformer", "lite"])
    calls = []
    context = object()

    def local(backend, path, segments, count, calendar, options):
        calls.append((backend, path, segments, count, calendar, options))
        return {**MONOLOGUE, "backend": backend}

    monkeypatch.setattr(pipeline_dispatch, "_diarize_with", local)
    result = pipeline_dispatch.diarize("meeting.mp3", SPEECH, 2, context, pinned_intervals=[(0, 1)])
    assert calls == [("nemotron_local", "meeting.mp3", SPEECH, 2, context, {"pinned_intervals": [(0, 1)]})]
    assert result["diarization_fallback"]["used"] == "nemotron_local"


@pytest.mark.parametrize("bad_result", [None, {}, {"segments": []},
    {"segments": MONOLOGUE["segments"], "diarization_warning": "no_speech_turns"}])
def test_unusable_remote_result_tries_local(monkeypatch, bad_result):
    monkeypatch.setattr(pipeline_dispatch, "_active", lambda *_: "nemotron")
    monkeypatch.setattr("shared.diarize_nemotron.diarize", lambda *a, **k: bad_result)
    monkeypatch.setattr(pipeline_dispatch, "_local_fallback_backends", lambda: ["lite"])
    monkeypatch.setattr(pipeline_dispatch, "_diarize_with", lambda *a, **k: dict(MONOLOGUE))
    assert pipeline_dispatch.diarize("meeting.mp3", SPEECH)["diarization_fallback"]["used"] == "lite"


def test_broken_local_nemotron_then_sortformer_then_lite(monkeypatch):
    _nemotron_refused(monkeypatch)
    monkeypatch.setattr(pipeline_dispatch, "_local_fallback_backends",
                        lambda: ["nemotron_local", "sortformer", "lite"])
    calls = []

    def local(backend, *args):
        calls.append(backend)
        if backend != "lite":
            raise ImportError("incompatible package")
        return dict(MONOLOGUE)

    monkeypatch.setattr(pipeline_dispatch, "_diarize_with", local)
    result = pipeline_dispatch.diarize("meeting.mp3", SPEECH)
    assert calls == ["nemotron_local", "sortformer", "lite"]
    assert [row["backend"] for row in result["diarization_fallback"]["attempts"]] == [
        "nemotron", "nemotron_local", "sortformer"]


def test_all_failures_are_reported(monkeypatch):
    _nemotron_refused(monkeypatch)
    monkeypatch.setattr(pipeline_dispatch, "_local_fallback_backends", list)
    with pytest.raises(RuntimeError, match="No diarization backend succeeded") as exc:
        pipeline_dispatch.diarize("meeting.mp3", SPEECH)
    assert "401" in str(exc.value.__cause__)
