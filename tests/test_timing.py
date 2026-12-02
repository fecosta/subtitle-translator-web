"""Subtitle timing adjustment, verified backups, safe replacement and restoration."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pysubs2
import pytest

from subtitle_web.engine.timing import TimingError, shift_srt

from .helpers import fake_video, sha256

SRT = (
    '1\n00:00:00,300 --> 00:00:01,500\nFirst <font color="red">line</font>\n\n'
    "2\n00:00:02,000 --> 00:00:04,250\n<i>Second</i>\nline two\n\n"
    "3\n00:01:00,000 --> 00:01:02,000\nThird\n"
)


def times(data: bytes) -> list[tuple[int, int]]:
    text = data.decode("utf-8-sig") if data.startswith(b"\xef\xbb\xbf") else data.decode("utf-8")
    return [(e.start, e.end) for e in pysubs2.SSAFile.from_string(text, format_="srt").events]


# ---------------------------------------------------------------------------
# Pure timestamp processing
# ---------------------------------------------------------------------------


def test_positive_offset_with_millisecond_precision() -> None:
    result = shift_srt(SRT.encode(), 1234)
    assert result.ok and result.changes
    assert times(result.data) == [(1534, 2734), (3234, 5484), (61234, 63234)]
    text = result.data.decode()
    # Only timestamps change: text, tags (even ones the parser drops) and numbering stay.
    assert '<font color="red">line</font>' in text
    assert text.splitlines()[0] == "1" and text.splitlines()[1] == "00:00:01,534 --> 00:00:02,734"
    assert result.to_dict()["direction"] == "delay"


def test_negative_offset_and_clamping_at_zero() -> None:
    result = shift_srt(SRT.encode(), -1000)
    assert result.ok
    assert result.clamped == 1
    assert times(result.data)[0] == (0, 500)  # started at 300 ms: clamped, end kept
    assert times(result.data)[1] == (1000, 3250)
    assert result.boundary and result.boundary[0].clamped


def test_entries_entirely_before_zero_block_the_adjustment() -> None:
    result = shift_srt(SRT.encode(), -1500)  # entry 1 would end at 0
    assert not result.ok and result.data is None
    assert result.before_zero == 1
    assert "never deleted" in result.blocked


def test_zero_offset_changes_nothing() -> None:
    result = shift_srt(SRT.encode(), 0)
    assert result.ok and not result.changes
    assert result.data == SRT.encode()


def test_line_endings_bom_and_encoding_preserved() -> None:
    crlf = ("﻿" + SRT.replace("\n", "\r\n")).encode("utf-8")
    result = shift_srt(crlf, 500)
    assert result.data.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in result.data and b"\n" not in result.data.replace(b"\r\n", b"")
    latin = "1\n00:00:01,000 --> 00:00:02,000\nAção\n".encode("cp1252")
    shifted = shift_srt(latin, 100)
    assert shifted.encoding == "cp1252"
    assert shifted.data == "1\n00:00:01,100 --> 00:00:02,100\nAção\n".encode("cp1252")


def test_invalid_inputs_rejected() -> None:
    with pytest.raises(TimingError):
        shift_srt(SRT.encode(), 10 * 60 * 1000 + 1)
    with pytest.raises(TimingError):
        shift_srt(SRT.encode(), 1.5)  # type: ignore[arg-type]
    with pytest.raises(TimingError):
        shift_srt(b"not a subtitle", 100)
    with pytest.raises(TimingError):
        shift_srt(b"1\n00:00:01,000 --> 00:00:02,000\nx\x00\n", 100)
    bad = b"1\n00:00:02,000 --> 00:00:01,000\nbackwards\n"
    result = shift_srt(bad, 100)
    assert not result.ok and result.non_positive == 1
    huge = b"1\n99:59:59,000 --> 99:59:59,900\nend\n"
    assert not shift_srt(huge, 5000).ok


def test_unsupported_timing_layout_is_refused() -> None:
    odd = b"1\n0:00:01.5 --> 0:00:02.5\nx\n"
    with pytest.raises(TimingError):
        shift_srt(odd, 100)


# ---------------------------------------------------------------------------
# Application flow
# ---------------------------------------------------------------------------


@pytest.fixture
def subtitle(media: Path) -> Path:
    folder = media / "movies" / "Clip (2020)"
    fake_video(folder / "Clip.2020.mkv")
    path = folder / "Clip.2020.pt-BR.srt"
    path.write_bytes(SRT.encode())
    return path


def _item_id(api: Any) -> int:
    api.scan("library")
    return api.get("/api/library/items", params={"library": "movies"}).json()["items"][0]["id"]


def _timing_plan(api: Any, item_id: int, offset: int, filename: str = "Clip.2020.pt-BR.srt"):
    response = api.post(
        "/api/plans/timing", json={"item_id": item_id, "filename": filename, "offset_ms": offset}
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_preview_is_read_only(api: Any, subtitle: Path) -> None:
    before = sha256(subtitle)
    item_id = _item_id(api)
    response = api.post(
        "/api/subtitles/timing/preview",
        json={"item_id": item_id, "filename": subtitle.name, "offset_ms": -500},
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["entries"] == 3 and preview["clamped"] == 1
    assert preview["preview"][0]["adjusted_start"] == 0
    assert preview["language"]["label"] == "PT-BR"
    assert sha256(subtitle) == before
    assert list(api.services.config.backups_dir.iterdir()) == []
    # Browser download of the adjusted version does not touch the library file.
    download = api.get(
        "/api/subtitles/timing/download",
        params={"item_id": item_id, "filename": subtitle.name, "offset_ms": 1000},
    )
    assert download.status_code == 200
    assert times(download.content)[0] == (1300, 2500)
    assert sha256(subtitle) == before


def test_rejects_unassociated_or_traversal_names(api: Any, subtitle: Path, media: Path) -> None:
    item_id = _item_id(api)
    for name in ("../../etc/passwd", "Other.srt", "Clip.2020.mkv", "/etc/passwd"):
        response = api.post(
            "/api/subtitles/timing/preview",
            json={"item_id": item_id, "filename": name, "offset_ms": 100},
        )
        assert response.status_code == 400, name


def test_adjust_backup_and_restore(api: Any, subtitle: Path) -> None:
    original = subtitle.read_bytes()
    item_id = _item_id(api)
    plan = _timing_plan(api, item_id, 2000)
    assert plan["executable"] and plan["offset_ms"] == 2000
    assert "source_path" not in plan["entries"][0]
    job = api.confirm(plan).json()["job"]
    assert job["category"] == "local_write" and not job["paid"]
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    assert times(subtitle.read_bytes())[0] == (2300, 3500)

    history = api.get(f"/api/library/items/{item_id}/subtitle-history").json()
    assert [op["status"] for op in history["operations"]] == ["completed"]
    backup = history["backups"][0]
    assert backup["verified"] and backup["sha256"] == sha256_bytes(original)
    stored = api.services.config.backups_dir / f"{backup['backup_id']}.srt"
    assert stored.read_bytes() == original
    assert not str(stored).startswith(str(api.services.config.roots[0].path))
    download = api.get(f"/api/backups/{backup['backup_id']}/download")
    assert download.content == original

    # Restore: the current (adjusted) version is backed up first.
    adjusted = subtitle.read_bytes()
    plan = api.post(
        "/api/plans/restore",
        json={"item_id": item_id, "filename": subtitle.name, "backup_id": backup["backup_id"]},
    ).json()
    assert plan["executable"], plan
    job = api.confirm(plan).json()["job"]
    api.run_jobs()
    assert api.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"
    assert subtitle.read_bytes() == original
    history = api.get(f"/api/library/items/{item_id}/subtitle-history").json()
    assert len(history["backups"]) == 2
    assert history["backups"][0]["sha256"] == sha256_bytes(adjusted)
    # Restoring the same content again is refused (nothing to change).
    plan = api.post(
        "/api/plans/restore",
        json={"item_id": item_id, "filename": subtitle.name, "backup_id": backup["backup_id"]},
    ).json()
    assert not plan["executable"]


def sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def test_zero_offset_and_blocked_offsets_are_not_executable(api: Any, subtitle: Path) -> None:
    item_id = _item_id(api)
    assert not _timing_plan(api, item_id, 0)["executable"]
    blocked = _timing_plan(api, item_id, -1500)
    assert not blocked["executable"] and "never deleted" in blocked["blockers"][0]
    assert list(api.services.config.backups_dir.iterdir()) == []


def test_changed_subtitle_is_never_replaced(api: Any, subtitle: Path) -> None:
    item_id = _item_id(api)
    plan = _timing_plan(api, item_id, 500)
    job = api.confirm(plan).json()["job"]
    subtitle.write_bytes(SRT.replace("Third", "Edited").encode())  # edited after the preview
    edited = subtitle.read_bytes()
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "failed"
    assert "changed" in done["items"][0]["reason"]
    assert subtitle.read_bytes() == edited
    assert list(api.services.config.backups_dir.iterdir()) == []


def test_backup_failure_leaves_original_untouched(
    api: Any, subtitle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from subtitle_web import subtitles as subs

    item_id = _item_id(api)
    original = subtitle.read_bytes()
    plan = _timing_plan(api, item_id, 500)
    job = api.confirm(plan).json()["job"]

    def broken_read_back(name: str, dir_fd: int) -> bytes:
        return b"corrupted"

    monkeypatch.setattr(subs, "read_back", broken_read_back)
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "failed"
    assert "Backup verification failed" in done["items"][0]["reason"]
    assert subtitle.read_bytes() == original
    assert list(api.services.config.backups_dir.iterdir()) == []


def test_replace_failure_keeps_original_and_backup(
    api: Any, subtitle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item_id = _item_id(api)
    original = subtitle.read_bytes()
    plan = _timing_plan(api, item_id, 500)
    job = api.confirm(plan).json()["job"]
    real_replace = os.replace

    def refuse(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if str(dst).endswith(".srt") and kwargs.get("dst_dir_fd") is not None:
            raise PermissionError(13, "Permission denied")
        real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", refuse)
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "failed"
    assert "original is unchanged" in done["items"][0]["reason"]
    assert subtitle.read_bytes() == original
    # No temporary files are left next to the subtitle.
    assert sorted(p.name for p in subtitle.parent.iterdir()) == ["Clip.2020.mkv", subtitle.name]
    history = api.get(f"/api/library/items/{item_id}/subtitle-history").json()
    assert history["operations"][0]["status"] == "failed"


def test_write_failure_before_the_rename_is_a_plain_failure(
    api: Any, subtitle: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disk full while writing the new version: failed (unchanged), not recovery_needed."""
    import errno

    from subtitle_web import subtitles as subs

    item_id = _item_id(api)
    original = subtitle.read_bytes()
    plan = _timing_plan(api, item_id, 500)
    job = api.confirm(plan).json()["job"]
    real_write = subs._write_verified

    def disk_full(name: str, dir_fd: int, data: bytes) -> None:
        if name.endswith(".tmp"):
            raise OSError(errno.ENOSPC, "No space left on device")
        real_write(name, dir_fd, data)

    monkeypatch.setattr(subs, "_write_verified", disk_full)
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "failed"
    assert "not changed" in done["items"][0]["reason"]
    assert subtitle.read_bytes() == original
    assert sorted(p.name for p in subtitle.parent.iterdir()) == ["Clip.2020.mkv", subtitle.name]
    history = api.get(f"/api/library/items/{item_id}/subtitle-history").json()
    assert history["operations"][0]["status"] == "failed"
    # Nothing is left blocking: a new adjustment can run once the disk has space.
    monkeypatch.setattr(subs, "_write_verified", real_write)
    again = api.confirm(_timing_plan(api, item_id, 500)).json()["job"]
    api.run_jobs()
    assert api.get(f"/api/jobs/{again['id']}").json()["status"] == "completed"
    assert subtitle.read_bytes() != original


def test_interruption_after_replacement_is_reconciled(api: Any, subtitle: Path) -> None:
    """A crash between the rename and recording success resumes by content hash."""
    item_id = _item_id(api)
    plan = _timing_plan(api, item_id, 750)
    job = api.confirm(plan).json()["job"]
    store = api.services.store
    claimed = store.claim_next()
    assert claimed["id"] == job["id"]
    expected = shift_srt(subtitle.read_bytes(), 750)
    op_id = api.services.ops.start(
        kind="timing_adjust",
        library_key="movies",
        item_key=claimed["params"]["job"]["item_key"],
        subtitle_rel=claimed["params"]["job"]["subtitle_rel"],
        filename=subtitle.name,
        offset_ms=750,
        expected_sha256=expected.original_sha256,
        job_id=job["id"],
    )
    api.services.ops.update(op_id, status="publishing")
    subtitle.write_bytes(expected.data)  # the rename happened, then the process died
    store.recover_after_restart()
    assert store.get(job["id"])["status"] == "interrupted"
    assert api.post(f"/api/jobs/{job['id']}/resume", json={}).status_code == 200
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    assert "Recovered" in done["items"][0]["reason"]
    assert subtitle.read_bytes() == expected.data


def test_concurrent_operations_on_one_subtitle_are_refused(api: Any, subtitle: Path) -> None:
    item_id = _item_id(api)
    first = api.confirm(_timing_plan(api, item_id, 500))
    assert first.status_code == 201
    second = api.confirm(_timing_plan(api, item_id, 900))
    assert second.status_code == 409  # destination reserved by the first job
    assert "reserved" in second.json()["detail"]


def test_data_backup_archive_includes_subtitle_backups(
    api: Any, subtitle: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    from subtitle_web import __main__ as cli
    from subtitle_web import config as config_module

    item_id = _item_id(api)
    api.confirm(_timing_plan(api, item_id, 1000))
    api.run_jobs()
    backup = api.get(f"/api/library/items/{item_id}/subtitle-history").json()["backups"][0]
    monkeypatch.setattr(config_module, "load_config", lambda: api.services.config)
    assert cli.main(["backup", str(tmp_path / "archive")]) == 0
    archive = next((tmp_path / "archive").glob("subtitle-translator-data-*.tar.gz"))
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "app.db" in names
    assert f"subtitle-backups/{backup['backup_id']}.srt" in names


def test_item_id_is_stable_after_the_inventory_refresh(
    api: Any, subtitle: Path, media: Path
) -> None:
    # More items after the adjusted one: a re-inserted row would get a new id.
    for name in ("Later (2021)", "Last (2022)"):
        fake_video(media / "movies" / name / f"{name.split()[0]}.mkv")
    api.scan("library")
    items = api.get("/api/library/items", params={"library": "movies", "sort": "path"}).json()
    item = next(i for i in items["items"] if i["title"].startswith("Clip"))
    assert item["id"] < max(i["id"] for i in items["items"])
    api.confirm(_timing_plan(api, item["id"], 1000))
    api.run_jobs()
    history = api.get(f"/api/library/items/{item['id']}/subtitle-history")
    assert history.status_code == 200 and len(history.json()["backups"]) == 1
    assert api.get(f"/api/library/items/{item['id']}").json()["item_key"] == item["item_key"]


# ---------------------------------------------------------------------------
# Scale (frame-rate) transformation used by Auto Sync
# ---------------------------------------------------------------------------


def test_scale_then_offset_with_half_up_rounding() -> None:
    from subtitle_web.engine.timing import map_time, transform_srt

    assert map_time(10_000, 25 / 23.976, -3200) == 7227
    assert map_time(1, 1.5, 0) == 2  # 1.5 rounds half up
    result = transform_srt(SRT.encode(), 500, 25 / 24)
    assert result.ok and result.scale == pytest.approx(25 / 24)

    def half_up(value: float) -> int:
        import math

        return math.floor(value + 0.5)

    expected = [(s, e) for s, e in times(SRT.encode())]
    assert times(result.data) == [
        (half_up(s * 25 / 24) + 500, half_up(e * 25 / 24) + 500) for s, e in expected
    ]
    assert times(result.data)[0] == (813, 2063)  # 312.5 rounds up, never to even


def test_scale_limits_and_identity() -> None:
    from subtitle_web.engine.timing import transform_srt, validate_scale

    for bad in (0, -1, 1.06, 0.94, float("nan"), float("inf"), "x", None):
        with pytest.raises(TimingError):
            validate_scale(bad)
    same = transform_srt(SRT.encode(), 0, 1.0)
    assert same.data == SRT.encode() and not same.changes


def test_samples_cover_beginning_middle_and_end() -> None:
    from subtitle_web.engine.timing import sample_indices, transform_srt

    assert sample_indices(3) == [0, 1, 2]
    picks = sample_indices(100)
    assert picks[:4] == [0, 1, 2, 3] and picks[-4:] == [96, 97, 98, 99]
    assert any(40 <= i <= 60 for i in picks)
    body = "".join(
        f"{n}\n00:00:{n:02d},000 --> 00:00:{n:02d},500\nLine {n}\n\n" for n in range(1, 41)
    )
    result = transform_srt(body.encode(), 1000, 25 / 23.976, samples=True)
    indexes = [s.index for s in result.samples]
    assert indexes[0] == 1 and indexes[-1] == 40 and len(indexes) == len(set(indexes))
    assert all(
        s.adjusted_start == int(s.original_start * 25 / 23.976 + 0.5) + 1000 for s in result.samples
    )
