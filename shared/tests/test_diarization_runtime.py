"""Offline subprocess isolation and readiness, without downloading heavy models."""
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from shared import diarization_runtime as runtime
from shared.calendar_context import CalendarContext, CalendarEvent
from shared.diarization_worker import _namespace


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "runtime_root", lambda backend: tmp_path / backend)
    root = runtime.runtime_root("nemotron_local")
    python = runtime.runtime_python("nemotron_local")
    python.parent.mkdir(parents=True)
    python.touch()
    (root / "model").mkdir()
    (root / "model/config.json").write_text("{}")
    (root / "model/model.safetensors").touch()
    (root / "ready.json").write_text(json.dumps({
        "version": runtime.RUNTIME_VERSION, "packages": runtime.PACKAGES["nemotron_local"]}))
    return root


def test_marker_requires_runtime_weights_and_matching_requirements(installed):
    assert runtime.available("nemotron_local")
    (installed / "model/model.safetensors").unlink()
    assert not runtime.available("nemotron_local")
    (installed / "model/model.safetensors").touch()
    (installed / "ready.json").write_text('{"version": 0}')
    assert not runtime.available("nemotron_local")


def test_subprocess_is_offline_and_preserves_calendar_and_options(installed, monkeypatch):
    when = datetime(2026, 11, 5, tzinfo=UTC)
    context = CalendarContext(candidate_names=frozenset({"Participant"}), selected_event_id="event",
                              events=(CalendarEvent(id="event", title="Meeting", start=when, end=when),))
    monkeypatch.setenv("HIDOCK_NEMOTRON_TOKEN", "private")
    paths = []

    def run(command, **kwargs):
        request_path, output = map(Path, command[-2:])
        paths.append(request_path)
        request = json.loads(request_path.read_text())
        restored = _namespace(request["context"])
        assert restored.candidate_names == ["Participant"]
        assert restored.events[0].id == "event"
        assert request["options"] == {"pinned_intervals": [[0, 1]]}
        assert request["n_speakers"] == 2
        assert kwargs["env"]["HF_HUB_OFFLINE"] == "1"
        assert kwargs["env"]["HIDOCK_MODELS_OFFLINE"] == "1"
        assert "HIDOCK_NEMOTRON_TOKEN" not in kwargs["env"]
        output.write_text('{"segments": [], "backend": "nemotron_local"}')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runtime.subprocess, "run", run)
    result = runtime.diarize("nemotron_local", "meeting.mp3", [], 2, context, pinned_intervals=[(0, 1)])
    assert result["backend"] == "nemotron_local"
    assert not paths[0].exists()


def test_failed_worker_does_not_leak_private_logs(installed, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k:
                        SimpleNamespace(returncode=1, stderr="private transcript", stdout=""))
    with pytest.raises(RuntimeError) as exc:
        runtime.diarize("nemotron_local", "meeting.mp3", [])
    assert "private transcript" not in str(exc.value)


def test_failed_install_never_marks_ready(installed, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "pip")
    # CI runs 3.11, where install() would stop earlier looking for a 3.12+ interpreter.
    monkeypatch.setattr(runtime, "_base_python", lambda: "python3")
    monkeypatch.setattr(runtime.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        runtime.install("nemotron_local")
    assert not runtime.available("nemotron_local")


def test_offline_worker_never_downloads_missing_naming_weights(tmp_path, monkeypatch):
    from shared import models
    monkeypatch.setenv("HIDOCK_MODELS_OFFLINE", "1")
    monkeypatch.setattr(models, "MODELS_DIR", tmp_path)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("Unexpected download"))
    with pytest.raises(FileNotFoundError, match="offline"):
        models.download_model_if_needed("https://example.com/model", "missing.onnx")
    cached = tmp_path / "cached.onnx"
    cached.write_bytes(b"x" * 2000)
    assert models.download_model_if_needed("https://example.com/model", cached.name) == cached


def test_runtime_delete_removes_only_selected_backend(installed):
    assert runtime.delete("nemotron_local")
    assert not installed.exists()
    assert not runtime.delete("nemotron_local")
