"""Assemble a dialogue timeline from the clip bank, with its exactly-timed SRT.

Usage: ``python build_dialogue.py CLIPS_DIR OUT_DIR [SECONDS] [normal|sparse|music] [SEED]``.
The committed fixture was built with ``CLIPS_DIR OUT_DIR 180 normal 7``.
"""

from __future__ import annotations

import json
import random
import sys
import wave
from pathlib import Path

import numpy as np

SR = 16000


def ts(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    mi, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{mi:02d}:{s:02d},{ms:03d}"


def main(clips_dir: Path, out_dir: Path, duration: float, mode: str, seed: int) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = json.loads((clips_dir / "clips.json").read_text())
    rng = random.Random(seed)
    audio = np.zeros(int(duration * SR), dtype=np.float32)
    pcm = {}
    for m in meta:
        with wave.open(str(clips_dir / f"u{m['i']:03d}.wav")) as w:
            frames = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
            pcm[m["i"]] = frames.astype(np.float32) / 32768
    entries = []
    t = 4.0 + rng.random() * 3
    k = 0
    while True:
        if mode == "sparse":
            gap = rng.choice([1.0, 2.0, 25.0, 40.0, 60.0])
        else:
            gap = 0.6 + rng.random() * 5.5
        m = meta[k % len(meta)]
        k += 1
        clip = pcm[m["i"]]
        if t + len(clip) / SR + 2 > duration:
            break
        start = int(t * SR)
        audio[start : start + len(clip)] += clip * 0.8
        entries.append((round(t, 3), round(t + len(clip) / SR + 0.15, 3), m["text"]))
        t += len(clip) / SR + gap
    # Background: low noise everywhere.
    audio += np.random.default_rng(seed).normal(0, 0.003, len(audio)).astype(np.float32)
    if mode == "music":
        # A music-like bed (chords with tremolo) under the whole programme.
        tt = np.arange(len(audio)) / SR
        chords = sum(np.sin(2 * np.pi * f * tt) for f in (220, 277.18, 329.63, 440))
        audio += (chords * 0.02 * (1 + 0.5 * np.sin(2 * np.pi * 0.5 * tt))).astype(np.float32)
    audio = np.clip(audio, -1, 1)
    with wave.open(str(out_dir / "speech.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((audio * 32767).astype(np.int16).tobytes())
    with open(out_dir / "correct.srt", "w") as f:
        for n, (a, b, text) in enumerate(entries, 1):
            f.write(f"{n}\n{ts(a)} --> {ts(b)}\n{text}\n\n")
    (out_dir / "entries.json").write_text(json.dumps(entries))
    speech = round(sum(b - a for a, b, _ in entries), 1)
    print(len(entries), "entries; speech", speech, "s of", duration)


if __name__ == "__main__":
    args = sys.argv[1:]
    main(
        Path(args[0]),
        Path(args[1]),
        float(args[2]) if len(args) > 2 else 600.0,
        args[3] if len(args) > 3 else "normal",
        int(args[4]) if len(args) > 4 else 7,
    )
