"""Private subprocess entry point for isolated local diarization runtimes."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace


def _namespace(value):
    if isinstance(value, dict):
        return SimpleNamespace(**{k: _namespace(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_namespace(v) for v in value]
    return value


def main():
    action, backend = sys.argv[1:3]
    from shared.diarization_runtime import runtime_root
    if backend == "nemotron_local":
        from shared import diarize_nemotron_local as engine
    elif backend == "sortformer":
        from shared import diarize_sortformer as engine
    else:
        raise ValueError(f"Unknown local diarizer: {backend}")
    if action == "prepare":
        if backend == "nemotron_local":
            engine.prepare(runtime_root(backend) / "model")
        else:
            import numpy as np
            model = engine._load_diarizer()
            engine._run_window(model, np.zeros(16000, dtype=np.float32), 0)
            model.save_to(str(runtime_root(backend) / "model.nemo"))
        return
    if backend == "sortformer":
        os.environ["HIDOCK_SORTFORMER_MODEL_PATH"] = str(runtime_root(backend) / "model.nemo")
    if action == "check":
        import numpy as np
        if backend == "nemotron_local":
            processor, model = engine.load_model(runtime_root(backend) / "model")
            engine.predict(np.zeros(16000, dtype=np.float32), processor, model)
        else:
            engine._run_window(engine._load_diarizer(), np.zeros(16000, dtype=np.float32), 0)
        return
    if action != "run":
        raise ValueError(f"Unknown action: {action}")
    request = json.loads(Path(sys.argv[3]).read_text())
    result = engine.diarize(request["audio_path"], request["segments"],
                            n_speakers=request["n_speakers"],
                            calendar_context=_namespace(request["context"]), **request["options"])
    Path(sys.argv[4]).write_text(json.dumps(result, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
