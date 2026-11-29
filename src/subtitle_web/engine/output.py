"""Serialize, validate and publish subtitle output without overwriting anything."""

from __future__ import annotations

import contextlib
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from subtranslate.exceptions import SubtitleError
from subtranslate.models import SubtitleEntry
from subtranslate.srt import load_subtitles, save_subtitles

from ..storage import StorageMonitor, TempJournal, publish_bytes, read_back


@dataclass(slots=True)
class ValidationReport:
    passed: bool
    entries: int
    expected_entries: int
    timestamps_preserved: bool
    order_preserved: bool
    empty_entries: int
    message: str

    def to_dict(self) -> dict:
        return asdict(self)


def _validate(
    reloaded: list[SubtitleEntry], expected: list[SubtitleEntry], reference: list[SubtitleEntry]
) -> ValidationReport:
    count_ok = len(reloaded) == len(expected)
    timestamps = count_ok and all(
        (a.start, a.end) == (b.start, b.end) for a, b in zip(reloaded, reference, strict=False)
    )
    order = count_ok and [e.start for e in reloaded] == [e.start for e in reference]
    empty = sum(1 for entry in reloaded if not entry.text.strip())
    passed = count_ok and timestamps and order and empty == 0
    if passed:
        message = f"{len(reloaded)} entries; timestamps and order preserved; no empty entries"
    elif not count_ok:
        message = f"Validation failed: expected {len(expected)} entries, got {len(reloaded)}"
    elif not timestamps or not order:
        message = "Validation failed: timestamps or order differ from the source"
    else:
        message = f"Validation failed: {empty} empty entries"
    return ValidationReport(
        passed=passed,
        entries=len(reloaded),
        expected_entries=len(expected),
        timestamps_preserved=bool(timestamps),
        order_preserved=bool(order),
        empty_entries=empty,
        message=message,
    )


def serialize_and_validate(
    entries: list[SubtitleEntry],
    reference: list[SubtitleEntry],
    tmp_dir: Path,
) -> tuple[bytes, ValidationReport]:
    """Write with the CLI serializer to a private temp file, re-parse, validate."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="out-", suffix=".srt", dir=tmp_dir)
    os.close(fd)
    path = Path(name)
    try:
        save_subtitles(entries, path)
        reloaded = load_subtitles(path)
        report = _validate(reloaded, entries, reference)
        if not report.passed:
            raise SubtitleError(report.message)
        return path.read_bytes(), report
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


def publish_to_library(
    data: bytes,
    destination: Path,
    *,
    storage: StorageMonitor,
    journal: TempJournal,
    job_id: int | None,
) -> str:
    dir_fd = storage.open_destination_dir(destination)
    try:
        method = publish_bytes(
            data,
            destination,
            journal=journal,
            job_id=job_id,
            dir_fd=dir_fd,
            before_publish=lambda dest: storage.verify_destination_dir(dest, dir_fd),
        )
        # Read back what landed on the NAS through the same directory (read-only).
        if read_back(destination.name, dir_fd) != data:
            raise SubtitleError("Published subtitle could not be read back intact")
    finally:
        os.close(dir_fd)
    return method


def publish_to_app_dir(
    data: bytes, destination: Path, *, journal: TempJournal, job_id: int | None
) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)
    return publish_bytes(data, destination, journal=journal, job_id=job_id)
