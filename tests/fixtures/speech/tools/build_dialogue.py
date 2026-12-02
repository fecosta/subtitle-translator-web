"""Assemble a dialogue timeline from the clip bank, with its exactly-timed SRT."""
import json, random, subprocess, sys, wave
from pathlib import Path
import numpy as np

clips_dir, out_dir = Path(sys.argv[1]), Path(sys.argv[2])
duration = float(sys.argv[3]) if len(sys.argv) > 3 else 600.0
mode = sys.argv[4] if len(sys.argv) > 4 else "normal"   # normal | sparse | music
seed = int(sys.argv[5]) if len(sys.argv) > 5 else 7
out_dir.mkdir(parents=True, exist_ok=True)
meta = json.loads((clips_dir / "clips.json").read_text())
SR = 16000
rng = random.Random(seed)
audio = np.zeros(int(duration * SR), dtype=np.float32)
pcm = {}
for m in meta:
    with wave.open(str(clips_dir / f"u{m['i']:03d}.wav")) as w:
        pcm[m["i"]] = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
entries = []
t = 4.0 + rng.random() * 3
k = 0
while True:
    if mode == "sparse":
        gap = rng.choice([1.0, 2.0, 25.0, 40.0, 60.0])
    else:
        gap = 0.6 + rng.random() * 5.5
    m = meta[k % len(meta)]; k += 1
    clip = pcm[m["i"]]
    if t + len(clip) / SR + 2 > duration:
        break
    s = int(t * SR)
    audio[s:s + len(clip)] += clip * 0.8
    entries.append((round(t, 3), round(t + len(clip) / SR + 0.15, 3), m["text"]))
    t += len(clip) / SR + gap
# background: low noise everywhere
audio += np.random.default_rng(seed).normal(0, 0.003, len(audio)).astype(np.float32)
if mode == "music":
    # music-like bed (chords with tremolo) under the whole programme
    tt = np.arange(len(audio)) / SR
    bed = sum(np.sin(2 * np.pi * f * tt) for f in (220, 277.18, 329.63, 440)) * 0.02 * (1 + 0.5 * np.sin(2 * np.pi * 0.5 * tt))
    audio += bed.astype(np.float32)
audio = np.clip(audio, -1, 1)
with wave.open(str(out_dir / "speech.wav"), "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
    w.writeframes((audio * 32767).astype(np.int16).tobytes())

def ts(x):
    ms = int(round(x * 1000)); h, ms = divmod(ms, 3600000); mi, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{mi:02d}:{s:02d},{ms:03d}"
with open(out_dir / "correct.srt", "w") as f:
    for n, (a, b, text) in enumerate(entries, 1):
        f.write(f"{n}\n{ts(a)} --> {ts(b)}\n{text}\n\n")
(out_dir / "entries.json").write_text(json.dumps(entries))
print(len(entries), "entries; speech", round(sum(b - a for a, b, _ in entries), 1), "s of", duration)
