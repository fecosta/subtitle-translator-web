"""Advanced Speech Verification (v1.4.1) through the API: jobs, evidence and policy.

The analysis is real (FFsubsync on the synthetic clip), the audio samples are
cut by the real extraction, and the real speech worker runs on a temporary
spool; only the recognizer is a stand-in that "hears" the clip's known
dialogue (``speech_fakes.py``). A part with other timing is modelled by
moving what it hears in one sample.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.config import SpeechConfig

from . import speech_fakes
from .conftest import Api, make_client
from .sync_fixtures import make_video, srt_bytes
from .test_autosync_api import AUDIO, NTSC, analyze, apply, item_id
from .test_autosync_localized_api import confirm, set_localized

pytestmark = pytest.mark.ffmpeg

EN_TARGET = "Clip.2020.en.srt"
PT_TARGET = "Clip.2020.pt-BR.srt"
EN_REFERENCE = "Clip.2020.eng.srt"  # a second English file (PT-BR scenario)


@pytest.fixture(scope="module")
def clip_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_video(tmp_path_factory.mktemp("clip") / "Clip.2020.mkv")


@pytest.fixture
def movie(media: Path, clip_video: Path) -> Path:
    folder = media / "movies" / "Clip (2020)"
    folder.mkdir(parents=True)
    os.link(clip_video, folder / "Clip.2020.mkv")
    # An English subtitle 3.2 s early: the analysis proposes +3.2 s.
    (folder / EN_TARGET).write_bytes(srt_bytes(offset=-3.2))
    return folder


@pytest.fixture
def speech(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    spool, fake, stop = speech_fakes.install(monkeypatch, tmp_path)
    yield spool, fake
    stop()


@pytest.fixture
def sapi(config: Any, fake_openai: Any, fake_probe: None, speech: Any):
    spool, _fake = speech
    enabled = replace(config, speech=SpeechConfig(enabled=True, spool_dir=spool))
    with make_client(enabled, fake_openai) as client:
        wrapper = Api(client)
        assert wrapper.login().status_code == 200
        yield wrapper


def verify(api: Any, analysis_id: str, *, reference: str | None = None, key: str | None = None):
    body: dict[str, Any] = {"idempotency_key": key or os.urandom(8).hex()}
    if reference is not None:
        body["reference"] = reference
    return api.post(f"/api/sync/analyses/{analysis_id}/speech-verification", json=body)


def run_verification(api: Any, analysis_id: str, **kwargs: Any) -> tuple[dict, dict]:
    started = verify(api, analysis_id, **kwargs)
    assert started.status_code == 201, started.text
    job = started.json()["job"]
    assert job["type"] == "sync_verify" and job["category"] == "local_processing"
    api.run_jobs()
    done = api.get(f"/api/jobs/{job['id']}").json()
    view = api.get(f"/api/sync/analyses/{analysis_id}").json()
    return done, view


def test_disabled_by_default(api: Any, movie: Path) -> None:
    status = api.get("/api/sync/status").json()["speech"]
    assert status["enabled"] is False and status["state"] == "not_configured"
    analysis = analyze(api, item_id(api), AUDIO, filename=EN_TARGET)
    assert analysis["outcome"] == "candidate"
    assert analysis["speech"]["result"] == "not_evaluated"
    assert analysis["speech"]["availability"]["enabled"] is False
    refused = verify(api, analysis["analysis_id"])
    assert refused.status_code == 400 and "not enabled" in refused.json()["detail"]
    # Nothing else changes: the v1.4.0 behaviour is intact.
    assert analysis["applicable"] and analysis["batch_eligible"]


def test_supported_result_changes_no_permission(sapi: Any, movie: Path, speech: Any) -> None:
    _spool, fake = speech
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    assert analysis["outcome"] == "candidate"
    before = {
        k: analysis[k] for k in ("applicable", "batch_eligible", "individual_review", "review")
    }
    eligibility = analysis["speech"]["eligibility"]
    assert eligibility["eligible"] and eligibility["scenario"] == "direct"
    assert analysis["speech"]["availability"]["available"]
    target = movie / EN_TARGET
    original = target.read_bytes()

    done, view = run_verification(sapi, analysis["analysis_id"])
    assert done["status"] == "completed", done
    assert done["title"].startswith("Advanced speech verification")
    speech_view = view["speech"]
    assert speech_view["result"] == "supported", speech_view
    latest = speech_view["latest"]
    counts = latest["counts"]
    assert counts["windows"] == len(fake.samples) >= 4
    assert counts["usable"] >= 4 and counts["matches"] >= 6
    assert all(w["state"] == "consistent" for w in latest["windows"] if w["usable"])
    # Bounded evidence: a few lines per sample, never a transcript.
    assert all(len(g["lines"]) <= 6 for g in latest["evidence"])
    assert latest["model"].endswith(speech_fakes.worker_mod.MODEL_SHA256)
    # Samples are 30 s cuts of the selected stream, not the whole film.
    assert all(d == 30_000 for _s, d in fake.samples)
    # A supportive result grants nothing: same tier, same batch eligibility.
    assert {k: view[k] for k in before} == before
    assert target.read_bytes() == original
    # The same inputs are not verified twice.
    again = verify(sapi, analysis["analysis_id"])
    assert again.status_code == 400 and "already verified" in again.json()["detail"]


def test_supported_result_never_removes_individual_review(sapi: Any, movie: Path) -> None:
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    set_localized(sapi, analysis["analysis_id"], "ambiguous")
    _done, view = run_verification(sapi, analysis["analysis_id"])
    assert view["speech"]["result"] == "supported"
    assert view["review"]["tier"] == "individual"
    assert view["individual_review"] and not view["batch_eligible"]
    plan, _ = apply(sapi, analysis["analysis_id"])
    assert confirm(sapi, plan).status_code != 201  # still needs the acknowledgment


def test_localized_mismatch_stays_blocked_whatever_speech_says(sapi: Any, movie: Path) -> None:
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    set_localized(sapi, analysis["analysis_id"], "mismatch")
    _done, view = run_verification(sapi, analysis["analysis_id"])
    assert view["speech"]["result"] == "supported"
    assert view["review"]["tier"] == "blocked" and not view["applicable"]


def test_mismatch_blocks_replacement_and_persists(sapi: Any, movie: Path, speech: Any) -> None:
    _spool, fake = speech
    fake.shift_ms = {2: 3000}  # the third sample hears the dialogue 3 s later
    target = movie / EN_TARGET
    original = target.read_bytes()
    iid = item_id(sapi)
    analysis = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    plan_before, _ = apply(sapi, analysis["analysis_id"])
    assert plan_before["executable"]

    done, view = run_verification(sapi, analysis["analysis_id"])
    assert done["status"] == "completed"
    assert view["speech"]["result"] == "mismatch" and view["speech"]["blocks"]
    assert view["status"] == "blocked"
    assert not view["applicable"] and not view["batch_eligible"]
    assert view["review"]["tier"] == "blocked" and view["review"]["speech_blocked"]
    windows = view["speech"]["latest"]["windows"]
    assert windows[2]["state"] == "mismatch" and windows[2]["deviation_s"] > 1.5
    # Preview and download stay.
    assert view["has_candidate"]
    download = sapi.get(f"/api/sync/analyses/{analysis['analysis_id']}/download")
    assert download.status_code == 200
    # A plan made before the verification can no longer be confirmed.
    assert confirm(sapi, plan_before).status_code != 201
    plan, _ = apply(sapi, analysis["analysis_id"])
    assert not plan["executable"]

    # Analyzing the same subtitle and video again cannot reopen it.
    fake.shift_ms = {}
    again = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    assert again["status"] == "blocked" and not again["applicable"]
    assert again["speech"]["result"] == "mismatch" and again["speech"]["inherited"]
    assert verify(sapi, again["analysis_id"]).status_code == 400
    # The record survives discarding the analysis and an application restart.
    assert (
        sapi.client.delete(
            f"/api/sync/analyses/{analysis['analysis_id']}", headers=sapi._headers(None)
        ).status_code
        == 200
    )
    assert sapi.services.speech.recover_after_restart() == 0
    third = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    assert third["status"] == "blocked"
    assert target.read_bytes() == original

    # A genuinely fresh analysis: the subtitle file itself changed.
    target.write_bytes(srt_bytes(offset=-2.0))
    fresh = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    assert fresh["status"] == "finished" and fresh["speech"]["result"] == "not_evaluated"
    assert fresh["applicable"]


def test_failed_and_cancelled_attempts_change_nothing(sapi: Any, movie: Path, speech: Any) -> None:
    _spool, fake = speech
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    fake.fail = True
    done, view = run_verification(sapi, analysis["analysis_id"])
    assert done["items"][0]["status"] == "failed"
    assert view["speech"]["result"] == "not_evaluated"
    assert view["speech"]["last_attempt"]["status"] == "failed"
    assert view["applicable"] and view["batch_eligible"]

    # Cancelled while the worker is transcribing.
    fake.fail = False
    fake.sleep = 30
    started = verify(sapi, analysis["analysis_id"]).json()["job"]
    spool = speech[0]

    def cancel_when_claimed() -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            work = spool / "work"
            if work.exists() and any(work.iterdir()):
                sapi.services.store.request_control(started["id"], "cancel")
                return
            time.sleep(0.05)

    canceller = threading.Thread(target=cancel_when_claimed)
    canceller.start()
    began = time.monotonic()
    sapi.run_jobs()
    canceller.join()
    assert time.monotonic() - began < 25  # the 30 s recognition was killed
    job = sapi.get(f"/api/jobs/{started['id']}").json()
    assert job["status"] == "cancelled"
    view = sapi.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["speech"]["last_attempt"]["status"] == "cancelled"
    assert view["speech"]["result"] == "not_evaluated" and view["applicable"]
    assert not any((spool / "work").iterdir()) and not any((spool / "queue").iterdir())


def test_one_verification_at_a_time_and_never_beside_an_apply(sapi: Any, movie: Path) -> None:
    iid = item_id(sapi)
    first = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    key = os.urandom(8).hex()
    queued = verify(sapi, first["analysis_id"], key=key)
    assert queued.status_code == 201
    # The same request again is the same job.
    same = verify(sapi, first["analysis_id"], key=key)
    assert same.status_code == 200 and same.json()["job"]["id"] == queued.json()["job"]["id"]
    other = verify(sapi, first["analysis_id"])
    assert other.status_code == 409 and "queued or running" in other.json()["detail"]
    # An apply plan for that result cannot be confirmed while it is queued.
    plan, _ = apply(sapi, first["analysis_id"])
    refused = confirm(sapi, plan)
    assert refused.status_code == 409 and "speech verification" in refused.json()["detail"]
    sapi.run_jobs()
    # And a verification cannot start while an apply job for the result is unfinished.
    second = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    plan, _ = apply(sapi, second["analysis_id"])
    assert confirm(sapi, plan).status_code == 201
    blocked = verify(sapi, second["analysis_id"])
    assert blocked.status_code == 409 and "apply job" in blocked.json()["detail"]


def test_rejected_and_reference_results_are_not_offered(sapi: Any, movie: Path) -> None:
    (movie / EN_REFERENCE).write_bytes(srt_bytes())
    iid = item_id(sapi)
    ref = analyze(sapi, iid, {"type": "external", "filename": EN_REFERENCE}, filename=EN_TARGET)
    assert "speech" not in ref or ref["speech"]["eligibility"] is None
    assert verify(sapi, ref["analysis_id"]).status_code == 400
    analysis = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    with sapi.services.db.transaction() as conn:
        conn.execute(
            "UPDATE sync_analyses SET outcome = 'low_quality' WHERE analysis_id = ?",
            (analysis["analysis_id"],),
        )
    view = sapi.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert not view["speech"]["eligibility"]["eligible"]
    assert verify(sapi, analysis["analysis_id"]).status_code == 400


def test_non_english_or_untagged_audio_is_unsupported(sapi: Any, movie: Path) -> None:
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    for language, phrase in (("por", "English audio only"), (None, "not recorded")):
        with sapi.services.db.transaction() as conn:
            row = conn.execute(
                "SELECT reference_json FROM sync_analyses WHERE analysis_id = ?",
                (analysis["analysis_id"],),
            ).fetchone()
            ref = json.loads(row[0])
            ref["stream"]["language"] = language
            conn.execute(
                "UPDATE sync_analyses SET reference_json = ? WHERE analysis_id = ?",
                (json.dumps(ref), analysis["analysis_id"]),
            )
        view = sapi.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
        eligibility = view["speech"]["eligibility"]
        assert eligibility["state"] == "unsupported" and phrase in eligibility["reason"]
        assert verify(sapi, analysis["analysis_id"]).status_code == 400


def test_older_analysis_needs_a_fresh_one(sapi: Any, movie: Path) -> None:
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    with sapi.services.db.transaction() as conn:
        row = conn.execute(
            "SELECT result_json FROM sync_analyses WHERE analysis_id = ?",
            (analysis["analysis_id"],),
        ).fetchone()
        result = json.loads(row[0])
        assert result["speech_profile"]["rate"] == 100
        result.pop("speech_profile")
        conn.execute(
            "UPDATE sync_analyses SET result_json = ? WHERE analysis_id = ?",
            (json.dumps(result), analysis["analysis_id"]),
        )
    view = sapi.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert "before Advanced Speech Verification" in view["speech"]["eligibility"]["reason"]
    assert "speech_profile" not in json.dumps(view)


# ------------------------------------------------------------------ PT-BR


@pytest.fixture
def ptbr_movie(media: Path, clip_video: Path) -> Path:
    """A PT-BR subtitle for a 25 fps release, 3.2 s early, and its English source."""
    folder = media / "movies" / "Clip (2020)"
    folder.mkdir(parents=True)
    os.link(clip_video, folder / "Clip.2020.mkv")
    (folder / PT_TARGET).write_bytes(srt_bytes(scale=25 / NTSC, offset=-3.2, crlf=True))
    # The English file the PT-BR one was translated from: the same (wrong) timing.
    (folder / "Clip.2020.en.srt").write_bytes(srt_bytes(scale=25 / NTSC, offset=-3.2))
    # An English file with its own, different cues (another release).
    entries = [e for n, e in enumerate(speech_fakes.dialogue()) if n % 4]
    (folder / EN_REFERENCE).write_bytes(srt_bytes(entries))
    return folder


def test_ptbr_through_an_english_reference_with_the_same_timing(
    sapi: Any, ptbr_movie: Path
) -> None:
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=PT_TARGET)
    assert analysis["outcome"] == "candidate"
    eligibility = analysis["speech"]["eligibility"]
    assert eligibility["scenario"] == "indirect" and eligibility["eligible"]
    refs = {r["filename"]: r for r in eligibility["references"]}
    assert refs["Clip.2020.en.srt"]["eligible"]
    assert refs["Clip.2020.en.srt"]["relation"]["kind"] == "same_as_original"
    assert not refs[EN_REFERENCE]["eligible"]
    assert "cues" in refs[EN_REFERENCE]["reason"]
    assert eligibility["default_reference"] == "Clip.2020.en.srt"
    # Only a related reference can be chosen.
    assert verify(sapi, analysis["analysis_id"], reference=EN_REFERENCE).status_code == 400
    _done, view = run_verification(sapi, analysis["analysis_id"], reference="Clip.2020.en.srt")
    assert view["speech"]["result"] == "supported"
    latest = view["speech"]["latest"]
    assert latest["scenario"] == "indirect"
    assert latest["reference"]["filename"] == "Clip.2020.en.srt"
    assert latest["reference"]["relation"]["max_start_diff_ms"] <= 20
    # When the reference changes afterwards, the result no longer describes the inputs.
    ref_path = ptbr_movie / "Clip.2020.en.srt"
    ref_path.write_bytes(ref_path.read_bytes().replace(b"Where were you", b"Where are you"))
    view = sapi.get(f"/api/sync/analyses/{analysis['analysis_id']}").json()
    assert view["speech"]["result"] == "not_evaluated" and view["speech"]["stale_reason"]


def test_ptbr_without_a_related_reference_is_not_verified(sapi: Any, ptbr_movie: Path) -> None:
    (ptbr_movie / "Clip.2020.en.srt").unlink()
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=PT_TARGET)
    eligibility = analysis["speech"]["eligibility"]
    assert eligibility["state"] == "needs_reference" and not eligibility["eligible"]
    assert verify(sapi, analysis["analysis_id"], reference=EN_REFERENCE).status_code == 400


def test_prepare_rollback_leaves_nothing_v140_would_apply(
    sapi: Any, movie: Path, speech: Any
) -> None:
    """v1.4.0 ignores speech verification: before a rollback, blocked results and
    results with a recorded mismatch are discarded; the record itself is kept."""
    from subtitle_web.rollback import RollbackRefused, prepare_rollback

    _spool, fake = speech
    config, db = sapi.services.config, sapi.services.db
    target = movie / EN_TARGET
    original = target.read_bytes()
    iid = item_id(sapi)
    fake.shift_ms = {2: 3000}
    blocked = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    plan_before, _ = apply(sapi, blocked["analysis_id"])
    _done, view = run_verification(sapi, blocked["analysis_id"])
    assert view["status"] == "blocked"
    fake.shift_ms = {}
    # A result v1.4.0 made during an earlier rollback: finished, same candidate.
    older = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE sync_analyses SET status = 'finished' WHERE analysis_id = ?",
            (older["analysis_id"],),
        )
    assert not sapi.get(f"/api/sync/analyses/{older['analysis_id']}").json()["applicable"]
    copies = [
        config.sync_dir / sapi.services.sync.get_row(a)["candidate_name"]
        for a in (blocked["analysis_id"], older["analysis_id"])
    ]
    assert all(c.exists() for c in copies)
    # Another subtitle with a consistent result is kept.
    target.write_bytes(srt_bytes(offset=-2.0))
    kept = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    set_localized(sapi, kept["analysis_id"], "consistent")
    # It refuses while a speech verification is unfinished.
    assert verify(sapi, kept["analysis_id"]).status_code == 201
    with pytest.raises(RollbackRefused, match="speech verifications"):
        prepare_rollback(db, config.sync_dir)
    sapi.run_jobs()

    summary = prepare_rollback(db, config.sync_dir)
    assert summary["discarded"] == {"speech_mismatch": 2}
    assert summary["discarded_ids"] == sorted([blocked["analysis_id"], older["analysis_id"]])
    for analysis_id in (blocked["analysis_id"], older["analysis_id"]):
        assert sapi.get(f"/api/sync/analyses/{analysis_id}").json()["status"] == "discarded"
    assert not any(c.exists() for c in copies)
    assert sapi.get(f"/api/sync/analyses/{kept['analysis_id']}").json()["status"] == "finished"
    assert confirm(sapi, plan_before).status_code != 201
    assert prepare_rollback(db, config.sync_dir) == {
        "discarded": {},
        "discarded_ids": [],
        "plans_expired": 0,
    }
    with db.connect() as conn:
        records = conn.execute(
            "SELECT COUNT(*) FROM speech_verifications WHERE result = 'mismatch'"
        ).fetchone()[0]
    assert records == 1
    # Rolling forward again: the same subtitle, video and correction stay blocked.
    target.write_bytes(original)
    again = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    assert again["status"] == "blocked" and again["speech"]["inherited"]


def test_touching_or_renaming_files_does_not_reopen_a_mismatch(
    sapi: Any, movie: Path, speech: Any
) -> None:
    _spool, fake = speech
    fake.shift_ms = {2: 3000}
    iid = item_id(sapi)
    analysis = analyze(sapi, iid, AUDIO, filename=EN_TARGET)
    _done, view = run_verification(sapi, analysis["analysis_id"])
    assert view["status"] == "blocked"
    fake.shift_ms = {}
    video = next(movie.glob("*.mkv"))
    stat = video.stat()
    os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**10))
    sapi.scan("library")
    again = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    assert again["status"] == "blocked" and not again["applicable"]
    # The same content under another name is the same synchronized version.
    renamed = movie / EN_TARGET.replace(".en.srt", ".eng.srt")
    renamed.write_bytes((movie / EN_TARGET).read_bytes())
    (movie / EN_TARGET).unlink()
    sapi.scan("library")
    moved = analyze(sapi, item_id(sapi), AUDIO, filename=renamed.name)
    assert moved["status"] == "blocked" and not moved["applicable"]


def test_a_resumed_verification_never_runs_beside_an_apply(sapi: Any, movie: Path) -> None:
    analysis = analyze(sapi, item_id(sapi), AUDIO, filename=EN_TARGET)
    queued = verify(sapi, analysis["analysis_id"])
    assert queued.status_code == 201
    job_id = queued.json()["job"]["id"]
    with sapi.services.db.transaction() as conn:
        conn.execute("UPDATE jobs SET status = 'failed' WHERE id = ?", (job_id,))
    plan, _ = apply(sapi, analysis["analysis_id"])
    assert confirm(sapi, plan).status_code == 201
    # Retried from the Jobs page while the apply job waits: it refuses to run.
    with sapi.services.db.transaction() as conn:
        conn.execute("UPDATE jobs SET status = 'pending' WHERE id = ?", (job_id,))
    sapi.run_jobs()
    done = sapi.get(f"/api/jobs/{job_id}").json()
    assert done["items"][0]["status"] == "failed"
    assert "apply job" in done["items"][0]["reason"]
