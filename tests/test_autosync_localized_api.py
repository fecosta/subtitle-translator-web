"""Localized verification policy (v1.4.0) through the API, with the real engine.

The analysis itself is real (FFsubsync, WebRTC VAD, the worker's localized
windows). To exercise every policy branch on the short synthetic clip, some
tests then set the stored localized classification of a finished analysis
directly in the database, as a result with that classification would be
stored. The browser never sends a classification: it can only name an analysis.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.engine import localized as local_check
from subtitle_web.engine.timing import transform_srt

from .sync_fixtures import make_video, srt_bytes, unrelated_entries
from .test_autosync_api import AUDIO, NTSC, REFERENCE, TARGET, analyze, apply, item_id, sha

pytestmark = pytest.mark.ffmpeg


@pytest.fixture(scope="module")
def clip_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_video(tmp_path_factory.mktemp("clip") / "Clip.2020.mkv")


@pytest.fixture
def movie(media: Path, clip_video: Path) -> Path:
    """The movie of test_autosync_api: a PT-BR subtitle 3.2 s early for a 25 fps release."""
    folder = media / "movies" / "Clip (2020)"
    folder.mkdir(parents=True)
    os.link(clip_video, folder / "Clip.2020.mkv")
    (folder / TARGET).write_bytes(srt_bytes(scale=25 / NTSC, offset=-3.2, crlf=True, styled=True))
    (folder / REFERENCE).write_bytes(srt_bytes())
    return folder


def set_localized(api: Any, analysis_id: str, status: str | None, **extra: Any) -> None:
    """Store another localized classification for a finished analysis (or none: pre-v1.4)."""
    with api.services.db.transaction() as conn:
        row = conn.execute(
            "SELECT result_json FROM sync_analyses WHERE analysis_id = ?", (analysis_id,)
        ).fetchone()
        result = json.loads(row["result_json"])
        if status is None:
            result.pop("localized", None)
        else:
            result["localized"] = {
                **result["localized"],
                "status": status,
                "label": local_check.STATUSES[status],
                "summary": f"stored {status}",
                **extra,
            }
        conn.execute(
            "UPDATE sync_analyses SET result_json = ? WHERE analysis_id = ?",
            (json.dumps(result), analysis_id),
        )


def confirm(api: Any, plan: dict, *, acknowledged: bool | None = None, key: str | None = None):
    body: dict[str, Any] = {
        "plan_id": plan["id"],
        "plan_hash": plan["plan_hash"],
        "confirm": True,
        "idempotency_key": key or os.urandom(8).hex(),
    }
    if acknowledged is not None:
        body["review_acknowledged"] = acknowledged
    return api.post("/api/jobs", json=body)


def test_audio_result_reports_localized_consistency(api: Any, movie: Path) -> None:
    analysis = analyze(api, item_id(api), AUDIO)
    assert analysis["outcome"] == "candidate"
    local = analysis["localized"]
    assert local["status"] == "consistent", local
    assert local["policy"] == local_check.POLICY_VERSION
    assert local["measured"] == local["windows"] >= 5
    sections = local["sections"]
    assert [s["first_entry"] for s in sections][0] == 1 and sections[-1]["last_entry"] == 37
    # Section times are media times of the corrected subtitle, inside the 3-minute clip.
    assert all(0 <= s["start_ms"] < s["end_ms"] <= 181_000 for s in sections)
    assert all(s["status"] == "consistent" and s["checkpoint_ms"] is None for s in sections)
    raw = analysis["evidence"]["localized"]
    assert raw["version"] == 1 and raw["seconds"] < 1.0  # reuses the decoded speech
    assert analysis["review"] == {"tier": "ordinary", "reason": None, "acknowledgment": None}
    assert analysis["applicable"] and analysis["batch_eligible"]
    assert not analysis["individual_review"]


@pytest.mark.parametrize("status", ["ambiguous", "insufficient"])
def test_unverified_localized_result_needs_individual_acknowledgment(
    api: Any, movie: Path, status: str
) -> None:
    target = movie / TARGET
    original = target.read_bytes()
    iid = item_id(api)
    analysis = analyze(api, iid, AUDIO)
    set_localized(api, analysis["analysis_id"], status)
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["applicable"] and view["individual_review"] and not view["batch_eligible"]
    assert view["review"]["tier"] == "individual"
    assert view["review"]["acknowledgment"] == local_check.ACKNOWLEDGMENT[status]
    # Preview data and download stay available.
    download = api.get(f"/api/sync/analyses/{analysis['analysis_id']}/download")
    assert download.status_code == 200

    plan, _ = apply(api, analysis["analysis_id"])
    assert plan["executable"] and plan["review"]["status"] == status
    assert plan["review"]["statement"] == local_check.ACKNOWLEDGMENT[status]
    assert plan["entries"][0]["review"]["analysis_id"] == analysis["analysis_id"]
    # Confirming without the acknowledgment is refused by the server.
    for acknowledged in (None, False):
        refused = confirm(api, plan, acknowledged=acknowledged)
        assert refused.status_code == 409, refused.text
        assert "individual review" in refused.json()["detail"]
    assert target.read_bytes() == original

    key = os.urandom(8).hex()
    created = confirm(api, plan, acknowledged=True, key=key)
    assert created.status_code == 201, created.text
    job = created.json()["job"]
    # Repeating the confirmation is idempotent: the same job, never a second one.
    again = confirm(api, plan, acknowledged=True, key=key)
    assert again.status_code == 200 and again.json()["job"]["id"] == job["id"]
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "completed", done
    expected = transform_srt(original, analysis["offset_ms"], analysis["scale"]).data
    assert target.read_bytes() == expected
    messages = [e["message"] for e in done["events"]]
    assert any(m.startswith("Individual review acknowledged") for m in messages)
    with api.services.db.connect() as conn:
        params = json.loads(
            conn.execute("SELECT params_json FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0]
        )
    assert params["review"]["acknowledged"] is True
    assert params["review"]["analysis_id"] == analysis["analysis_id"]

    # The replaced subtitle is restorable from its verified backup.
    history = api.get(f"/api/library/items/{iid}/subtitle-history").json()
    backup = history["backups"][0]
    assert backup["sha256"] == sha(original)
    restore = api.post(
        "/api/plans/restore",
        json={"item_id": iid, "filename": TARGET, "backup_id": backup["backup_id"]},
    ).json()
    job = api.confirm(restore).json()["job"]
    api.run_jobs()
    assert target.read_bytes() == original


def test_potential_mismatch_allows_download_but_never_replacement(api: Any, movie: Path) -> None:
    target = movie / TARGET
    original = target.read_bytes()
    analysis = analyze(api, item_id(api), AUDIO)
    set_localized(api, analysis["analysis_id"], "mismatch")
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["outcome"] == "candidate"  # the global assessment is unchanged
    assert view["localized"]["status"] == "mismatch"
    assert not view["applicable"] and not view["batch_eligible"] and not view["individual_review"]
    assert view["review"]["tier"] == "blocked"
    assert "Replacement is not offered" in view["review"]["reason"]
    assert view["has_candidate"]
    assert api.get(f"/api/sync/analyses/{analysis['analysis_id']}/download").status_code == 200

    plan, _ = apply(api, analysis["analysis_id"])
    assert not plan["executable"] and "Potential localized mismatch" in plan["blockers"][0]
    assert "review" not in plan
    # No acknowledgment overrides a detected mismatch.
    refused = confirm(api, plan, acknowledged=True)
    assert refused.status_code in (409, 422), refused.text
    assert target.read_bytes() == original


def test_older_analysis_requires_a_fresh_analysis(api: Any, movie: Path) -> None:
    analysis = analyze(api, item_id(api), AUDIO)
    stored = analysis["localized"]
    set_localized(api, analysis["analysis_id"], None)  # as recorded by v1.3.x
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["localized"]["status"] == "not_evaluated"
    assert "before localized verification" in view["localized"]["summary"]
    assert not view["applicable"] and view["has_candidate"]
    plan, _ = apply(api, analysis["analysis_id"])
    assert not plan["executable"] and "analyze the subtitle again" in plan["blockers"][0]
    # Results of another policy version are not treated as verified either.
    with api.services.db.transaction() as conn:
        row = conn.execute(
            "SELECT result_json FROM sync_analyses WHERE analysis_id = ?",
            (analysis["analysis_id"],),
        ).fetchone()
        result = json.loads(row["result_json"]) | {"localized": {**stored, "policy": 0}}
        conn.execute(
            "UPDATE sync_analyses SET result_json = ? WHERE analysis_id = ?",
            (json.dumps(result), analysis["analysis_id"]),
        )
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["localized"]["status"] == "not_evaluated" and not view["applicable"]
    # The analysis that is still current shows up as "previous" with the same view.
    sources = api.get(
        "/api/sync/sources", params={"item_id": item_id(api), "filename": TARGET}
    ).json()
    assert sources["previous"]["localized"]["status"] == "not_evaluated"


def test_failed_localized_measurement_is_not_evaluated(api: Any, movie: Path) -> None:
    analysis = analyze(api, item_id(api), AUDIO)
    with api.services.db.transaction() as conn:
        row = conn.execute(
            "SELECT result_json FROM sync_analyses WHERE analysis_id = ?",
            (analysis["analysis_id"],),
        ).fetchone()
        result = json.loads(row["result_json"])
        result["localized"] = local_check.assess({"version": 1, "error": "MemoryError"})
        conn.execute(
            "UPDATE sync_analyses SET result_json = ? WHERE analysis_id = ?",
            (json.dumps(result), analysis["analysis_id"]),
        )
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["localized"]["status"] == "not_evaluated" and not view["applicable"]
    assert "failed" in view["review"]["reason"]
    # A stored status the policy does not recognize fails closed, at plan time too.
    result["localized"] = {**result["localized"], "status": "verified", "policy": 1}
    with api.services.db.transaction() as conn:
        conn.execute(
            "UPDATE sync_analyses SET result_json = ? WHERE analysis_id = ?",
            (json.dumps(result), analysis["analysis_id"]),
        )
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["localized"]["status"] == "not_evaluated" and not view["applicable"]
    plan, _ = apply(api, analysis["analysis_id"])
    assert not plan["executable"] and plan["blockers"]
    assert api.services.sync.apply_blocker(analysis["analysis_id"], acknowledged=True)


def test_globally_rejected_result_is_never_promoted(api: Any, movie: Path) -> None:
    (movie / TARGET).write_bytes(srt_bytes(unrelated_entries()))
    analysis = analyze(api, item_id(api), AUDIO)
    assert analysis["outcome"] not in ("candidate", "in_sync"), analysis["outcome"]
    if analysis.get("localized"):
        set_localized(api, analysis["analysis_id"], "consistent")
    view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert not view["applicable"] and view["review"]["tier"] is None
    assert not view["batch_eligible"] and not view["individual_review"]
    plan, _ = apply(api, analysis["analysis_id"])
    assert not plan["executable"]


def test_batch_apply_never_includes_results_that_need_individual_review(
    api: Any, movie: Path
) -> None:
    (movie / REFERENCE).write_bytes(srt_bytes(offset=-2.0))  # a second subtitle to correct
    iid = item_id(api)
    first = analyze(api, iid, AUDIO)
    second = analyze(api, iid, AUDIO, filename=REFERENCE)
    assert first["batch_eligible"] and second["outcome"] in ("candidate", "in_sync")
    set_localized(api, second["analysis_id"], "ambiguous")
    second = api.get(f"/api/sync/analyses/{second['analysis_id']}").json()
    plan, _ = apply(api, first["analysis_id"], second["analysis_id"])
    by_id = {e["analysis_id"]: e for e in plan["entries"]}
    assert by_id[first["analysis_id"]]["status"] == "READY"
    assert by_id[second["analysis_id"]]["status"] == "SKIP"
    assert "Individual review required" in by_id[second["analysis_id"]]["reason"]
    assert "review" not in plan and plan["executable"]
    # An acknowledgment sent with a batch plan acknowledges nothing.
    job = confirm(api, plan, acknowledged=True).json()["job"]
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert {i["status"] for i in done["items"]} == {"done", "skipped"}
    assert not any("Individual review" in e["message"] for e in done["events"])
    assert (movie / REFERENCE).read_bytes() == srt_bytes(offset=-2.0)  # untouched
    # A batch of only such results is not executable at all.
    set_localized(api, first["analysis_id"], "insufficient")
    only, _ = apply(api, second["analysis_id"], first["analysis_id"])
    assert not only["executable"]


def test_apply_job_rechecks_the_localized_policy(api: Any, movie: Path) -> None:
    target = movie / TARGET
    original = target.read_bytes()
    iid = item_id(api)
    analysis = analyze(api, iid, AUDIO)
    plan, _ = apply(api, analysis["analysis_id"])
    assert plan["executable"] and "review" not in plan
    job = confirm(api, plan).json()["job"]
    # Between confirmation and execution the stored result no longer allows an ordinary apply.
    set_localized(api, analysis["analysis_id"], "ambiguous")
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["items"][0]["status"] == "failed"
    assert "individual review" in done["items"][0]["reason"]
    set_localized(api, analysis["analysis_id"], "mismatch")
    assert target.read_bytes() == original
    # An acknowledgment recorded for another analysis does not count either.
    second = analyze(api, iid, AUDIO)
    set_localized(api, second["analysis_id"], "ambiguous")
    plan, _ = apply(api, second["analysis_id"])
    job = confirm(api, plan, acknowledged=True).json()["job"]
    with api.services.db.transaction() as conn:
        row = conn.execute("SELECT params_json FROM jobs WHERE id = ?", (job["id"],)).fetchone()
        params = json.loads(row[0])
        params["review"]["analysis_id"] = analysis["analysis_id"]
        conn.execute(
            "UPDATE jobs SET params_json = ? WHERE id = ?", (json.dumps(params), job["id"])
        )
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    assert done["items"][0]["status"] == "failed"
    assert target.read_bytes() == original


def test_browser_cannot_change_the_classification(api: Any, movie: Path) -> None:
    analysis = analyze(api, item_id(api), AUDIO)
    set_localized(api, analysis["analysis_id"], "ambiguous")
    bad = api.post(
        "/api/plans/sync-apply",
        json={"analysis_ids": [analysis["analysis_id"]], "localized": "consistent"},
    )
    assert bad.status_code == 422
    plan, _ = apply(api, analysis["analysis_id"])
    tampered = {**plan, "plan_hash": "0" * 64}
    assert confirm(api, tampered, acknowledged=True).status_code == 422
    assert confirm(api, plan, acknowledged="yes").status_code == 422  # type: ignore[arg-type]


def test_reference_subtitle_method_keeps_its_behaviour(api: Any, movie: Path) -> None:
    analysis = analyze(api, item_id(api), {"type": "external", "filename": REFERENCE})
    assert analysis["outcome"] == "candidate"
    assert analysis["localized"] is None and "localized" not in analysis["evidence"]
    assert analysis["review"]["tier"] == "ordinary"
    assert analysis["applicable"] and analysis["batch_eligible"]
    plan, _ = apply(api, analysis["analysis_id"])
    assert plan["executable"] and "review" not in plan
    assert abs(analysis["offset_ms"] - (-3200)) <= 100
    assert analysis["scale"] == pytest.approx(25 / NTSC, abs=1e-5)


def test_prepare_rollback_leaves_nothing_v13_would_apply_unrestricted(
    api: Any, movie: Path
) -> None:
    """Before a rollback to v1.3.x (which ignores the localized result), results that
    v1.4.0 restricts are discarded and open apply plans expire; history stays."""
    from subtitle_web.rollback import RollbackRefused, prepare_rollback

    config, db = api.services.config, api.services.db
    target = movie / TARGET
    original = target.read_bytes()
    iid = item_id(api)
    # A consistent result keeps the behaviour it was made under.
    ok = analyze(api, iid, AUDIO)
    set_localized(api, ok["analysis_id"], "consistent")
    ok_plan, _ = apply(api, ok["analysis_id"])
    summary = prepare_rollback(db, config.sync_dir)
    assert summary["discarded"] == {} and summary["plans_expired"] == 1
    assert api.get(f"/api/sync/analyses/{ok['analysis_id']}").json()["status"] == "finished"
    expired = confirm(api, ok_plan)
    assert expired.status_code != 201 and "expired" in expired.json()["detail"]
    # A v1.3.x result (no localized result) is restricted in v1.4, so it goes too:
    # v1.3.x would otherwise offer it again in place of a newer restricted one.
    set_localized(api, ok["analysis_id"], None)
    assert prepare_rollback(db, config.sync_dir)["discarded"] == {"not_evaluated": 1}
    assert api.get(f"/api/sync/analyses/{ok['analysis_id']}").json()["status"] == "discarded"
    # So is a record that cannot be read (instead of the command failing).
    for broken in ("null", "[]", "{not json", '{"localized": []}', '{"localized": "x"}'):
        bad = analyze(api, iid, AUDIO)
        with db.transaction() as conn:
            conn.execute(
                "UPDATE sync_analyses SET result_json = ? WHERE analysis_id = ?",
                (broken, bad["analysis_id"]),
            )
        assert prepare_rollback(db, config.sync_dir)["discarded"] == {"not_evaluated": 1}

    # It refuses while an Auto Sync analysis is pending (the application is working).
    queued = api.post(
        "/api/sync/analyze",
        json={
            "item_id": iid,
            "filename": TARGET,
            "reference": AUDIO,
            "idempotency_key": os.urandom(8).hex(),
        },
    )
    assert queued.status_code == 201, queued.text
    with pytest.raises(RollbackRefused, match="analyses are not finished"):
        prepare_rollback(db, config.sync_dir)
    api.run_jobs()
    prepare_rollback(db, config.sync_dir)  # settles whatever that analysis found

    for status in ("ambiguous", "insufficient", "mismatch"):
        analysis = analyze(api, iid, AUDIO)
        set_localized(api, analysis["analysis_id"], status)
        plan, _ = apply(api, analysis["analysis_id"])
        candidate = (
            config.sync_dir / api.services.sync.get_row(analysis["analysis_id"])["candidate_name"]
        )
        assert candidate.exists()
        summary = prepare_rollback(db, config.sync_dir)
        assert summary["discarded"] == {status: 1}
        assert summary["discarded_ids"] == [analysis["analysis_id"]]
        view = api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
        assert view["status"] == "discarded" and not view["applicable"]
        assert not candidate.exists()
        refused = confirm(api, plan, acknowledged=True)
        assert refused.status_code != 201
        # Running it again changes nothing more.
        assert prepare_rollback(db, config.sync_dir) == {
            "discarded": {},
            "discarded_ids": [],
            "plans_expired": 0,
        }
    assert target.read_bytes() == original

    # It refuses while an Auto Sync apply job is unfinished.
    analysis = analyze(api, iid, AUDIO)
    set_localized(api, analysis["analysis_id"], "ambiguous")
    plan, _ = apply(api, analysis["analysis_id"])
    assert confirm(api, plan, acknowledged=True).status_code == 201
    with pytest.raises(RollbackRefused, match="not finished"):
        prepare_rollback(db, config.sync_dir)
    assert api.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()["status"] == "finished"
    api.run_jobs()
    assert prepare_rollback(db, config.sync_dir)["discarded"] == {}  # applied, kept as applied
    with db.connect() as conn:
        kept = conn.execute("SELECT COUNT(*) FROM subtitle_backups").fetchone()[0]
    assert kept >= 1
