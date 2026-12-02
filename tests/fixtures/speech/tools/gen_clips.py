"""Generate a bank of spoken utterances with flite (CMU voices) as 16 kHz mono WAV.

Usage: ``python gen_clips.py OUT_DIR`` (needs ``flite`` and ``ffmpeg``).
"""

from __future__ import annotations

import json
import subprocess
import sys
import wave
from pathlib import Path

LINES = [
    "Where were you last night?",
    "I waited for you at the station until midnight.",
    "The train was late again.",
    "You should have called me.",
    "My phone was dead, I am sorry.",
    "Do you want some coffee?",
    "No thanks, I have to leave early tomorrow.",
    "Did you finish the report?",
    "Almost, I need one more hour.",
    "The meeting starts at nine.",
    "Who is going to present the results?",
    "Maria said she would do it.",
    "Have you seen the weather forecast?",
    "It is going to rain all weekend.",
    "Then we should cancel the picnic.",
    "Let us go to the museum instead.",
    "That sounds like a wonderful idea.",
    "I will buy the tickets online.",
    "Remember to bring your umbrella.",
    "Can you pass me the salt, please?",
    "This soup is really delicious.",
    "My grandmother taught me the recipe.",
    "We should open a small restaurant.",
    "Running a restaurant is very hard work.",
    "Nothing worth doing is ever easy.",
    "Look at the time, we are late.",
    "Hurry up, the taxi is waiting outside.",
    "I cannot find my keys anywhere.",
    "They are on the kitchen table.",
    "Thank you, you saved my life.",
    "Drive carefully, the roads are icy.",
    "Call me when you arrive at the hotel.",
    "The conference was much longer than expected.",
    "Did anyone ask about the budget?",
    "Only the director, and he seemed satisfied.",
    "We need to hire two more engineers.",
    "I know a few people who might be interested.",
    "Send me their names by Friday.",
    "Is there anything else on the agenda?",
    "No, that is everything for today.",
    "Good night, see you in the morning.",
    "Wait, I forgot to tell you something important.",
    "The landlord is raising the rent next month.",
    "How much more do we have to pay?",
    "Almost two hundred dollars.",
    "That is outrageous, we should complain.",
    "I already wrote him a letter.",
    "Did he answer?",
    "Not yet, but I will keep trying.",
    "Let us talk about it tomorrow.",
    "The children are finally asleep.",
    "Turn off the lights in the hallway.",
    "I think somebody is at the door.",
    "It is only the wind, go back to sleep.",
    "Are you sure about that?",
    "Absolutely, nobody comes here this late.",
    "Then why is the gate open?",
    "Maybe the neighbor forgot to close it.",
    "I am going to check anyway.",
    "Be careful, and take the flashlight.",
]
VOICES = ["slt", "rms", "awb", "kal"]
# Trim leading and trailing silence so each clip starts and ends with speech.
TRIM = (
    "silenceremove=start_periods=1:start_threshold=-50dB:stop_periods=1:"
    "stop_threshold=-50dB:stop_duration=0.2,areverse,"
    "silenceremove=start_periods=1:start_threshold=-50dB,areverse"
)


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    meta = []
    for i, line in enumerate(LINES):
        voice = VOICES[i % len(VOICES)]
        raw = out / f"u{i:03d}.raw.wav"
        wav = out / f"u{i:03d}.wav"
        subprocess.run(["flite", "-voice", voice, "-t", line, "-o", str(raw)], check=True)
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(raw)]
            + ["-ac", "1", "-ar", "16000", "-af", TRIM, str(wav)],
            check=True,
        )
        raw.unlink()
        with wave.open(str(wav)) as w:
            dur = w.getnframes() / w.getframerate()
        meta.append({"i": i, "voice": voice, "text": line, "duration": round(dur, 3)})
    (out / "clips.json").write_text(json.dumps(meta, indent=1))
    print(len(meta), "clips, total", round(sum(m["duration"] for m in meta), 1), "s")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
