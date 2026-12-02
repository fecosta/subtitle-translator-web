"""Synthetic Auto Sync fixtures built at test time from the committed speech recording.

``fixtures/speech/dialogue.opus`` is a 3-minute synthetic dialogue (see
``fixtures/speech/README.md``) and ``dialogue.json`` its exact timing. Videos
are muxed with ffmpeg (tiny gray picture, FLAC audio so decoding adds no
codec delay) and subtitles are derived arithmetically: a subtitle "made for"
a release with ``scale`` and ``offset`` has every time ``(T - offset) / scale``,
so the correction FFsubsync must find is exactly ``scale`` then ``offset``.
"""

from __future__ import annotations

import json
import random
import subprocess
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "speech"
DURATION = 180.0


def dialogue() -> list[tuple[float, float, str]]:
    data = json.loads((FIXTURE / "dialogue.json").read_text(encoding="utf-8"))
    return [(e["start"], e["end"], e["text"]) for e in data["entries"]]


def _ts(seconds: float, sep: str = ",") -> str:
    ms = max(0, int(round(seconds * 1000)))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{ms:03d}"


def srt_bytes(
    entries: list[tuple[float, float, str]] | None = None,
    *,
    scale: float = 1.0,
    offset: float = 0.0,
    crlf: bool = False,
    encoding: str = "utf-8",
    bom: bool = False,
    styled: bool = False,
) -> bytes:
    """An SRT whose correction is ``adjusted = scale × t + offset`` (seconds)."""
    entries = dialogue() if entries is None else entries
    newline = "\r\n" if crlf else "\n"
    blocks = []
    for n, (start, end, text) in enumerate(entries, 1):
        a, b = (start - offset) / scale, (end - offset) / scale
        if styled and n % 5 == 1:
            text = f"<i>{text}</i>"
        if styled and n % 7 == 3:
            text = f'<font color="#ffff00">{text}</font>{newline}- Ação, não?'
        blocks.append(f"{n}{newline}{_ts(a)} --> {_ts(b)}{newline}{text}{newline}")
    body = newline.join(blocks)
    data = body.encode(encoding)
    return (b"\xef\xbb\xbf" + data) if bom else data


def unrelated_entries(seed: int = 99) -> list[tuple[float, float, str]]:
    """Plausible dialogue timing that has nothing to do with the recording."""
    rng = random.Random(seed)
    entries = []
    t = 3.0
    while t < DURATION - 6:
        length = 1.0 + rng.random() * 2.2
        entries.append((round(t, 3), round(t + length, 3), f"Unrelated line {len(entries) + 1}"))
        t += length + 0.6 + rng.random() * 5.5
    return entries


def make_video(
    dest: Path,
    *,
    audio_delay: float = 0.0,
    music_bed: bool = False,
    silent: bool = False,
    no_audio: bool = False,
    commentary_track: bool = False,
    second_dialogue: bool = False,
    default_audio: int | None = None,
    embedded_srt: bytes | None = None,
    container: str = "matroska",
) -> Path:
    """Mux a test video. The picture is irrelevant; the audio carries the dialogue."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=gray:s=64x36:r=2:d={DURATION}",
    ]
    if no_audio:
        args += ["-map", "0:v", "-c:v", "mpeg4", "-q:v", "31", "-f", container, str(dest)]
        subprocess.run(args, check=True, capture_output=True, timeout=120)
        return dest
    if silent:
        args += ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=mono:d={DURATION}"]
    else:
        if audio_delay:
            args += ["-itsoffset", f"{audio_delay}"]
        args += ["-i", str(FIXTURE / "dialogue.opus")]
    inputs = 2
    maps = ["-map", "0:v", "-map", "1:a"] if not music_bed else ["-map", "0:v"]
    filters: list[str] = []
    if music_bed:
        args += ["-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=48000:d={DURATION}"]
        args += ["-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=48000:d={DURATION}"]
        filters = [
            "-filter_complex",
            "[2:a]volume=0.05[s1];[3:a]volume=0.04[s2];[1:a][s1][s2]amix=inputs=3:normalize=0[mix]",
        ]
        maps += ["-map", "[mix]"]
        inputs = 4
    extra_audio: list[str] = []
    if commentary_track:
        args += ["-f", "lavfi", "-i", f"sine=frequency=500:sample_rate=48000:d={DURATION}"]
        maps += ["-map", f"{inputs}:a"]
        extra_audio.append("commentary")
        inputs += 1
    if second_dialogue:
        args += ["-i", str(FIXTURE / "dialogue.opus")]
        maps += ["-map", f"{inputs}:a"]
        extra_audio.append("dialogue")
        inputs += 1
    if embedded_srt is not None:
        srt = dest.with_suffix(".embedded.srt.tmp")
        srt.write_bytes(embedded_srt)
        args += ["-i", str(srt)]
        maps += ["-map", f"{inputs}:s"]
        inputs += 1
    args += filters + maps
    args += ["-c:v", "mpeg4", "-q:v", "31", "-c:a", "flac", "-ar", "48000"]
    if embedded_srt is not None:
        args += ["-c:s", "srt" if container == "matroska" else "mov_text"]
        args += ["-metadata:s:s:0", "language=eng"]
    args += ["-metadata:s:a:0", "language=eng"]
    for n, kind in enumerate(extra_audio, 1):
        if kind == "commentary":
            args += [f"-metadata:s:a:{n}", "title=Director's commentary"]
            args += [f"-disposition:a:{n}", "comment"]
        else:
            args += [f"-metadata:s:a:{n}", "language=por"]
    for n in range(1 + len(extra_audio)):
        if default_audio == n:
            args += [f"-disposition:a:{n}", "default"]
        elif n == 0 or extra_audio[n - 1] != "commentary":
            args += [f"-disposition:a:{n}", "0"]
    args += ["-f", container, str(dest)]
    subprocess.run(args, check=True, capture_output=True, timeout=120)
    if embedded_srt is not None:
        dest.with_suffix(".embedded.srt.tmp").unlink(missing_ok=True)
    return dest
