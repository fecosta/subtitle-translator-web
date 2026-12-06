"""Speech worker (v1.4.1): runs whisper.cpp on audio samples handed over through a spool.

This file is the whole program of the optional ``speech-worker`` container
(docker-compose profile ``speech``). It uses the standard library only and
never imports the application. The container has no network, no secrets, no
media library, a read-only model and its own CPU and memory limits; the only
thing it shares with the application is the spool directory below.

Spool layout (``SPOOL``, created by the operator, owned by the app's uid):

``queue/<id>/``   a complete request, renamed in atomically by the application
``work/<id>/``    a request this worker claimed (renamed from ``queue``)
    ``request.json``    ``{"version": 1, "language": "en", "windows": [{"file": "w0.wav"}]}``
    ``w<N>.wav``        16 kHz mono PCM WAV written by the application (<= 2 MiB)
    ``cancel``          written by the application to stop the request
    ``progress.json``   ``{"done": n, "total": m, "current": i}``
    ``w<N>.json``       whisper.cpp output (``-ojf``), at most ``MAX_OUTPUT_BYTES``
    ``done.json``       ``{"status": "completed" | "failed" | "cancelled", ...}``, written last
``heartbeat.json``  liveness, model integrity and runtime identity, every few seconds

Every inference runs ``whisper-cli`` in its own process group with a time
limit; a cancel file, a timeout or the worker's own shutdown kills the whole
group. One request is processed at a time. Nothing is downloaded: the model
must already be provisioned, and its SHA-256 is checked once at start.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import resource
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
# The research configuration (docs/research/hybrid-auto-sync-feasibility.md).
MODEL_NAME = "ggml-base.bin"
MODEL_SHA256 = "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe"
MODEL_BYTES = 147_951_465
WHISPER_VERSION = "v1.9.6"
WHISPER_COMMIT = "96ec4d9823e9d0211944172da35f9f29134af990"

MAX_WINDOWS = 6
MAX_WAV_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024
HEARTBEAT_SECONDS = 5.0
POLL_SECONDS = 0.2
_ID = re.compile(r"^[0-9a-f]{32}$")
_WAV = re.compile(r"^w[0-9]\.wav$")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


SPOOL = Path(os.environ.get("ST_SPEECH_SPOOL", "/spool"))
MODEL = Path(os.environ.get("ST_SPEECH_MODEL", f"/models/{MODEL_NAME}"))
WHISPER = os.environ.get("ST_SPEECH_WHISPER", "/opt/whisper/whisper-cli")
THREADS = max(1, min(8, int(_env_float("ST_SPEECH_THREADS", 2))))
WINDOW_TIMEOUT = max(10.0, _env_float("ST_SPEECH_WINDOW_TIMEOUT_SECONDS", 90.0))


def whisper_args(model: Path, wav: Path, out_prefix: Path, language: str) -> list[str]:
    """whisper-cli arguments: the research's sampled-window configuration.

    Greedy decoding (``-bs 1 -bo 1``), CPU only (``-ng``), JSON with token
    details (``-ojf``) and DTW token timestamps for the base model
    (``--dtw base``), which need flash attention off (``-nfa``).
    """
    return [
        WHISPER,
        "-m",
        str(model),
        "-f",
        str(wav),
        "-t",
        str(THREADS),
        "-l",
        language,
        "-ojf",
        "-of",
        str(out_prefix),
        "-ng",
        "-bs",
        "1",
        "-bo",
        "1",
        "--dtw",
        "base",
        "-nfa",
    ]


# ---------------------------------------------------------------------- files


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomic: the reader sees the old file or the complete new one."""
    tmp = path.with_name(f".{path.name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, separators=(",", ":"))
    os.replace(tmp, path)


def _regular(path: Path, limit: int) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(st.st_mode) and 0 < st.st_size <= limit


def _read_json(path: Path, limit: int) -> dict[str, Any]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("too large")
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def model_status(path: Path = MODEL) -> dict[str, Any]:
    """Whether the provisioned model is exactly the pinned one (full SHA-256)."""
    info: dict[str, Any] = {"name": MODEL_NAME, "expected_sha256": MODEL_SHA256, "verified": False}
    try:
        st = os.stat(path)
        info["bytes"] = st.st_size
        if st.st_size != MODEL_BYTES:
            info["error"] = "unexpected size"
            return info
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        info["sha256"] = digest.hexdigest()
        info["verified"] = info["sha256"] == MODEL_SHA256
        if not info["verified"]:
            info["error"] = "checksum mismatch"
    except OSError as exc:
        info["error"] = f"not readable ({exc.strerror or type(exc).__name__})"
    return info


def runtime_status() -> dict[str, Any]:
    info: dict[str, Any] = {
        "engine": "whisper.cpp",
        "version": WHISPER_VERSION,
        "commit": WHISPER_COMMIT,
        "threads": THREADS,
        "window_timeout_seconds": WINDOW_TIMEOUT,
        "available": os.access(WHISPER, os.X_OK),
    }
    with contextlib.suppress(OSError):
        built = Path(WHISPER).with_name("COMMIT").read_text().strip()
        info["built_commit"] = built
        info["available"] = info["available"] and built == WHISPER_COMMIT
    return info


# --------------------------------------------------------------------- worker


class Worker:
    def __init__(self, spool: Path = SPOOL, model: Path = MODEL) -> None:
        self.spool = spool
        self.model_path = model
        self.queue = spool / "queue"
        self.work = spool / "work"
        self.model: dict[str, Any] = {}
        self.model_signature: tuple[int, ...] | None = None
        self.runtime: dict[str, Any] = {}
        self.busy: str | None = None
        self.stopping = threading.Event()
        self.started = time.time()
        self.processed = 0

    # -- lifecycle
    def prepare(self) -> None:
        for directory in (self.queue, self.work):
            directory.mkdir(mode=0o700, exist_ok=True)
        self.model_signature = self._model_signature()
        self.model = model_status(self.model_path)
        self.runtime = runtime_status()
        # Requests claimed by an earlier run of this worker were not finished.
        for leftover in self._dirs(self.work):
            if not (leftover / "done.json").exists():
                with contextlib.suppress(OSError):
                    _write_json(
                        leftover / "done.json",
                        {"status": "failed", "error": "The speech worker restarted"},
                    )
        self.heartbeat()

    def _model_signature(self) -> tuple[int, ...] | None:
        try:
            st = os.stat(self.model_path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def recheck_model(self) -> None:
        """Hash the model again if the file changed since it was verified."""
        signature = self._model_signature()
        if signature != self.model_signature:
            self.model_signature = signature
            self.model = model_status(self.model_path)
            self.heartbeat()

    def ready(self) -> bool:
        return bool(self.model.get("verified")) and bool(self.runtime.get("available"))

    def heartbeat(self) -> None:
        with contextlib.suppress(OSError):
            _write_json(
                self.spool / "heartbeat.json",
                {
                    "version": PROTOCOL_VERSION,
                    "time": time.time(),
                    "started": self.started,
                    "pid": os.getpid(),
                    "busy": self.busy is not None,
                    "processed": self.processed,
                    "ready": self.ready(),
                    "model": {k: v for k, v in self.model.items() if k != "expected_sha256"},
                    "runtime": self.runtime,
                },
            )

    @staticmethod
    def _dirs(parent: Path) -> list[Path]:
        """Request directories, oldest first (entries may vanish while listed)."""
        found: list[tuple[float, Path]] = []
        try:
            entries = list(os.scandir(parent))
        except OSError:
            return []
        for e in entries:
            with contextlib.suppress(OSError):
                if _ID.match(e.name) and e.is_dir(follow_symlinks=False):
                    found.append((e.stat(follow_symlinks=False).st_mtime, Path(e.path)))
        return [path for _mtime, path in sorted(found)]

    def claim(self) -> Path | None:
        for candidate in self._dirs(self.queue):
            target = self.work / candidate.name
            try:
                os.rename(candidate, target)
            except OSError:
                continue  # taken back by the application, or a name clash
            return target
        return None

    def run_forever(self) -> None:
        self.prepare()
        beat = threading.Thread(target=self._beat, name="heartbeat", daemon=True)
        beat.start()
        while not self.stopping.is_set():
            request = self.claim()
            if request is None:
                self.stopping.wait(0.5)
                continue
            self.busy = request.name
            try:
                self.process(request)
            finally:
                self.busy = None
                self.processed += 1
                self.heartbeat()

    def _beat(self) -> None:
        while not self.stopping.is_set():
            self.heartbeat()
            self.stopping.wait(HEARTBEAT_SECONDS)

    # -- one request
    def process(self, request: Path) -> None:
        started = time.monotonic()
        done: dict[str, Any] = {"status": "failed", "windows": []}
        try:
            self.recheck_model()
            if not self.ready():
                done["error"] = (
                    "The speech model is not verified"
                    if not self.model.get("verified")
                    else "The whisper.cpp runtime is not available"
                )
                return
            try:
                spec = _read_json(request / "request.json", MAX_REQUEST_BYTES)
                windows = self._validate(request, spec)
            except (OSError, ValueError) as exc:
                done["error"] = f"Invalid request ({type(exc).__name__})"
                return
            total = len(windows)
            _write_json(request / "progress.json", {"done": 0, "total": total, "current": 0})
            for number, name in enumerate(windows):
                if self._cancelled(request):
                    done["status"] = "cancelled"
                    return
                _write_json(
                    request / "progress.json",
                    {"done": number, "total": total, "current": number + 1},
                )
                outcome = self._transcribe(request, name, spec["language"], number)
                done["windows"].append(outcome)
                if outcome["status"] == "cancelled":
                    done["status"] = "cancelled"
                    return
                if outcome["status"] == "timeout":
                    done["error"] = (
                        f"Audio sample {number + 1} was not transcribed within "
                        f"{WINDOW_TIMEOUT:.0f} s"
                    )
                    return
            _write_json(
                request / "progress.json", {"done": total, "total": total, "current": total}
            )
            done["status"] = "completed"
        except Exception as exc:  # noqa: BLE001 - one request never stops the worker
            done["status"] = "failed"
            done["error"] = f"The speech worker failed ({type(exc).__name__})"
        finally:
            done["seconds"] = round(time.monotonic() - started, 2)
            done["model"] = {k: self.model.get(k) for k in ("name", "sha256", "verified")}
            done["runtime"] = {
                k: self.runtime.get(k) for k in ("engine", "version", "commit", "threads")
            }
            with contextlib.suppress(OSError):
                _write_json(request / "done.json", done)

    @staticmethod
    def _validate(request: Path, spec: dict[str, Any]) -> list[str]:
        if spec.get("version") != PROTOCOL_VERSION:
            raise ValueError("protocol")
        if spec.get("language") != "en":
            raise ValueError("language")  # English only in this release
        raw = spec.get("windows")
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_WINDOWS:
            raise ValueError("windows")
        names = []
        for window in raw:
            name = window.get("file") if isinstance(window, dict) else None
            if not isinstance(name, str) or not _WAV.match(name) or name in names:
                raise ValueError("window name")
            if not _regular(request / name, MAX_WAV_BYTES):
                raise ValueError("window file")
            names.append(name)
        return names

    def _cancelled(self, request: Path) -> bool:
        # A request the application removed (restart, give-up) is cancelled too.
        return (
            self.stopping.is_set()
            or os.path.lexists(request / "cancel")
            or not os.path.isdir(request)
        )

    def _transcribe(self, request: Path, name: str, language: str, number: int) -> dict[str, Any]:
        stem = name[:-4]
        out_prefix = request / stem
        log_path = request / f"{stem}.log"
        started = time.monotonic()
        outcome: dict[str, Any] = {"file": name, "status": "failed"}

        with open(log_path, "wb") as log:
            try:
                proc = subprocess.Popen(
                    whisper_args(self.model_path, request / name, out_prefix, language),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log,
                    cwd=request,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "LANG": "C.UTF-8",
                        "OMP_NUM_THREADS": str(THREADS),
                    },
                    start_new_session=True,
                )
            except OSError as exc:
                outcome["error"] = f"whisper-cli could not start ({exc.strerror})"
                return outcome
            try:
                while proc.poll() is None:
                    if self._cancelled(request):
                        _kill(proc)
                        outcome["status"] = "cancelled"
                        return outcome
                    if time.monotonic() - started > WINDOW_TIMEOUT:
                        _kill(proc)
                        outcome["status"] = "timeout"
                        return outcome
                    time.sleep(POLL_SECONDS)
            finally:
                _kill(proc)
                outcome["seconds"] = round(time.monotonic() - started, 2)
        out = request / f"{stem}.json"
        if proc.returncode != 0:
            outcome["error"] = f"whisper-cli exited with status {proc.returncode}"
            if proc.returncode < 0:
                outcome["error"] += f" (signal {-proc.returncode}; out of memory?)"
            outcome["log"] = _tail(log_path)
            return outcome
        if not _regular(out, MAX_OUTPUT_BYTES):
            outcome["error"] = "whisper-cli produced no usable output"
            return outcome
        outcome["status"] = "ok"
        outcome["output"] = out.name
        return outcome


def _kill(proc: subprocess.Popen) -> None:
    """Stop the inference and everything it started (its own process group)."""
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def _tail(path: Path, limit: int = 600) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return re.sub(r"/[^\s:]+", "<path>", text)  # no paths in what the app shows


def check() -> int:
    """Container health: a fresh heartbeat from a ready worker."""
    try:
        beat = _read_json(SPOOL / "heartbeat.json", 64 * 1024)
    except (OSError, ValueError):
        return 1
    fresh = time.time() - float(beat.get("time") or 0) < 6 * HEARTBEAT_SECONDS
    return 0 if fresh and beat.get("ready") else 1


def main(argv: list[str]) -> int:
    if argv[1:] == ["--check"]:
        return check()
    if argv[1:] == ["--verify-model"]:
        info = model_status()
        print(json.dumps(info))
        return 0 if info["verified"] else 1
    # Inherited by every inference: bounded output files, no core dumps.
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    worker = Worker()

    def stop(_signum: int, _frame: Any) -> None:
        worker.stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    worker.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
