"""A stand-in speech worker for the v1.4.1 tests: the real worker, a fake recognizer.

The real ``speech/worker.py`` runs in a thread on a temporary spool; only
``whisper-cli`` is replaced by ``FAKE_WHISPER``, a small script that writes
whisper.cpp's ``-ojf`` JSON for the dialogue that is *really* in the synthetic
clip at that time (``fixtures/speech/dialogue.json``). The audio samples are
cut by the application's real ffmpeg extraction; the test wrapper only leaves
a sidecar next to each sample saying where it starts, and optionally how far
the "recognized" speech is moved (to model a part with other timing) or how
long recognition takes (to test cancellation).
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

from subtitle_web.speech import worker as worker_mod

from .sync_fixtures import dialogue

FAKE_WHISPER = r"""#!{python}
import json, sys, time
args = sys.argv[1:]
wav = args[args.index("-f") + 1]
prefix = args[args.index("-of") + 1]
meta = json.load(open(wav + ".meta"))
time.sleep(meta.get("sleep", 0))
if meta.get("fail"):
    sys.exit(3)
start, length = meta["start_ms"], meta["duration_ms"]
tokens = []
for line_start, line_end, text in meta["lines"]:
    begin = line_start + meta.get("shift_ms", 0) - start
    words = text.split()
    step = max(1, (line_end - line_start) // max(1, len(words)))
    for n, word in enumerate(words):
        t = begin + n * step
        if 0 <= t < length:
            tokens.append({{"text": " " + word, "offsets": {{"from": t, "to": t + step}},
                           "p": 0.9, "t_dtw": int((t + 250) / 10)}})
begin = {{"text": "[_BEG_]", "offsets": {{"from": 0, "to": 0}}}}
doc = {{"transcription": [{{"text": "", "tokens": [begin] + tokens}}]}}
open(prefix + ".json", "w").write(json.dumps(doc))
"""


class FakeSpeech:
    """Controls what the fake recognizer hears in each sample (by sample number)."""

    def __init__(self) -> None:
        self.shift_ms: dict[int, int] = {}
        self.sleep = 0.0
        self.fail = False
        self.words: list[tuple[float, float, str]] = dialogue()
        self.samples: list[tuple[int, int]] = []

    def wrap(self, real: Any) -> Any:
        def extract(media_fd, stream, start_ms, duration_ms, out, **kwargs):
            size = real(media_fd, stream, start_ms, duration_ms, out, **kwargs)
            number = len(list(out.parent.glob("w*.wav.meta")))
            self.samples.append((start_ms, duration_ms))
            meta = {
                "start_ms": start_ms,
                "duration_ms": duration_ms,
                "shift_ms": self.shift_ms.get(number, 0),
                "sleep": self.sleep,
                "fail": self.fail,
                "lines": [(round(a * 1000), round(b * 1000), t) for a, b, t in self.words],
            }
            Path(str(out) + ".meta").write_text(json.dumps(meta), encoding="utf-8")
            return size

        return extract


def install(monkeypatch: Any, tmp_path: Path) -> tuple[Path, FakeSpeech, Any]:
    """A running worker on ``tmp_path/spool`` (returns the spool, the control and a stop)."""
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    script = tmp_path / "fake-whisper"
    script.write_text(FAKE_WHISPER.format(python=sys.executable), encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setattr(worker_mod, "WHISPER", str(script))
    monkeypatch.setattr(worker_mod, "HEARTBEAT_SECONDS", 0.5)
    monkeypatch.setattr(
        worker_mod,
        "model_status",
        lambda path=None: {
            "name": worker_mod.MODEL_NAME,
            "sha256": worker_mod.MODEL_SHA256,
            "verified": True,
        },
    )
    monkeypatch.setattr(
        worker_mod,
        "runtime_status",
        lambda: {
            "engine": "whisper.cpp",
            "version": worker_mod.WHISPER_VERSION,
            "commit": worker_mod.WHISPER_COMMIT,
            "threads": 2,
            "available": True,
        },
    )
    fake = FakeSpeech()
    from subtitle_web.speech import service as service_mod

    monkeypatch.setattr(service_mod, "extract_window", fake.wrap(service_mod.extract_window))
    speech_worker = worker_mod.Worker(spool=spool, model=tmp_path / "model.bin")
    thread = threading.Thread(target=speech_worker.run_forever, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not (spool / "heartbeat.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    def stop() -> None:
        speech_worker.stopping.set()
        thread.join(timeout=10)

    return spool, fake, stop
