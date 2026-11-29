"""Shared test helpers: SRT/media fixtures, fake mountinfo, deterministic fake OpenAI."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import subtranslate.coverage as _cli_coverage

from subtitle_web.engine import library as _web_library

# Captured at import, before any fixture patches them.
REAL_CLI_PROBE = _cli_coverage.probe_video_subtitles
REAL_WEB_PROBE = _web_library.probe_subtitle_streams


class NoBackoffTime:
    """Stand-in for the CLI translator's ``time`` module with an instant ``sleep``.

    The CLI backs off with ``time.sleep(2**attempt)``. Patching ``time.sleep``
    itself would disable sleeping process-wide and turn every polling loop
    (worker, test waits, the dev server) into a busy-wait, so only the CLI
    module's reference is swapped.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)

    @staticmethod
    def sleep(_seconds: float) -> None:
        return None


SAMPLE_TEXTS = [
    "Hello there.",
    "How are you doing today?",
    "I'm fine, thanks.",
    "<i>Where were you last night?</i>",
    "We need to talk.",
    "Not now.",
    "Then when?",
    "Tomorrow, I promise.",
    "- Okay.\n- Good.",
    "Goodbye.",
]


def srt_text(texts: list[str] | None = None, *, start_ms: int = 1000, step_ms: int = 2500) -> str:
    texts = texts if texts is not None else SAMPLE_TEXTS
    blocks = []
    for index, text in enumerate(texts, 1):
        start = start_ms + (index - 1) * step_ms
        end = start + 2000
        blocks.append(f"{index}\n{_ts(start)} --> {_ts(end)}\n{text}\n")
    return "\n".join(blocks) + "\n"


def _ts(ms: int) -> str:
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def write_srt(path: Path, texts: list[str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(srt_text(texts), encoding="utf-8")
    return path


def fake_video(path: Path, streams: list[dict[str, Any]] | None = None) -> Path:
    """A placeholder 'video' whose content describes its ffprobe streams (see fake_prober)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"streams": streams or []}), encoding="utf-8")
    return path


def stream(
    index: int,
    codec: str = "subrip",
    lang: str | None = "eng",
    title: str = "",
    forced: bool = False,
    hi: bool = False,
    comment: bool = False,
) -> dict[str, Any]:
    tags: dict[str, Any] = {}
    if lang:
        tags["language"] = lang
    if title:
        tags["title"] = title
    disposition = {"forced": int(forced), "hearing_impaired": int(hi)}
    if comment:
        disposition["comment"] = 1
    return {
        "index": index,
        "codec_name": codec,
        "tags": tags,
        "disposition": disposition,
    }


def fake_prober(video: Path):
    """Stand-in for subtranslate.coverage.probe_video_subtitles using the CLI parser."""
    from subtranslate.coverage import _parse_embedded_stream

    try:
        data = json.loads(video.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], f"ffprobe failed for {video.name}: invalid data"
    if data.get("error"):
        return [], f"ffprobe failed for {video.name}: {data['error']}"
    return [
        _parse_embedded_stream(s, i, video) for i, s in enumerate(data.get("streams", []))
    ], None


def fake_web_prober(video: Path):
    """Stand-in for subtitle_web.engine.library.probe_subtitle_streams (adds dispositions)."""
    from subtitle_web.engine.library import disposition_of

    streams, error = fake_prober(video)
    if error:
        return streams, error, None
    data = json.loads(video.read_text(encoding="utf-8"))
    return (
        streams,
        None,
        {i: disposition_of(s) for i, s in enumerate(data.get("streams", []))},
    )


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_hashes(root: Path) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            result[str(path.relative_to(root))] = sha256(path)
    return result


def write_mountinfo(
    path: Path,
    mount_point: Path,
    *,
    fstype: str = "cifs",
    source: str = "//nas.test/data",
    device: str | None = None,
) -> None:
    if device is None:
        st = os.stat(mount_point)
        device = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    root_st = os.stat("/")
    lines = [
        f"21 1 {os.major(root_st.st_dev)}:{os.minor(root_st.st_dev)} / / rw,relatime "
        "shared:1 - btrfs /dev/root rw",
        f"99 21 {device} /media {_esc(str(mount_point))} rw,relatime - {fstype} {source} rw",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _esc(value: str) -> str:
    return value.replace("\\", "\\134").replace(" ", "\\040").replace("\t", "\\011")


# ---------------------------------------------------------------------------
# Fake OpenAI
# ---------------------------------------------------------------------------


@dataclass
class FakeOpenAI:
    """Deterministic chat.completions.create replacement.

    Translates every entry marked ``translate: true`` as ``"[<target>] <text>"``.
    ``script`` is a list consumed one per call: ``None`` = normal response, an
    exception instance = raised, a callable(payload) -> list[str] = custom texts.
    """

    script: list[Any] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    usage: tuple[int, int] = (120, 80)
    hook: Any = None

    def __post_init__(self) -> None:
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.hook is not None:
            self.hook(len(self.calls), kwargs)
        payload = json.loads(kwargs["messages"][-1]["content"])
        action = self.script.pop(0) if self.script else None
        if isinstance(action, BaseException):
            raise action
        targets = [s for s in payload["subtitles"] if s["translate"]]
        if callable(action):
            texts = action(payload)
        else:
            texts = [f"[{payload['target_language']}] {s['text']}" for s in targets]
        content = json.dumps({"subtitles": [{"text": t} for t in texts]}, ensure_ascii=False)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=self.usage[0], completion_tokens=self.usage[1]),
        )


def _request() -> httpx.Request:
    return httpx.Request("POST", "https://api.openai.com/v1/chat/completions")


def timeout_error() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=_request())


def connection_error() -> openai.APIConnectionError:
    return openai.APIConnectionError(request=_request())


def auth_error() -> openai.AuthenticationError:
    response = httpx.Response(401, request=_request(), json={"error": {"message": "bad key"}})
    return openai.AuthenticationError(
        "Incorrect API key provided: sk-abc123456789xyz", response=response, body=None
    )


def rate_limit_error() -> openai.RateLimitError:
    response = httpx.Response(429, request=_request(), json={"error": {"message": "slow down"}})
    return openai.RateLimitError("rate limited", response=response, body=None)


# ---------------------------------------------------------------------------
# Real media (ffmpeg)
# ---------------------------------------------------------------------------


def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_real_video(path: Path, subtitles: list[dict[str, Any]], workdir: Path) -> Path:
    """Create a tiny MKV with real subtitle streams.

    ``subtitles``: list of {"texts": [...], "lang": "eng", "forced": bool, "title": str}.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=32x32:d=30:r=1",
    ]
    for index, sub in enumerate(subtitles):
        srt = write_srt(workdir / f"{path.stem}-in-{index}.srt", sub["texts"])
        args += ["-i", str(srt)]
    args += ["-map", "0:v"]
    for index in range(len(subtitles)):
        args += ["-map", f"{index + 1}:s"]
    args += ["-c:v", "mpeg4", "-c:s", "srt"]
    for index, sub in enumerate(subtitles):
        if sub.get("lang"):
            args += [f"-metadata:s:s:{index}", f"language={sub['lang']}"]
        if sub.get("title"):
            args += [f"-metadata:s:s:{index}", f"title={sub['title']}"]
        flags = [name for name in ("forced", "comment", "hearing_impaired") if sub.get(name)]
        args += [f"-disposition:s:{index}", "+".join(flags) if flags else "0"]
    args.append(str(path))
    subprocess.run(args, check=True, timeout=60)
    return path
