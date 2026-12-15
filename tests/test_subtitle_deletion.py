"""Safe external subtitle deletion: plan, verified backup, no-follow removal, recovery, restore.

Synthetic media only (disposable tmp libraries, fake probes); nothing here touches real media.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from subtitle_web import subtitles as subs
from subtitle_web.engine.coverage import Effective

from .conftest import Api
from .helpers import fake_video, sha256, srt_text, stream, tree_hashes, write_mountinfo
from .language_corpus import EN, PL, PT_BR
from .test_app_workflows import job, scanned
from .test_autosync_api import AUDIO, analyze, clip_video  # noqa: F401
from .test_autosync_api import item_id as sync_item_id
from .test_autosync_api import movie as sync_movie  # noqa: F401

NAME = "Film.pt-BR.srt"
VIDEO = "Film.mkv"


def put(path: Path, texts: list[str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(srt_text(texts), encoding="utf-8")
    return path


@pytest.fixture
def folder(media: Path) -> Path:
    base = media / "movies" / "Film (2020)"
    fake_video(base / VIDEO)
    put(base / NAME, PL)
    return base


def listed(api: Api) -> dict:
    items = api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    (found,) = [i for i in items if i["display_name"].startswith("Film")]
    return api.get(f"/api/library/items/{found['id']}").json()


def start(api: Api) -> dict:
    scanned(api)
    return listed(api)


def plan_delete(api: Api, detail: dict, name: str = NAME) -> Any:
    return api.post("/api/plans/delete-subtitle", json={"item_id": detail["id"], "filename": name})


def good_plan(api: Api, detail: dict, name: str = NAME) -> dict:
    response = plan_delete(api, detail, name)
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["executable"], plan
    return plan


def run(api: Api, plan: dict) -> dict:
    confirmed = api.confirm(plan)
    assert confirmed.status_code == 201, confirmed.text
    api.run_jobs()
    return job(api, confirmed.json()["job"]["id"])


def history(api: Api, detail: dict) -> dict:
    return api.get(f"/api/library/items/{detail['id']}/subtitle-history").json()


def externals(detail: dict) -> list[str]:
    return sorted(s["filename"] for s in detail["external"])


def verify_all(api: Api, detail: dict) -> None:
    body = {
        "library": "movies",
        "item_ids": [detail["id"]],
        "item_keys": {str(detail["id"]): detail["item_key"]},
    }
    plan = api.post("/api/plans/language-verification", json=body).json()
    assert api.confirm(plan).status_code == 201
    api.run_jobs()


def interrupted_job(api: Api, plan: dict) -> dict:
    """Confirm the plan and claim it as if a worker had started (nothing executed yet)."""
    created = api.confirm(plan).json()["job"]
    claimed = api.services.store.claim_next()
    assert claimed["id"] == created["id"]
    return claimed


def start_op(api: Api, claimed: dict, status: str) -> int:
    params = claimed["params"]["job"]
    op_id = api.services.ops.start(
        kind="subtitle_delete",
        library_key=params["library"],
        item_key=params["item_key"],
        subtitle_rel=params["subtitle_rel"],
        filename=Path(params["subtitle_rel"]).name,
        expected_sha256=params["expected_sha256"],
        job_id=claimed["id"],
    )
    if status != "pending":
        api.services.ops.update(op_id, status=status)
    return op_id


def make_backup(api: Api, claimed: dict, op_id: int, data: bytes) -> dict:
    params = claimed["params"]["job"]
    backup = api.services.backups.create(
        data,
        library_key=params["library"],
        item_key=params["item_key"],
        subtitle_rel=params["subtitle_rel"],
        reason=subs.DELETE_REASON,
        operation_id=op_id,
    )
    api.services.ops.update(op_id, backup_id=backup["backup_id"])
    return backup


def resume(api: Api, job_id: int) -> dict:
    api.services.store.recover_after_restart()
    assert api.services.store.get(job_id)["status"] == "interrupted"
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    return job(api, job_id)


def backups_on_disk(api: Api) -> list[Path]:
    directory = api.services.config.backups_dir
    return sorted(directory.iterdir()) if directory.exists() else []


def stored_backup(api: Api, backup: dict) -> Path:
    return api.services.config.backups_dir / f"{backup['backup_id']}.srt"


def restore_body(detail: dict, backup: dict) -> dict:
    return {"item_id": detail["id"], "filename": NAME, "backup_id": backup["backup_id"]}


# ------------------------------------------------------------------ plan


def test_plan_is_read_only_and_complete(media: Path, api: Api, folder: Path) -> None:
    detail = start(api)
    before = tree_hashes(media)
    plan = good_plan(api, detail)
    assert plan["kind"] == "subtitle_delete" and plan["blockers"] == []
    assert plan["subtitle"]["filename"] == NAME and plan["item"]["label"]
    assert plan["subtitle"]["sha256"] == sha256(folder / NAME)
    assert plan["subtitle"]["size"] == (folder / NAME).stat().st_size
    assert set(plan["identity"]) == {"device", "inode", "size", "mtime_ns"}
    assert plan["subtitle"]["verification"] is None  # never checked: no invented evidence
    assert plan["coverage"]["before"]["status"] == Effective.PT_BR
    assert "source_path" not in plan["entries"][0]  # no server paths in the API
    assert backups_on_disk(api) == [] and history(api, detail)["operations"] == []
    assert tree_hashes(media) == before


@pytest.mark.parametrize(
    "name",
    [
        "../../etc/passwd",
        "/etc/passwd",
        "../Other.pt-BR.srt",
        "Other.srt",  # not associated with the item
        "Film.mkv",  # a video
        "Film.ass",  # not an external SRT
        "film.pt-br.srt",  # other case: not the listed file
        "",
    ],
)
def test_plan_rejects_unsafe_or_unassociated_names(
    media: Path, api: Api, folder: Path, name: str
) -> None:
    detail = start(api)
    (folder.parent / "Other.srt").write_text(srt_text(EN), encoding="utf-8")
    (folder / "Film.ass").write_text("[Script Info]\n", encoding="utf-8")
    response = plan_delete(api, detail, name)
    assert response.status_code in (400, 422), response.text
    assert (folder / NAME).exists() and (folder.parent / "Other.srt").exists()


def test_plan_rejects_missing_symlink_and_unknown_item(media: Path, api: Api, folder: Path) -> None:
    detail = start(api)
    unknown = api.post("/api/plans/delete-subtitle", json={"item_id": 99999, "filename": NAME})
    assert unknown.status_code == 400
    (folder / NAME).unlink()
    assert plan_delete(api, detail).status_code == 400  # missing
    outside = media.parent / "outside.srt"
    outside.write_text(srt_text(EN), encoding="utf-8")
    (folder / NAME).symlink_to(outside)
    assert plan_delete(api, detail).status_code == 400  # symlink
    assert outside.read_text(encoding="utf-8") == srt_text(EN)


def test_plan_blocked_by_nas_and_by_active_operations(
    media: Path, api: Api, folder: Path, config: Any
) -> None:
    detail = start(api)
    write_mountinfo(config.mountinfo_path, media, source="//other.nas/share")
    refused = plan_delete(api, detail)
    assert refused.status_code == 400 and "unavailable" in refused.json()["detail"]
    write_mountinfo(config.mountinfo_path, media)

    first = good_plan(api, detail)
    assert api.confirm(first).status_code == 201
    second = plan_delete(api, detail).json()
    assert not second["executable"] and second["blockers"]  # a delete job is already queued
    assert api.confirm(second).status_code >= 400
    timing = api.post(
        "/api/plans/timing", json={"item_id": detail["id"], "filename": NAME, "offset_ms": 500}
    ).json()
    assert not timing.get("executable") or api.confirm(timing).status_code in (409, 422)


# ------------------------------------------------------------------ job


def test_delete_backs_up_removes_and_restores_byte_identically(
    media: Path, api: Api, folder: Path
) -> None:
    original = (folder / NAME).read_bytes()
    video = folder / VIDEO
    video_bytes, video_mtime = video.read_bytes(), video.stat().st_mtime_ns
    keep = put(folder / "Film.en.srt", EN)
    keep_state = (keep.read_bytes(), keep.stat().st_mtime_ns)
    detail = start(api)
    assert externals(detail) == ["Film.en.srt", NAME]

    done = run(api, good_plan(api, detail))
    assert done["status"] == "completed" and done["category"] == "local_write" and not done["paid"]
    assert not (folder / NAME).exists()
    assert video.read_bytes() == video_bytes and video.stat().st_mtime_ns == video_mtime
    assert (keep.read_bytes(), keep.stat().st_mtime_ns) == keep_state  # unaffected subtitle
    assert sorted(p.name for p in folder.iterdir()) == ["Film.en.srt", VIDEO]

    h = history(api, detail)
    (op,) = h["operations"]
    assert op["kind"] == "subtitle_delete" and op["status"] == "completed"
    assert op["filename"] == NAME and op["job_id"] == done["id"] and op["backup_available"]
    (backup,) = h["backups"]
    assert backup["verified"] and backup["sha256"] == sha256(stored_backup(api, backup))
    assert backup["backup_id"] == op["backup_id"] and backup["reason"] == subs.DELETE_REASON
    assert stored_backup(api, backup).read_bytes() == original

    after = listed(api)  # inventory and coverage were refreshed
    assert externals(after) == ["Film.en.srt"] and not after["ptbr_external"]
    assert after["coverage_status"] != Effective.PT_BR

    plan = api.post("/api/plans/restore", json=restore_body(detail, backup)).json()
    assert plan["executable"], plan
    assert run(api, plan)["status"] == "completed"
    assert (folder / NAME).read_bytes() == original  # byte-identical
    assert externals(listed(api)) == ["Film.en.srt", NAME]
    assert video.read_bytes() == video_bytes and video.stat().st_mtime_ns == video_mtime


def test_job_item_is_not_a_download(media: Path, api: Api, folder: Path) -> None:
    detail = start(api)
    done = run(api, good_plan(api, detail))
    assert done["items"][0]["downloadable"] is False
    response = api.get(f"/api/jobs/{done['id']}/items/{done['items'][0]['id']}/download")
    assert response.status_code == 404


def test_backup_verification_failure_leaves_the_original(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = (folder / NAME).read_bytes()
    detail = start(api)
    plan = good_plan(api, detail)
    monkeypatch.setattr(subs, "read_back", lambda name, dir_fd: b"corrupted")
    done = run(api, plan)
    assert done["status"] == "failed" and "not removed" in done["items"][0]["reason"]
    assert (folder / NAME).read_bytes() == original
    assert backups_on_disk(api) == []
    (op,) = history(api, detail)["operations"]
    assert op["status"] == "failed"


def test_backup_write_failure_leaves_the_original(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    original = (folder / NAME).read_bytes()
    detail = start(api)
    plan = good_plan(api, detail)

    def disk_full(*_a: Any, **_k: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(subs, "publish_bytes", disk_full)
    done = run(api, plan)
    assert done["status"] == "failed"
    assert (folder / NAME).read_bytes() == original and backups_on_disk(api) == []
    monkeypatch.undo()  # nothing keeps blocking once the disk has space
    assert run(api, good_plan(api, detail))["status"] == "completed"
    assert not (folder / NAME).exists()


def test_unlink_refused_keeps_file_and_backup(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = (folder / NAME).read_bytes()
    detail = start(api)
    plan = good_plan(api, detail)
    real = os.unlink

    def refuse(path: Any, *a: Any, **kw: Any) -> None:
        if kw.get("dir_fd") is not None and str(path) == NAME:
            raise PermissionError(13, "Permission denied")
        real(path, *a, **kw)

    monkeypatch.setattr(os, "unlink", refuse)
    done = run(api, plan)
    assert done["status"] == "failed" and "refused" in done["items"][0]["reason"]
    assert (folder / NAME).read_bytes() == original
    assert len(backups_on_disk(api)) == 1  # the backup is kept, never pruned


def test_expired_plan_cannot_start(media: Path, api: Api, folder: Path) -> None:
    detail = start(api)
    plan = good_plan(api, detail)
    with api.services.db.transaction() as conn:
        conn.execute("UPDATE plans SET expires_at = 0 WHERE id = ?", (plan["id"],))
    refused = api.confirm(plan)
    assert refused.status_code >= 400 and "expired" in refused.json()["detail"]
    assert (folder / NAME).exists() and backups_on_disk(api) == []


def test_changed_content_is_never_deleted(media: Path, api: Api, folder: Path) -> None:
    detail = start(api)
    created = api.confirm(good_plan(api, detail)).json()["job"]
    edited = srt_text(EN).encode()
    (folder / NAME).write_bytes(edited)
    api.run_jobs()
    done = job(api, created["id"])
    assert done["status"] == "failed" and "approved" in done["items"][0]["reason"]
    assert (folder / NAME).read_bytes() == edited and backups_on_disk(api) == []


def test_same_name_recreated_externally_is_not_deleted(media: Path, api: Api, folder: Path) -> None:
    """Identical bytes but a new file (new mtime/inode): the approved identity no longer matches."""
    detail = start(api)
    created = api.confirm(good_plan(api, detail)).json()["job"]
    path = folder / NAME
    data = path.read_bytes()
    path.unlink()
    path.write_bytes(data)
    os.utime(path, ns=(1, 1))
    api.run_jobs()
    done = job(api, created["id"])
    assert done["status"] == "failed", done
    assert path.read_bytes() == data and backups_on_disk(api) == []


def test_missing_file_fails_cleanly(media: Path, api: Api, folder: Path) -> None:
    detail = start(api)
    created = api.confirm(good_plan(api, detail)).json()["job"]
    (folder / NAME).unlink()
    api.run_jobs()
    done = job(api, created["id"])
    assert done["status"] == "failed" and "no longer exists" in done["items"][0]["reason"]
    assert backups_on_disk(api) == []


def test_symlink_substituted_after_approval_is_not_followed(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    created = api.confirm(good_plan(api, detail)).json()["job"]
    victim = media.parent / "victim.srt"
    victim.write_text(srt_text(EN), encoding="utf-8")
    (folder / NAME).unlink()
    (folder / NAME).symlink_to(victim)
    api.run_jobs()
    assert job(api, created["id"])["status"] == "failed"
    assert (folder / NAME).is_symlink() and victim.read_text(encoding="utf-8") == srt_text(EN)
    assert backups_on_disk(api) == []


def test_directory_substituted_after_approval_is_not_followed(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    created = api.confirm(good_plan(api, detail)).json()["job"]
    elsewhere = media.parent / "elsewhere"
    fake_video(elsewhere / VIDEO)
    put(elsewhere / NAME, PL)
    moved = folder.with_name("Film moved")
    folder.rename(moved)
    folder.symlink_to(elsewhere, target_is_directory=True)
    api.run_jobs()
    assert job(api, created["id"])["status"] == "failed"
    assert (elsewhere / NAME).read_bytes() == srt_text(PL).encode()
    assert (moved / NAME).exists() and backups_on_disk(api) == []


def test_nas_identity_change_blocks_the_job_then_resumes(
    media: Path, api: Api, folder: Path, config: Any
) -> None:
    detail = start(api)
    created = api.confirm(good_plan(api, detail)).json()["job"]
    write_mountinfo(config.mountinfo_path, media, source="//other.nas/share")
    api.run_jobs()
    stopped = job(api, created["id"])
    assert stopped["status"] != "completed"
    assert (folder / NAME).exists() and backups_on_disk(api) == []
    write_mountinfo(config.mountinfo_path, media)
    action = "resume" if "resume" in stopped["actions"] else "retry"
    assert api.post(f"/api/jobs/{created['id']}/{action}", json={}).status_code == 200
    api.run_jobs()
    assert job(api, created["id"])["status"] == "completed"
    assert not (folder / NAME).exists()


def test_only_the_approved_file_is_removed(media: Path, api: Api, folder: Path) -> None:
    put(folder / "Film.pt-BR.forced.srt", PL)
    put(folder / "Film.PT-BR.srt.bak", PL)
    detail = start(api)
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    assert run(api, good_plan(api, detail))["status"] == "completed"
    after = {p.name: p.read_bytes() for p in folder.iterdir()}
    assert after == {k: v for k, v in before.items() if k != NAME}


# ------------------------------------------------------------------ concurrency


def test_second_operation_on_the_same_subtitle_is_refused(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    start_op(api, claimed, "publishing")
    blocked = plan_delete(api, detail).json()
    assert not blocked["executable"] and blocked["blockers"]
    timing = api.post(
        "/api/plans/timing", json={"item_id": detail["id"], "filename": NAME, "offset_ms": 500}
    ).json()
    assert not timing["executable"]
    params = claimed["params"]["job"]
    with pytest.raises(subs.ConflictingOperation):
        api.services.ops.start(
            kind="timing_adjust",
            library_key=params["library"],
            item_key=params["item_key"],
            subtitle_rel=params["subtitle_rel"],
            filename=NAME,
            offset_ms=1,
            expected_sha256="0" * 64,
            job_id=None,
        )


def test_delete_forgets_verification_and_a_later_verification_leaves_no_record(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    verify_all(api, detail)
    with api.services.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM subtitle_verifications").fetchone()[0] == 1
    queued = api.confirm(good_plan(api, listed(api))).json()["job"]
    again = api.post(
        "/api/plans/language-verification",
        json={
            "library": "movies",
            "item_ids": [detail["id"]],
            "item_keys": {str(detail["id"]): detail["item_key"]},
            "filename": NAME,
        },
    )
    # Ordered, not blocked: jobs run one at a time, so the verification runs after the
    # deletion, finds no file and leaves no record behind.
    verifying = api.confirm(again.json()).json()["job"] if again.status_code == 201 else None
    api.run_jobs()
    assert job(api, queued["id"])["status"] == "completed"
    if verifying:
        assert job(api, verifying["id"])["items"][0]["status"] == "failed"
    with api.services.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM subtitle_verifications").fetchone()[0] == 0


@pytest.mark.ffmpeg
def test_stale_auto_sync_analysis_is_rejected_after_deletion(
    api: Any,
    sync_movie: Path,  # noqa: F811
) -> None:
    from .test_autosync_api import TARGET

    iid = sync_item_id(api)
    analysis = analyze(api, iid, AUDIO)
    assert analysis["applicable"]
    detail = api.get(f"/api/library/items/{iid}").json()
    assert run(api, good_plan(api, detail, TARGET))["status"] == "completed"
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert not view["applicable"]
    refused = api.post("/api/plans/sync-apply", json={"analysis_ids": [analysis["analysis_id"]]})
    assert refused.status_code == 201 and not refused.json()["executable"]
    assert not (sync_movie / TARGET).exists()


# ------------------------------------------------------------------ external writers during removal


def external_change(folder: Path, how: str) -> None:
    path = folder / NAME
    if how == "replaced":
        put(folder / "new.srt", EN).replace(path)
    elif how == "edited":
        path.write_bytes(srt_text(EN).encode())
    else:
        folder.rename(folder.with_name("Renamed"))


@pytest.mark.parametrize("how", ["replaced", "edited", "folder_renamed"])
def test_external_change_before_the_final_check_is_never_removed(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The writer acts after the verified backup, right before the final check."""
    plan = good_plan(api, start(api))
    real = api.services.storage.verify_destination_dir
    monkeypatch.setattr(
        api.services.storage,
        "verify_destination_dir",
        lambda *a: (external_change(folder, how), real(*a)),
    )
    assert run(api, plan)["status"] != "completed"
    where = folder.with_name("Renamed") if how == "folder_renamed" else folder
    left = PL if how == "folder_renamed" else EN
    assert (where / NAME).read_bytes() == srt_text(left).encode()
    assert len(backups_on_disk(api)) == 1


@pytest.mark.parametrize("how", ["replaced", "edited", "folder_renamed", "recreated_after"])
def test_boundary_of_the_check_then_unlink_window(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Known limit: POSIX and CIFS have no compare-and-unlink.

    A writer acting between the last check and ``unlink`` (injected here) loses the
    version it just wrote: the name is removed and only the approved version is in the
    backup. A renamed folder is safe (the directory handle follows it, so the approved
    file is the one removed) and a file recreated after the removal is never touched.
    """
    original = (folder / NAME).read_bytes()
    plan = good_plan(api, start(api))
    real = os.unlink

    def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        if path != NAME or not kwargs.get("dir_fd"):
            return real(path, *args, **kwargs)
        if how != "recreated_after":
            external_change(folder, how)
        real(path, *args, **kwargs)
        if how == "recreated_after":
            put(folder / NAME, EN)
        return None

    monkeypatch.setattr(os, "unlink", unlink)
    done = run(api, plan)
    (stored,) = backups_on_disk(api)
    assert stored.read_bytes() == original  # the approved version is always recoverable
    if how == "recreated_after":
        assert done["status"] == "failed" and "present after removal" in done["items"][0]["reason"]
        assert (folder / NAME).read_bytes() == srt_text(EN).encode()
        monkeypatch.undo()
        assert api.post(f"/api/jobs/{done['id']}/retry", json={}).status_code == 200
        api.run_jobs()
        assert (folder / NAME).read_bytes() == srt_text(EN).encode()  # nor by a retry
    else:
        assert done["status"] == "completed"
        assert not list(media.rglob(NAME))


# ------------------------------------------------------------------ recovery


def test_interrupted_before_backup_resumes_and_completes(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    start_op(api, claimed, "pending")  # died right after recording the intent
    done = resume(api, claimed["id"])
    assert done["status"] == "completed" and not (folder / NAME).exists()
    assert len(backups_on_disk(api)) == 1


def test_interrupted_during_backup_makes_one_verified_backup(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    start_op(api, claimed, "backing_up")  # no backup recorded yet
    done = resume(api, claimed["id"])
    assert done["status"] == "completed" and not (folder / NAME).exists()
    (backup,) = history(api, detail)["backups"]
    assert backup["verified"]


def test_interrupted_after_backup_before_delete_reuses_the_backup(
    media: Path, api: Api, folder: Path
) -> None:
    data = (folder / NAME).read_bytes()
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    op_id = start_op(api, claimed, "backing_up")
    backup = make_backup(api, claimed, op_id, data)
    done = resume(api, claimed["id"])
    assert done["status"] == "completed" and not (folder / NAME).exists()
    assert [b["backup_id"] for b in history(api, detail)["backups"]] == [backup["backup_id"]]


def test_interrupted_during_removal_file_present_is_rechecked_and_removed(
    media: Path, api: Api, folder: Path
) -> None:
    data = (folder / NAME).read_bytes()
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    op_id = start_op(api, claimed, "backing_up")
    make_backup(api, claimed, op_id, data)
    api.services.ops.update(op_id, status="publishing")
    done = resume(api, claimed["id"])
    assert done["status"] == "completed" and not (folder / NAME).exists()
    assert len(backups_on_disk(api)) == 1


def test_interrupted_during_removal_replacement_is_protected(
    media: Path, api: Api, folder: Path
) -> None:
    data = (folder / NAME).read_bytes()
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    op_id = start_op(api, claimed, "backing_up")
    make_backup(api, claimed, op_id, data)
    api.services.ops.update(op_id, status="publishing")
    replacement = srt_text(EN).encode()
    (folder / NAME).write_bytes(replacement)  # someone recreated the name meanwhile
    done = resume(api, claimed["id"])
    assert done["status"] == "failed"
    assert (folder / NAME).read_bytes() == replacement


def test_removed_but_not_recorded_is_reconciled_at_startup(
    media: Path, api: Api, folder: Path
) -> None:
    from subtitle_web.jobs.subtitle_jobs import reconcile_deletions

    data = (folder / NAME).read_bytes()
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    op_id = start_op(api, claimed, "backing_up")
    make_backup(api, claimed, op_id, data)
    api.services.ops.update(op_id, status="publishing")
    (folder / NAME).unlink()  # the unlink happened, then the process died
    assert reconcile_deletions(api.services) == 1
    assert api.services.ops.get(op_id)["status"] == "completed"
    assert externals(listed(api)) == []
    assert reconcile_deletions(api.services) == 0  # idempotent


def test_removed_but_not_recorded_is_reconciled_on_resume(
    media: Path, api: Api, folder: Path
) -> None:
    data = (folder / NAME).read_bytes()
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    op_id = start_op(api, claimed, "backing_up")
    make_backup(api, claimed, op_id, data)
    api.services.ops.update(op_id, status="publishing")
    (folder / NAME).unlink()
    done = resume(api, claimed["id"])
    assert done["status"] == "completed" and "Recovered" in done["items"][0]["reason"]
    assert api.services.ops.get(op_id)["status"] == "completed"
    assert len(backups_on_disk(api)) == 1


def test_removed_without_a_verified_backup_is_never_reconciled(
    media: Path, api: Api, folder: Path
) -> None:
    from subtitle_web.jobs.subtitle_jobs import reconcile_deletions

    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    op_id = start_op(api, claimed, "publishing")  # no backup was ever recorded
    (folder / NAME).unlink()
    assert reconcile_deletions(api.services) == 0
    assert api.services.ops.get(op_id)["status"] == "publishing"
    assert resume(api, claimed["id"])["status"] == "failed"


def test_inventory_refresh_failure_never_replays_the_deletion(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    detail = start(api)
    created = api.confirm(good_plan(api, detail)).json()["job"]

    def broken(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("inventory exploded")

    monkeypatch.setattr(api.services.inventory, "refresh_item", broken)
    api.run_jobs()
    done = job(api, created["id"])
    assert done["status"] == "completed" and "rescan" in done["items"][0]["reason"]
    assert not (folder / NAME).exists()
    monkeypatch.undo()
    recreated = put(folder / NAME, EN).read_bytes()  # recreated externally afterwards
    api.services.store.recover_after_restart()
    api.run_jobs()
    assert (folder / NAME).read_bytes() == recreated
    assert len(backups_on_disk(api)) == 1


def test_completed_operation_is_never_re_executed(media: Path, api: Api, folder: Path) -> None:
    data = (folder / NAME).read_bytes()
    detail = start(api)
    claimed = interrupted_job(api, good_plan(api, detail))
    op_id = start_op(api, claimed, "backing_up")
    make_backup(api, claimed, op_id, data)
    api.services.ops.update(op_id, status="completed")
    (folder / NAME).unlink()
    recreated = put(folder / NAME, EN).read_bytes()
    done = resume(api, claimed["id"])
    assert done["status"] == "completed" and "Already deleted" in done["items"][0]["reason"]
    assert (folder / NAME).read_bytes() == recreated


# ------------------------------------------------------------------ startup reconciliation


def removed_but_not_recorded(api: Api, folder: Path, *, unlink: bool = True) -> tuple[dict, int]:
    """A crash between ``unlink`` and its bookkeeping (verified backup already recorded)."""
    data = (folder / NAME).read_bytes()
    claimed = interrupted_job(api, good_plan(api, start(api)))
    op_id = start_op(api, claimed, "backing_up")
    make_backup(api, claimed, op_id, data)
    api.services.ops.update(op_id, status="publishing")
    if unlink:
        (folder / NAME).unlink()
    return claimed, op_id


def break_storage(api: Api, media: Path, how: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the expected NAS unavailable while the same folders stay visible at the path."""
    from subtitle_web import storage as storage_module

    mountinfo = api.services.config.mountinfo_path
    if how == "ordinary_directory":
        mountinfo.write_text("21 1 8:1 / / rw,relatime shared:1 - btrfs /dev/root rw\n")
    elif how == "other_share":
        write_mountinfo(mountinfo, media, source="//other.test/data")
    elif how == "other_filesystem":
        write_mountinfo(mountinfo, media, fstype="ext4")
    elif how == "stale_bind":
        write_mountinfo(mountinfo, media, device="0:9999")
    else:
        real = storage_module.run_bounded

        def hung(key: str, fn: Any, timeout: float) -> Any:
            if key == "mount-stat":
                raise storage_module.StorageTimeout("Storage did not respond within 3s")
            return real(key, fn, timeout)

        monkeypatch.setattr(storage_module, "run_bounded", hung)


@pytest.mark.parametrize(
    "how",
    ["ordinary_directory", "other_share", "other_filesystem", "stale_bind", "unresponsive"],
)
def test_absence_without_the_expected_nas_is_not_evidence_of_deletion(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    from subtitle_web.jobs.subtitle_jobs import reconcile_deletions

    claimed, op_id = removed_but_not_recorded(api, folder)
    before = (api.services.ops.get(op_id), tree_hashes(media), backups_on_disk(api))
    with monkeypatch.context() as broken:
        break_storage(api, media, how, broken)
        assert reconcile_deletions(api.services) == 0
        assert (api.services.ops.get(op_id), tree_hashes(media), backups_on_disk(api)) == before
        api.services.store.recover_after_restart()
        refused = api.post(f"/api/jobs/{claimed['id']}/resume", json={})
        assert refused.status_code == 409 and "storage" in refused.text
    write_mountinfo(api.services.config.mountinfo_path, media)  # the NAS is back
    assert reconcile_deletions(api.services) == 1
    assert api.services.ops.get(op_id)["status"] == "completed"
    assert reconcile_deletions(api.services) == 0
    assert resume_interrupted(api, claimed["id"])["status"] == "completed"
    assert len(backups_on_disk(api)) == 1


def resume_interrupted(api: Api, job_id: int) -> dict:
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    return job(api, job_id)


def test_resume_recovers_after_the_storage_returns(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claimed, op_id = removed_but_not_recorded(api, folder)
    api.services.store.recover_after_restart()
    assert api.post(f"/api/jobs/{claimed['id']}/resume", json={}).status_code == 200
    break_storage(api, media, "ordinary_directory", monkeypatch)  # lost before the job runs
    api.run_jobs()
    assert job(api, claimed["id"])["status"] == "interrupted"
    assert api.services.ops.get(op_id)["status"] == "publishing"
    write_mountinfo(api.services.config.mountinfo_path, media)
    done = resume_interrupted(api, claimed["id"])
    assert done["status"] == "completed" and "Recovered" in done["items"][0]["reason"]
    assert api.services.ops.get(op_id)["status"] == "completed"
    assert len(backups_on_disk(api)) == 1


@pytest.mark.parametrize("state", ["present", "folder_missing", "folder_is_symlink"])
def test_reconcile_needs_the_file_gone_from_its_verified_folder(
    media: Path, api: Api, folder: Path, state: str
) -> None:
    from subtitle_web.jobs.subtitle_jobs import reconcile_deletions

    _claimed, op_id = removed_but_not_recorded(api, folder, unlink=state != "present")
    if state != "present":
        moved = folder.rename(folder.with_name("Renamed"))
        if state == "folder_is_symlink":
            folder.symlink_to(moved, target_is_directory=True)
    before = tree_hashes(media)
    assert reconcile_deletions(api.services) == 0
    assert api.services.ops.get(op_id)["status"] == "publishing"
    assert tree_hashes(media) == before


def test_reconcile_notices_a_folder_replaced_while_looking(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from subtitle_web.jobs import subtitle_jobs

    _claimed, op_id = removed_but_not_recorded(api, folder)
    real = subtitle_jobs._exists_at

    def swap(name: str, dir_fd: int) -> bool:
        found = real(name, dir_fd)
        folder.rename(folder.with_name("Renamed"))
        folder.mkdir()
        return found

    monkeypatch.setattr(subtitle_jobs, "_exists_at", swap)
    assert subtitle_jobs.reconcile_deletions(api.services) == 0
    assert api.services.ops.get(op_id)["status"] == "publishing"


@pytest.mark.parametrize("hang", ["exists", "reopened"])
def test_reconcile_is_bounded_and_ignores_a_late_answer(
    media: Path, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch, hang: str
) -> None:
    """The NAS hangs after its identity was verified, and answers after the time limit."""
    from subtitle_web.jobs import subtitle_jobs

    _claimed, op_id = removed_but_not_recorded(api, folder)
    release, finished = threading.Event(), threading.Event()
    used: list[int] = []
    real_exists, real_close = subtitle_jobs._exists_at, os.close
    real_verify = api.services.storage.verify_destination_dir

    def exists(name: str, dir_fd: int) -> bool:
        used.append(dir_fd)
        if hang == "exists":
            release.wait(20)
        return real_exists(name, dir_fd)  # the handle is still the open folder

    def verify(path: Path, dir_fd: int) -> None:
        if hang == "reopened":
            release.wait(20)
        real_verify(path, dir_fd)

    def close(fd: int) -> None:
        real_close(fd)
        if release.is_set() and fd in used:
            finished.set()

    monkeypatch.setattr(subtitle_jobs, "_exists_at", exists)
    monkeypatch.setattr(api.services.storage, "verify_destination_dir", verify)
    monkeypatch.setattr(os, "close", close)
    started = time.monotonic()
    assert subtitle_jobs.reconcile_deletions(api.services) == 0
    assert time.monotonic() - started < api.services.config.storage_probe_timeout + 1
    os.fstat(used[0])  # not closed under the blocked probe
    release.set()
    assert finished.wait(5)
    assert api.services.ops.get(op_id)["status"] == "publishing"


@pytest.mark.parametrize("damage", ["missing", "corrupted"])
def test_reconcile_needs_an_intact_backup(media: Path, api: Api, folder: Path, damage: str) -> None:
    from subtitle_web.jobs.subtitle_jobs import reconcile_deletions

    _claimed, op_id = removed_but_not_recorded(api, folder)
    (stored,) = backups_on_disk(api)
    if damage == "missing":
        stored.unlink()
    else:
        stored.write_bytes(stored.read_bytes() + b"x")
    assert reconcile_deletions(api.services) == 0
    assert api.services.ops.get(op_id)["status"] == "publishing"


def test_startup_does_not_wait_for_an_unresponsive_nas(
    media: Path, config: Any, api: Api, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real startup with a hung NAS: serves at once, leaves the operation, recovers later."""
    from fastapi.testclient import TestClient

    from subtitle_web.web.app import create_app

    _claimed, op_id = removed_but_not_recorded(api, folder)
    api.services.lock.release()  # the first process died
    release, asked = threading.Event(), threading.Event()
    real_stat, real_lstat = os.stat, os.lstat

    def slow(real: Any) -> Any:
        def call(path: Any, *args: Any, **kwargs: Any) -> Any:
            if not isinstance(path, int) and str(path).startswith(str(media)):
                asked.set()
                release.wait(20)
            return real(path, *args, **kwargs)

        return call

    with monkeypatch.context() as hung:
        hung.setattr(os, "stat", slow(real_stat))
        hung.setattr(os, "lstat", slow(real_lstat))
        app = create_app(config, openai_factory=lambda _k, _t: None)
        started = time.monotonic()
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
            assert client.get("/healthz").status_code == 200
            assert time.monotonic() - started < config.storage_probe_timeout
            assert asked.wait(5)
            assert app.state.services.ops.get(op_id)["status"] == "publishing"
            release.set()
    # Next start, NAS healthy: the worker reconciles before it takes any job.
    app = create_app(config, openai_factory=lambda _k, _t: None)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)):
        ops = app.state.services.ops
        deadline = time.monotonic() + 15
        while ops.get(op_id)["status"] == "publishing" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ops.get(op_id)["status"] == "completed"


def test_prepare_rollback_refuses_an_unfinished_deletion(
    media: Path, api: Api, folder: Path
) -> None:
    from subtitle_web.rollback import RollbackRefused, prepare_rollback

    services = api.services
    claimed, _op_id = removed_but_not_recorded(api, folder)
    services.store.recover_after_restart()
    with pytest.raises(RollbackRefused, match=f"#{claimed['id']} interrupted"):
        prepare_rollback(services.db, services.config.sync_dir)
    assert resume_interrupted(api, claimed["id"])["status"] == "completed"
    prepare_rollback(services.db, services.config.sync_dir)


# ------------------------------------------------------------------ restore


def test_restore_never_overwrites_a_new_subtitle_at_the_path(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    assert run(api, good_plan(api, detail))["status"] == "completed"
    (backup,) = history(api, detail)["backups"]
    newer = put(folder / NAME, EN)
    plan = api.post("/api/plans/restore", json=restore_body(detail, backup)).json()
    assert not plan["executable"] and "never overwrites" in " ".join(plan["blockers"])
    assert api.confirm(plan).status_code >= 400
    assert newer.read_text(encoding="utf-8") == srt_text(EN)
    newer.write_bytes(stored_backup(api, backup).read_bytes())  # identical: nothing to restore
    assert not api.post("/api/plans/restore", json=restore_body(detail, backup)).json()[
        "executable"
    ]


def test_restore_destination_created_after_confirmation_is_not_clobbered(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    assert run(api, good_plan(api, detail))["status"] == "completed"
    (backup,) = history(api, detail)["backups"]
    plan = api.post("/api/plans/restore", json=restore_body(detail, backup)).json()
    assert plan["executable"], plan
    created = api.confirm(plan).json()["job"]
    newer = put(folder / NAME, EN).read_bytes()  # appears between confirmation and execution
    api.run_jobs()
    assert job(api, created["id"])["status"] == "failed"
    assert (folder / NAME).read_bytes() == newer


def test_verification_is_not_reused_after_delete_and_restore(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    verify_all(api, detail)
    assert listed(api)["external"][0]["verification"]["status"] == "mismatch"
    assert run(api, good_plan(api, listed(api)))["status"] == "completed"
    (backup,) = history(api, detail)["backups"]
    plan = api.post("/api/plans/restore", json=restore_body(detail, backup)).json()
    assert run(api, plan)["status"] == "completed"
    restored = listed(api)["external"][0]
    assert (restored["verification"] or {"status": "not_checked"})["status"] == "not_checked"


def test_restore_over_an_existing_subtitle_forgets_its_verification(
    media: Path, api: Api, folder: Path
) -> None:
    from subtitle_web.db import Database

    detail = start(api)
    original = (folder / NAME).read_bytes()
    plan = api.post(
        "/api/plans/timing", json={"item_id": detail["id"], "filename": NAME, "offset_ms": 1500}
    ).json()
    assert run(api, plan)["status"] == "completed"
    (backup,) = history(api, detail)["backups"]
    verify_all(api, listed(api))
    assert listed(api)["external"][0]["verification"]["status"] == "mismatch"
    plan = api.post("/api/plans/restore", json=restore_body(detail, backup)).json()
    assert plan["executable"], plan  # overwrites the current (adjusted) file
    assert run(api, plan)["status"] == "completed"
    assert (folder / NAME).read_bytes() == original
    with Database(api.services.config.db_path).connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM subtitle_verifications").fetchone()[0] == 0


# ------------------------------------------------------------------ coverage


def test_only_ptbr_warning_and_coverage_change(media: Path, api: Api, folder: Path) -> None:
    put(folder / NAME, PT_BR)
    detail = start(api)
    plan = good_plan(api, detail)
    assert plan["coverage"]["only_ptbr"] and plan["warnings"] == [subs.ONLY_PTBR_WARNING]
    assert run(api, plan)["status"] == "completed"
    after = listed(api)
    assert after["coverage_status"] != Effective.PT_BR and not after["ptbr_external"]


def test_no_warning_with_a_valid_embedded_alternative(media: Path, api: Api) -> None:
    base = media / "movies" / "Film (2020)"
    fake_video(base / VIDEO, [stream(2, "subrip", "por", "Português (Brasil)")])
    put(base / NAME, PT_BR)
    detail = start(api)
    plan = good_plan(api, detail)
    assert plan["warnings"] == [] and not plan["coverage"]["only_ptbr"]
    assert run(api, plan)["status"] == "completed"
    assert listed(api)["coverage_status"] == Effective.PT_BR  # the embedded track keeps coverage


def test_inconclusive_subtitle_is_deletable(media: Path, api: Api) -> None:
    base = media / "movies" / "Film (2020)"
    fake_video(base / VIDEO)
    put(base / NAME, ["Ok.", "Yes."])
    detail = start(api)
    assert run(api, good_plan(api, detail))["status"] == "completed"
    assert not (base / NAME).exists()


def test_episode_subtitle_deletion(media: Path, api: Api) -> None:
    season = media / "tv" / "Show" / "Season 1"
    for episode in ("S01E01", "S01E02"):
        fake_video(season / f"Show - {episode}.mkv")
        put(season / f"Show - {episode}.pt-BR.srt", PL)
    scanned(api)
    items = api.get("/api/library/items", params={"library": "tv"}).json()["items"]
    first = next(i for i in items if "S01E01" in i["rel_path"])
    detail = api.get(f"/api/library/items/{first['id']}").json()
    name = "Show - S01E01.pt-BR.srt"
    assert run(api, good_plan(api, detail, name))["status"] == "completed"
    assert not (season / name).exists() and (season / "Show - S01E02.pt-BR.srt").exists()


# ------------------------------------------------------------------ integrated workflow


def test_wrong_language_subtitle_workflow(media: Path, api: Api, folder: Path) -> None:
    """Polish file named pt-BR: verify, mismatch, delete with backup, restore, no stale evidence."""
    original = (folder / NAME).read_bytes()
    other = put(folder / "Film.en.srt", EN)
    other_state = (other.read_bytes(), other.stat().st_mtime_ns)
    detail = start(api)
    assert detail["coverage_status"] == Effective.PT_BR  # metadata only: not yet verified
    assert detail["coverage"]["content_unverified"]

    verify_all(api, detail)
    detail = listed(api)
    assert detail["coverage_status"] == Effective.LANGUAGE_MISMATCH
    assert not detail["ptbr_external"]  # no longer counts as PT-BR
    plan = good_plan(api, detail)
    assert plan["subtitle"]["verification"]["status"] == "mismatch"
    assert plan["subtitle"]["verification"]["detected"] == "pl"
    assert plan["warnings"] == []  # it never counted as coverage

    done = run(api, plan)
    assert done["status"] == "completed" and not (folder / NAME).exists()
    (backup,) = history(api, detail)["backups"]
    assert backup["verified"] and stored_backup(api, backup).read_bytes() == original
    after = listed(api)
    assert externals(after) == ["Film.en.srt"]
    assert after["recommendation"]["code"] != "review"  # nothing left to review
    assert (other.read_bytes(), other.stat().st_mtime_ns) == other_state

    restore = api.post("/api/plans/restore", json=restore_body(detail, backup)).json()
    assert run(api, restore)["status"] == "completed"
    assert (folder / NAME).read_bytes() == original
    restored = next(s for s in listed(api)["external"] if s["filename"] == NAME)
    assert (restored["verification"] or {"status": "not_checked"})["status"] == "not_checked"
    kinds = [op["kind"] for op in history(api, detail)["operations"]]
    assert kinds[:2] == ["subtitle_restore", "subtitle_delete"]


def test_replaced_after_plan_is_rejected_with_the_replacement_intact(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    plan = good_plan(api, detail)
    replacement = put(folder / NAME, PT_BR).read_bytes()  # a better subtitle arrives
    done = run(api, plan)
    assert done["status"] == "failed"
    assert (folder / NAME).read_bytes() == replacement and backups_on_disk(api) == []


# ------------------------------------------------------------------ security


def test_delete_plan_route_requires_session_csrf_and_same_origin(
    media: Path, api: Api, folder: Path
) -> None:
    detail = start(api)
    body = {"item_id": detail["id"], "filename": NAME}
    same = {"Origin": "http://localhost"}
    no_csrf = api.client.post("/api/plans/delete-subtitle", json=body, headers=same)
    assert no_csrf.status_code == 403
    evil = api.post(
        "/api/plans/delete-subtitle", json=body, headers={"Origin": "http://evil.example"}
    )
    assert evil.status_code == 403
    site = api.client.post(
        "/api/plans/delete-subtitle",
        json=body,
        headers={"X-CSRF-Token": api.csrf or "", "Sec-Fetch-Site": "cross-site"},
    )
    assert site.status_code == 403
    assert (folder / NAME).exists() and backups_on_disk(api) == []
    plan = good_plan(api, detail)  # confirming goes through the protected job route
    api.client.cookies.clear()  # no session from here on
    refused = api.client.post("/api/plans/delete-subtitle", json=body, headers=same)
    assert refused.status_code in (401, 403)
    unauthenticated = api.client.post(
        "/api/jobs",
        json={"plan_id": plan["id"], "plan_hash": plan["plan_hash"], "confirm": True},
        headers=same,
    )
    assert unauthenticated.status_code in (401, 403) and (folder / NAME).exists()
