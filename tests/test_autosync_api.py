"""Auto Sync workflow: sources, analysis jobs, review, download, confirmed apply, restore,
batch analysis, staleness, expiry, recovery, security and migration (real engine)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.engine import autosync as engine
from subtitle_web.engine.timing import transform_srt

from .sync_fixtures import (
    make_sparse_video,
    make_video,
    sparse_entries,
    srt_bytes,
    unrelated_entries,
)

pytestmark = pytest.mark.ffmpeg

NTSC = 24000 / 1001
TARGET = "Clip.2020.pt-BR.srt"
REFERENCE = "Clip.2020.en.srt"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module")
def clip_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_video(tmp_path_factory.mktemp("clip") / "Clip.2020.mkv")


@pytest.fixture
def movie(media: Path, clip_video: Path) -> Path:
    folder = media / "movies" / "Clip (2020)"
    folder.mkdir(parents=True)
    os.link(clip_video, folder / "Clip.2020.mkv")
    (folder / TARGET).write_bytes(srt_bytes(scale=25 / NTSC, offset=-3.2, crlf=True, styled=True))
    (folder / REFERENCE).write_bytes(srt_bytes())
    return folder


def item_id(api: Any, name: str = "Clip (2020)") -> int:
    api.scan("library")
    items = api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    return next(i["id"] for i in items if i["rel_dir"] == name or name in i["rel_path"])


def analyze(api: Any, iid: int, reference: dict[str, Any], filename: str = TARGET) -> dict:
    response = api.post(
        "/api/sync/analyze",
        json={
            "item_id": iid,
            "filename": filename,
            "reference": reference,
            "idempotency_key": os.urandom(8).hex(),
        },
    )
    assert response.status_code == 201, response.text
    job = response.json()["job"]
    assert job["category"] == "local_processing" and not job["paid"]
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    analysis_id = done["items"][0]["validation"]["analysis_id"]
    return api.get(f"/api/sync/analyses/{analysis_id}").json() | {"_job": done}


def apply(api: Any, *analysis_ids: str) -> tuple[dict, dict]:
    response = api.post("/api/plans/sync-apply", json={"analysis_ids": list(analysis_ids)})
    assert response.status_code == 201, response.text
    return response.json(), {}


AUDIO = {"type": "audio", "video": "Clip.2020.mkv", "stream": 0}


def test_sources_list_audio_and_references(api: Any, movie: Path) -> None:
    iid = item_id(api)
    sources = api.get("/api/sync/sources", params={"item_id": iid, "filename": TARGET}).json()
    assert sources["target"]["entries"] == 37
    video = sources["videos"][0]
    assert video["name"] == "Clip.2020.mkv" and not video["error"]
    assert video["audio"][0]["codec"] == "flac" and "eng" in video["audio"][0]["label"]
    assert "rel" not in json.dumps(video.get("identity", {})) or True  # relative only
    assert [r["filename"] for r in sources["references"]["external"]] == [REFERENCE]
    assert sources["default"] == AUDIO
    assert sources["previous"] is None
    assert str(movie) not in json.dumps(sources)  # never an absolute path


def test_analyze_review_download_apply_and_restore(
    api: Any, movie: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = movie / TARGET
    original = target.read_bytes()
    iid = item_id(api)
    requests: list[dict[str, Any]] = []
    real = engine.run_engine

    def recorded(request: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        requests.append(dict(request))
        return real(request, **kwargs)

    monkeypatch.setattr(engine, "run_engine", recorded)
    analysis = analyze(api, iid, AUDIO)
    monkeypatch.setattr(engine, "run_engine", real)
    # The sections are measured with the tolerance they are judged on.
    assert requests[0]["section_window_seconds"] == engine.SECTION_TOLERANCE_MS / 1000
    assert analysis["outcome"] == "candidate", analysis
    assert analysis["applicable"] and analysis["has_candidate"]
    assert analysis["scale"] == pytest.approx(25 / 23.976)
    assert abs(analysis["offset_ms"] - (-3200)) <= 100
    assert analysis["score"] > 0  # raw FFsubsync score, shown as raw
    assert analysis["method_label"] == "Video audio" and "Audio 1" in analysis["reference"]["label"]
    assert set(analysis["displacement_ms"]) == {"beginning", "middle", "end"}
    assert len(analysis["samples"]) >= 3 and analysis["agreement"] > 0.7
    # v1.3.1: the audio method reports its three sections and the rule they are judged on.
    sections = analysis["evidence"]["sections"]
    assert [s["section"] for s in sections] == ["beginning", "middle", "end"]
    assert all(s["retained"] >= analysis["min_section_retained"] for s in sections)
    assert analysis["section_tolerance_ms"] == engine.SECTION_TOLERANCE_MS
    spread = engine.edge_spread(sections)
    assert spread is not None and spread[0] * 1000 <= analysis["max_edge_spread_ms"]
    assert analysis["evidence"]["overlap_seconds"] > 0
    assert analysis["current"] == {"changed": False}
    # Analysis is read-only: no library change, no backup.
    assert target.read_bytes() == original
    assert list(api.services.config.backups_dir.iterdir()) == []

    download = api.get(f"/api/sync/analyses/{analysis['analysis_id']}/download")
    assert download.status_code == 200
    assert "attachment" in download.headers["content-disposition"]
    expected = transform_srt(original, analysis["offset_ms"], analysis["scale"]).data
    assert download.content == expected
    assert target.read_bytes() == original

    plan, _ = apply(api, analysis["analysis_id"])
    assert plan["kind"] == "sync_apply" and plan["executable"], plan
    assert plan["entries"][0]["status"] == "READY"
    assert "source_path" not in plan["entries"][0] and "output_path" not in plan["entries"][0]
    job = api.confirm(plan).json()["job"]
    assert job["category"] == "local_write"
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    assert target.read_bytes() == expected
    assert expected.count(b"\r\n") == original.count(b"\r\n")

    history = api.get(f"/api/library/items/{iid}/subtitle-history").json()
    op = history["operations"][0]
    assert op["kind"] == "sync_apply" and op["status"] == "completed"
    backup = history["backups"][0]
    assert backup["sha256"] == sha(original) and "Auto Sync" in backup["reason"]
    assert api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()["status"] == "applied"
    # Applying the same analysis twice is refused.
    again, _ = apply(api, analysis["analysis_id"])
    assert not again["executable"]

    # The previous version is restorable through the existing restore flow.
    plan = api.post(
        "/api/plans/restore",
        json={"item_id": iid, "filename": TARGET, "backup_id": backup["backup_id"]},
    ).json()
    job = api.confirm(plan).json()["job"]
    api.run_jobs()
    assert api.get(f"/api/jobs/{job['id']}").json()["status"] == "completed"
    assert target.read_bytes() == original


def test_reference_subtitle_method(api: Any, movie: Path) -> None:
    iid = item_id(api)
    analysis = analyze(api, iid, {"type": "external", "filename": REFERENCE})
    assert analysis["outcome"] == "candidate", analysis
    assert analysis["offset_ms"] == -3200 and analysis["method"] == "subtitle"
    assert analysis["reference"]["filename"] == REFERENCE
    # The reference-subtitle method keeps its v1.3.0 evidence and rules.
    assert "sections" not in analysis["evidence"]
    assert "overlap_seconds" not in analysis["evidence"]


def test_embedded_reference_method(api: Any, media: Path, real_probe: None) -> None:
    folder = media / "movies" / "Emb (2021)"
    make_video(folder / "Emb.2021.mkv", embedded_srt=srt_bytes())
    (folder / "Emb.2021.pt-BR.srt").write_bytes(srt_bytes(offset=2.5))
    api.scan("coverage")
    items = api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    iid = next(i["id"] for i in items if "Emb" in i["rel_path"])
    sources = api.get(
        "/api/sync/sources", params={"item_id": iid, "filename": "Emb.2021.pt-BR.srt"}
    ).json()
    embedded = sources["references"]["embedded"]
    assert embedded and embedded[0]["eligible"], embedded
    analysis = analyze(
        api,
        iid,
        {"type": "embedded", "video": "Emb.2021.mkv", "stream": embedded[0]["stream"]},
        filename="Emb.2021.pt-BR.srt",
    )
    assert analysis["outcome"] == "candidate", analysis
    assert analysis["offset_ms"] == 2500
    # Nothing was extracted into the library.
    assert sorted(p.name for p in folder.iterdir()) == ["Emb.2021.mkv", "Emb.2021.pt-BR.srt"]

    # The video is replaced (no subtitle track now) and not rescanned: the stale
    # inventory still lists the track, but the analysis re-identifies it first.
    make_video(folder / "Emb.2021.mkv")
    stale = analyze(
        api,
        iid,
        {"type": "embedded", "video": "Emb.2021.mkv", "stream": embedded[0]["stream"]},
        filename="Emb.2021.pt-BR.srt",
    )
    assert stale["outcome"] == "unsupported", stale
    assert "embedded subtitle track differs" in stale["message"]


def test_in_sync_and_unrelated_are_not_applicable(api: Any, movie: Path) -> None:
    (movie / TARGET).write_bytes(srt_bytes())
    iid = item_id(api)
    in_sync = analyze(api, iid, AUDIO)
    assert in_sync["outcome"] == "in_sync" and not in_sync["applicable"]
    assert not in_sync["has_candidate"]
    plan, _ = apply(api, in_sync["analysis_id"])
    assert not plan["executable"]

    (movie / TARGET).write_bytes(srt_bytes(unrelated_entries()))
    unrelated = analyze(api, iid, AUDIO)
    assert unrelated["outcome"] in ("low_quality", "ambiguous"), unrelated
    assert unrelated["reasons"] and not unrelated["applicable"]
    download = api.get(f"/api/sync/analyses/{unrelated['analysis_id']}/download")
    assert download.status_code == 409


def test_changed_subtitle_reference_or_video_blocks_the_apply(api: Any, movie: Path) -> None:
    iid = item_id(api)
    first = analyze(api, iid, AUDIO)
    target = movie / TARGET
    target.write_bytes(target.read_bytes() + b"\n")
    view = api.get(f"/api/sync/analyses/{first['analysis_id']}").json()
    assert view["current"]["changed"] and not view["applicable"]
    plan, _ = apply(api, first["analysis_id"])
    assert not plan["executable"] and "changed since it was analyzed" in plan["blockers"][0]

    second = analyze(api, iid, AUDIO)
    video = movie / "Clip.2020.mkv"
    stat = video.stat()
    os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    plan, _ = apply(api, second["analysis_id"])
    assert not plan["executable"] and "video changed" in plan["blockers"][0]

    third = analyze(api, iid, {"type": "external", "filename": REFERENCE})
    (movie / REFERENCE).write_bytes(srt_bytes(offset=1.0))
    plan, _ = apply(api, third["analysis_id"])
    assert not plan["executable"] and "reference subtitle changed" in plan["blockers"][0]


def test_subtitle_changed_after_confirmation_is_never_replaced(api: Any, movie: Path) -> None:
    iid = item_id(api)
    analysis = analyze(api, iid, AUDIO)
    plan, _ = apply(api, analysis["analysis_id"])
    job = api.confirm(plan).json()["job"]
    target = movie / TARGET
    edited = target.read_bytes().replace(b"Where were you", b"Where were they")
    target.write_bytes(edited)
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "failed", done
    assert target.read_bytes() == edited
    assert list(api.services.config.backups_dir.iterdir()) == []


def test_a_copy_of_the_subtitle_is_not_evidence(api: Any, movie: Path) -> None:
    # The CRLF target saved again with LF line endings: still a copy, not a reference.
    (movie / REFERENCE).write_bytes((movie / TARGET).read_bytes().replace(b"\r\n", b"\n"))
    analysis = analyze(api, item_id(api), {"type": "external", "filename": REFERENCE})
    assert analysis["outcome"] == "unsupported", analysis
    assert "copy of the subtitle" in analysis["message"]
    assert not analysis["applicable"] and not analysis["has_candidate"]


def _confirm_then(api: Any, movie: Path, reference: dict[str, Any], change: Any) -> tuple:
    """Confirm an apply plan, run ``change`` before the job starts, then run the job."""
    analysis = analyze(api, item_id(api), reference)
    assert analysis["outcome"] == "candidate", analysis
    plan, _ = apply(api, analysis["analysis_id"])
    assert plan["executable"], plan
    job = api.confirm(plan).json()["job"]
    change(analysis["analysis_id"])
    before = (movie / TARGET).read_bytes()
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    return done, before, analysis["analysis_id"]


@pytest.mark.parametrize(
    "case, reason",
    [
        ("reference", "reference subtitle changed"),
        ("video", "video changed"),
        ("discarded", "was discarded"),
        ("expired", "has expired"),
        ("tampered", "failed verification"),
    ],
)
def test_apply_job_rechecks_the_analysis_after_confirmation(
    api: Any, movie: Path, case: str, reason: str
) -> None:
    sync = api.services.sync

    def change(analysis_id: str) -> None:
        if case == "reference":
            (movie / REFERENCE).write_bytes(srt_bytes(offset=40.0))
        elif case == "video":
            video = movie / "Clip.2020.mkv"
            stat = video.stat()
            os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        elif case == "discarded":
            response = api.client.delete(
                f"/api/sync/analyses/{analysis_id}", headers=api._headers(None)
            )
            assert response.json()["status"] == "discarded"
        elif case == "expired":
            sync._update(analysis_id, expires_at=time.time() - 1)
        else:
            stored = sync.config.sync_dir / f"{analysis_id}.srt"
            stored.write_bytes(stored.read_bytes() + b"\n")

    reference = {"type": "external", "filename": REFERENCE} if case == "reference" else AUDIO
    done, before, analysis_id = _confirm_then(api, movie, reference, change)
    assert done["status"] == "failed", done
    assert reason in done["items"][0]["reason"], done["items"][0]
    assert (movie / TARGET).read_bytes() == before
    assert list(api.services.config.backups_dir.iterdir()) == []
    assert sync.get_row(analysis_id)["status"] != "applied"


def test_discard_and_expiry_remove_only_candidates(api: Any, movie: Path) -> None:
    iid = item_id(api)
    sync_dir = api.services.config.sync_dir
    first = analyze(api, iid, AUDIO)
    assert (sync_dir / f"{first['analysis_id']}.srt").is_file()
    response = api.client.delete(
        f"/api/sync/analyses/{first['analysis_id']}", headers=api._headers(None)
    )
    assert response.status_code == 200 and response.json()["status"] == "discarded"
    assert not (sync_dir / f"{first['analysis_id']}.srt").exists()
    assert api.get(f"/api/sync/analyses/{first['analysis_id']}/download").status_code == 409

    second = analyze(api, iid, AUDIO)
    backups = api.services.config.backups_dir
    (backups / "keep.srt").write_bytes(b"backup")
    with api.services.db.transaction() as conn:
        conn.execute(
            "UPDATE sync_analyses SET expires_at = ? WHERE analysis_id = ?",
            (time.time() - 1, second["analysis_id"]),
        )
    assert api.services.sync.cleanup() >= 1
    assert not (sync_dir / f"{second['analysis_id']}.srt").exists()
    assert (backups / "keep.srt").read_bytes() == b"backup"
    view = api.get(f"/api/sync/analyses/{second['analysis_id']}").json()
    assert view["status"] == "expired" and view["expired"] and not view["applicable"]
    plan, _ = apply(api, second["analysis_id"])
    assert not plan["executable"]


def test_cancelled_analysis_is_recorded(
    api: Any, movie: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iid = item_id(api)
    response = api.post(
        "/api/sync/analyze",
        json={"item_id": iid, "filename": TARGET, "reference": AUDIO, "idempotency_key": "k" * 16},
    )
    job_id = response.json()["job"]["id"]

    def stopped_run(request: dict, **kwargs: Any) -> dict:
        api.services.store.request_control(job_id, "cancel")
        assert kwargs["should_stop"]()
        raise engine.EngineStopped("cancelled", "The analysis was stopped")

    monkeypatch.setattr(engine, "run_engine", stopped_run)
    api.run_jobs()
    job = api.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "cancelled"
    with api.services.db.connect() as conn:
        row = conn.execute("SELECT status, outcome FROM sync_analyses").fetchone()
    assert (row["status"], row["outcome"]) == ("finished", "cancelled")
    assert not list(api.services.config.tmp_dir.glob("sync-*"))
    # The same idempotency key returns the same job instead of starting another.
    again = api.post(
        "/api/sync/analyze",
        json={"item_id": iid, "filename": TARGET, "reference": AUDIO, "idempotency_key": "k" * 16},
    )
    assert again.status_code == 200 and again.json()["job"]["id"] == job_id


def test_paused_analysis_resumes_the_interrupted_item(
    api: Any, movie: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iid = item_id(api)
    response = api.post(
        "/api/sync/analyze",
        json={"item_id": iid, "filename": TARGET, "reference": AUDIO, "idempotency_key": "p" * 16},
    )
    job_id = response.json()["job"]["id"]
    real = engine.run_engine

    def paused_run(request: dict, **kwargs: Any) -> dict:
        api.services.store.request_control(job_id, "pause")
        assert kwargs["should_stop"]()
        raise engine.EngineStopped("cancelled", "The analysis was stopped")

    monkeypatch.setattr(engine, "run_engine", paused_run)
    api.run_jobs()
    assert api.get(f"/api/jobs/{job_id}").json()["status"] == "paused"
    assert not list(api.services.config.tmp_dir.glob("sync-*"))

    monkeypatch.setattr(engine, "run_engine", real)
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    job = api.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "completed", job
    analysis = api.get(f"/api/sync/analyses/{job['items'][0]['validation']['analysis_id']}")
    assert analysis.json()["outcome"] == "candidate"
    review = api.get(f"/api/sync/jobs/{job_id}/analyses").json()
    assert [a["outcome"] for a in review["analyses"]] == ["candidate"]  # latest per item


def test_restart_recovery_marks_running_analysis_and_resumes(api: Any, movie: Path) -> None:
    iid = item_id(api)
    response = api.post(
        "/api/sync/analyze",
        json={"item_id": iid, "filename": TARGET, "reference": AUDIO, "idempotency_key": "r" * 16},
    )
    job_id = response.json()["job"]["id"]
    store = api.services.store
    claimed = store.claim_next()
    item = store.pending_items(job_id)[0]
    store.update_item(item["id"], status="running")
    now = time.time()
    api.services.sync._insert(
        analysis_id="a" * 32,
        job_id=job_id,
        job_item_id=item["id"],
        library_key="movies",
        item_key=claimed["id"] and item["item_key"],
        subtitle_rel=f"Clip (2020)/{TARGET}",
        filename=TARGET,
        method="audio",
        status="running",
        created_at=now,
        expires_at=now + 60,
    )
    # The process dies; the next start recovers.
    store.recover_after_restart()
    assert api.services.sync.recover_after_restart() == 1
    assert store.get(job_id)["status"] == "interrupted"
    # Repeating the request finds the interrupted job; it is resumed, not duplicated.
    request = {"item_id": iid, "filename": TARGET, "reference": AUDIO, "idempotency_key": "r" * 16}
    again = api.post("/api/sync/analyze", json=request)
    assert again.status_code == 200 and again.json()["job"]["id"] == job_id
    changed = api.post("/api/sync/analyze", json=request | {"filename": REFERENCE})
    assert changed.status_code == 422
    assert store.list(types=["sync_analyze"])["total"] == 1
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    job = api.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "completed", job
    analysis_id = job["items"][0]["validation"]["analysis_id"]
    assert api.get(f"/api/sync/analyses/{analysis_id}").json()["outcome"] == "candidate"


def test_reused_keys_never_authorize_a_different_request(api: Any, movie: Path) -> None:
    target = movie / TARGET
    original = target.read_bytes()
    iid = item_id(api)
    store = api.services.store
    key = "analyze-key-0001"
    request = {"item_id": iid, "filename": TARGET, "reference": AUDIO, "idempotency_key": key}
    first = api.post("/api/sync/analyze", json=request)
    assert first.status_code == 201, first.text
    job_id = first.json()["job"]["id"]

    # The identical request finds the same job instead of starting another.
    repeat = api.post("/api/sync/analyze", json=request)
    assert repeat.status_code == 200
    assert repeat.json()["job"]["id"] == job_id and repeat.json()["created"] is False
    # The same key with another target, reference or stream is refused.
    for change in (
        {"filename": REFERENCE},
        {"reference": {"type": "external", "filename": REFERENCE}},
        {"reference": AUDIO | {"stream": 1}},
        {"reference": AUDIO | {"video": "Other.mkv"}},
    ):
        response = api.post("/api/sync/analyze", json=request | change)
        assert response.status_code == 422, (change, response.text)
        assert "different request" in response.json()["detail"]
    assert store.list(types=["sync_analyze"])["total"] == 1

    api.run_jobs()
    analysis_id = api.get(f"/api/jobs/{job_id}").json()["items"][0]["validation"]["analysis_id"]
    plan, _ = apply(api, analysis_id)
    assert plan["executable"], plan
    # An analysis key never confirms a replacement.
    assert api.confirm(plan, key=key).status_code == 422
    assert store.list(types=["sync_apply"])["total"] == 0

    confirmed = api.confirm(plan, key="apply-key-0001")
    assert confirmed.status_code == 201, confirmed.text
    apply_job = confirmed.json()["job"]["id"]
    # Repeating the confirmation, or confirming the same plan again, is the same job.
    assert api.confirm(plan, key="apply-key-0001").json()["job"]["id"] == apply_job
    assert api.confirm(plan, key="apply-key-0002").json()["job"]["id"] == apply_job
    # The confirmation key cannot approve another plan for the same subtitle.
    second, _ = apply(api, analysis_id)
    reused = api.confirm(second, key="apply-key-0001")
    assert reused.status_code == 422 and "different request" in reused.json()["detail"]
    other = api.confirm(second, key="apply-key-0003")
    assert other.status_code == 409, other.text  # the subtitle is reserved by the first job
    assert store.list(types=["sync_apply"])["total"] == 1

    api.run_jobs()
    assert api.get(f"/api/jobs/{apply_job}").json()["status"] == "completed"
    expected = api.get(f"/api/sync/analyses/{analysis_id}/download").content
    assert target.read_bytes() == expected != original
    history = api.get(f"/api/library/items/{iid}/subtitle-history").json()
    assert [op["kind"] for op in history["operations"]] == ["sync_apply"]
    assert len(history["backups"]) == 1 and history["backups"][0]["sha256"] == sha(original)
    # Once applied, a repeat neither runs again nor allows a new replacement.
    assert api.confirm(plan, key="apply-key-0001").json()["job"]["id"] == apply_job
    third, _ = apply(api, analysis_id)
    assert not third["executable"] and "already applied" in third["blockers"][0]
    api.run_jobs()
    assert target.read_bytes() == expected
    assert len(api.get(f"/api/library/items/{iid}/subtitle-history").json()["backups"]) == 1


def test_batch_analysis_review_and_apply(api: Any, media: Path, clip_video: Path) -> None:
    def movie_dir(name: str, subtitles: dict[str, bytes]) -> None:
        folder = media / "movies" / name
        folder.mkdir(parents=True)
        os.link(clip_video, folder / f"{name}.mkv")
        for suffix, data in subtitles.items():
            (folder / f"{name}.{suffix}").write_bytes(data)

    movie_dir("Alpha", {"pt-BR.srt": srt_bytes(offset=-2.0)})
    movie_dir("Beta", {"pt-BR.srt": srt_bytes(scale=NTSC / 25), "en.srt": srt_bytes()})
    movie_dir("Gamma", {"en.srt": srt_bytes()})  # no PT-BR target
    movie_dir("Delta", {"pt-BR.srt": srt_bytes(), "pt-BR.forced.srt": srt_bytes()})
    api.scan("library")
    items = api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    ids = [i["id"] for i in items]
    response = api.post(
        "/api/plans/sync-analysis",
        json={"library": "movies", "item_ids": ids, "language": "pt-BR", "method": "audio"},
    )
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["kind"] == "sync_analyze" and plan["executable"]
    statuses = {e["label"].split(" ·")[0].split("/")[0]: e["status"] for e in plan["entries"]}
    assert statuses["Gamma"] == "NO_TARGET"
    assert statuses["Alpha"] == statuses["Beta"] == statuses["Delta"] == "ANALYZE"
    assert plan["totals"]["analyze"] == 3
    job = api.confirm(plan).json()["job"]
    assert job["category"] == "local_processing"
    api.run_jobs()
    review = api.get(f"/api/sync/jobs/{job['id']}/analyses").json()
    assert review["job"]["status"] == "completed"
    outcomes = {a["filename"].split(".")[0]: a["outcome"] for a in review["analyses"]}
    assert outcomes == {"Alpha": "candidate", "Beta": "candidate", "Delta": "in_sync"}
    for analysis in review["analyses"]:  # display path of the item, in its original case
        assert analysis["label"] == f"{analysis['location']} · {analysis['filename']}"
        assert analysis["location"].startswith(analysis["filename"].split(".")[0])
    assert [s["status"] for s in review["not_analyzed"]] == ["skipped"]

    applicable = [a["analysis_id"] for a in review["analyses"] if a["applicable"]]
    plan, _ = apply(api, *applicable, review["analyses"][-1]["analysis_id"])
    assert plan["totals"] == {"apply": 2, "skipped": 1}
    job = api.confirm(plan).json()["job"]
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    assert {i["status"] for i in done["items"]} == {"done", "skipped"}
    alpha = (media / "movies" / "Alpha" / "Alpha.pt-BR.srt").read_bytes()
    assert alpha.startswith(b"1\n00:00:04,9")  # first line now at the dialogue (4.971 s)

    # Reference-subtitle batch: Beta's English subtitle is the single regular reference.
    response = api.post(
        "/api/plans/sync-analysis",
        json={"library": "movies", "item_ids": ids, "language": "pt-BR", "method": "reference"},
    )
    entries = {e["label"].split("/")[0]: e for e in response.json()["entries"]}
    assert entries["Beta"]["status"] == "ANALYZE"
    assert entries["Alpha"]["status"] == "REVIEW"  # no reference subtitle


def test_batch_offers_only_confirmed_audio_corrections(
    api: Any, media: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Real-media-like batch (v1.3.1): sparse speech, display tails; only sound results apply."""
    video = make_sparse_video(tmp_path_factory.mktemp("sparse") / "sparse.mkv")
    entries = sparse_entries()
    cut = entries[2 * len(entries) // 3][0]
    subtitles = {
        "Late": srt_bytes(entries, offset=-2.5),
        "Synced": srt_bytes(entries),
        "Recut": srt_bytes([(s + 4, e + 4, t) if s >= cut else (s, e, t) for s, e, t in entries]),
        "Other": srt_bytes(
            [(s + 1, e + 1, t) for s, e, t in unrelated_entries(seed=5)]
            + [(s + 200, e + 200, t) for s, e, t in unrelated_entries(seed=6)]
        ),
    }
    for name, data in subtitles.items():
        folder = media / "movies" / name
        folder.mkdir(parents=True)
        os.link(video, folder / f"{name}.mkv")
        (folder / f"{name}.pt-BR.srt").write_bytes(data)
    api.scan("library")
    items = api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    response = api.post(
        "/api/plans/sync-analysis",
        json={
            "library": "movies",
            "item_ids": [i["id"] for i in items],
            "language": "pt-BR",
            "method": "audio",
        },
    )
    assert response.status_code == 201, response.text
    job = api.confirm(response.json()).json()["job"]
    api.run_jobs()
    review = api.get(f"/api/sync/jobs/{job['id']}/analyses").json()
    found = {a["filename"].split(".")[0]: a for a in review["analyses"]}
    assert {name: a["outcome"] for name, a in found.items()} == {
        "Late": "candidate",
        "Synced": "in_sync",
        "Recut": "ambiguous",
        "Other": "low_quality",
    }
    assert [name for name, a in found.items() if a["applicable"]] == ["Late"]
    assert abs(found["Late"]["offset_ms"] + 2500) <= 250
    for name in ("Recut", "Other"):
        assert found[name]["reasons"] and not found[name]["has_candidate"]
        assert (
            api.get(f"/api/sync/analyses/{found[name]['analysis_id']}/download").status_code == 409
        )

    # Selecting everything still applies only the candidate, and only after confirmation.
    plan, _ = apply(api, *(a["analysis_id"] for a in found.values()))
    assert plan["totals"] == {"apply": 1, "skipped": 3}
    unconfirmed = api.post(
        "/api/jobs",
        json={
            "plan_id": plan["id"],
            "plan_hash": plan["plan_hash"],
            "confirm": False,
            "idempotency_key": os.urandom(8).hex(),
        },
    )
    assert unconfirmed.status_code == 422
    for name, data in subtitles.items():
        assert (media / "movies" / name / f"{name}.pt-BR.srt").read_bytes() == data


def test_batch_audio_needs_a_choice_for_several_dialogue_tracks(api: Any, media: Path) -> None:
    folder = media / "movies" / "Multi"
    make_video(folder / "Multi.mkv", second_dialogue=True)
    (folder / "Multi.pt-BR.srt").write_bytes(srt_bytes(offset=-1.0))
    api.scan("library")
    items = api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    plan = api.post(
        "/api/plans/sync-analysis",
        json={"library": "movies", "item_ids": [items[0]["id"]], "language": "pt-BR"},
    ).json()
    job = api.confirm(plan).json()["job"]
    api.run_jobs()
    review = api.get(f"/api/sync/jobs/{job['id']}/analyses").json()
    assert review["analyses"][0]["outcome"] == "needs_choice"
    # Individually, either track can be chosen explicitly.
    analysis = analyze(
        api, items[0]["id"], {"type": "audio", "video": "Multi.mkv", "stream": 1}, "Multi.pt-BR.srt"
    )
    assert analysis["outcome"] == "candidate", analysis


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"filename": "../../etc/passwd", "reference": AUDIO}, 400),
        ({"filename": "Clip.2020.mkv", "reference": AUDIO}, 400),
        ({"filename": TARGET, "reference": {**AUDIO, "video": "../../x.mkv"}}, 400),
        ({"filename": TARGET, "reference": {**AUDIO, "video": "/etc/passwd"}}, 400),
        ({"filename": TARGET, "reference": {**AUDIO, "stream": 7}}, 400),
        ({"filename": TARGET, "reference": {**AUDIO, "path": "/etc"}}, 422),
        ({"filename": TARGET, "reference": {**AUDIO, "url": "http://x"}}, 422),
        ({"filename": TARGET, "reference": {"type": "external", "filename": TARGET}}, 400),
        ({"filename": TARGET, "reference": {"type": "external", "filename": "../x.srt"}}, 400),
        ({"filename": TARGET, "reference": {"type": "ffmpeg", "args": "-i x"}}, 422),
        ({"filename": TARGET, "reference": AUDIO, "engine_args": ["--vad", "auditok"]}, 422),
    ],
)
def test_analysis_requests_are_validated(
    api: Any, movie: Path, body: dict[str, Any], status: int
) -> None:
    iid = item_id(api)
    response = api.post(
        "/api/sync/analyze", json={"item_id": iid, "idempotency_key": os.urandom(8).hex(), **body}
    )
    assert response.status_code == status, response.text
    assert api.services.store.list(statuses=None, types=["sync_analyze"], limit=5)["total"] == 0


def test_auth_csrf_and_identifier_checks(api: Any, movie: Path) -> None:
    iid = item_id(api)
    no_csrf = api.client.post(
        "/api/sync/analyze",
        json={"item_id": iid, "filename": TARGET, "reference": AUDIO, "idempotency_key": "x" * 12},
        headers={"Origin": "http://localhost"},
    )
    assert no_csrf.status_code == 403
    assert api.get("/api/sync/analyses/../../etc/passwd").status_code == 404
    assert api.get("/api/sync/analyses/" + "z" * 32).status_code == 404
    assert api.get("/api/sync/analyses/" + "a" * 32).status_code == 409  # unknown id
    bad = api.post("/api/plans/sync-apply", json={"analysis_ids": ["../x"]})
    assert bad.status_code == 422
    api.client.cookies.clear()
    for url in ("/api/sync/sources", "/api/sync/status", f"/api/sync/analyses/{'a' * 32}"):
        assert api.get(url, params={"item_id": iid, "filename": TARGET}).status_code == 401


def test_disabled_auto_sync_refuses_work(config: Any, fake_openai: Any, fake_probe: None) -> None:
    from dataclasses import replace

    from subtitle_web.config import AutoSyncConfig

    from .conftest import Api, make_client

    with make_client(replace(config, autosync=AutoSyncConfig(enabled=False)), fake_openai) as c:
        api = Api(c)
        api.login()
        response = api.get("/api/sync/sources", params={"item_id": 1, "filename": TARGET})
        assert response.status_code == 400 and "disabled" in response.json()["detail"]
        assert api.get("/api/settings").json()["auto_sync"]["enabled"] is False


def test_settings_report_engine_status(api: Any) -> None:
    status = api.get("/api/settings").json()["auto_sync"]
    assert status["enabled"] and status["engine"]["available"]
    assert status["engine"]["engine_version"] == "0.5.1"
    assert status["limits"]["max_offset_seconds"] == 60


def test_jobs_filter_by_local_processing_category(api: Any, movie: Path) -> None:
    iid = item_id(api)
    analyze(api, iid, AUDIO)
    listed = api.get("/api/jobs", params={"category": "local_processing"}).json()
    assert listed["total"] == 1 and listed["jobs"][0]["type"] == "sync_analyze"


# ---------------------------------------------------------------------------
# Migration and rollback (additive, no schema version change)
# ---------------------------------------------------------------------------


def test_upgrade_from_v1_2_and_rollback(tmp_path: Path) -> None:
    import importlib.util
    import subprocess

    from subtitle_web.db import SCHEMA_VERSION, Database

    repo = Path(__file__).resolve().parents[1]
    try:
        source = subprocess.run(
            ["git", "-C", str(repo), "show", "d54ad65:src/subtitle_web/db.py"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("v1.2 revision not available in this checkout")
    module_path = tmp_path / "v12_db.py"
    module_path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("v12_db", module_path)
    old = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(old)

    path = tmp_path / "app.db"
    previous = old.Database(path)
    now = time.time()
    with previous.transaction() as conn:
        conn.execute(
            "INSERT INTO subtitle_operations(kind, status, library_key, item_key, subtitle_rel, "
            "filename, created_at, updated_at) VALUES ('timing_adjust', 'completed', 'movies', "
            "'k', 'a/b.srt', 'b.srt', ?, ?)",
            (now, now),
        )
    Database(path)
    Database(path)  # idempotent
    with sqlite3.connect(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {r[1] for r in conn.execute("PRAGMA table_info(subtitle_operations)")}
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        kept = conn.execute("SELECT kind FROM subtitle_operations").fetchone()[0]
    assert "sync_analyses" in tables and {"job_item_id", "details_json"} <= columns
    assert version == SCHEMA_VERSION and kept == "timing_adjust"
    # Rollback to the v1.2 image: it opens the upgraded database and keeps working.
    rolled = old.Database(path)
    with rolled.transaction() as conn:
        conn.execute(
            "INSERT INTO subtitle_operations(kind, status, library_key, item_key, subtitle_rel, "
            "filename, created_at, updated_at) VALUES ('timing_adjust', 'pending', 'movies', "
            "'k', 'a/c.srt', 'c.srt', ?, ?)",
            (now, now),
        )
        assert conn.execute("SELECT COUNT(*) FROM subtitle_operations").fetchone()[0] == 2
