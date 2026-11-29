"""Application workflows through the HTTP API: discovery, plans, jobs and recovery.

Every test runs on disposable fixtures with a fake OpenAI client; jobs run
synchronously through ``Api.run_jobs``.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
import subtranslate.coverage as cli_coverage

import subtitle_web.jobs.runners as runners
from subtitle_web.db import Database
from subtitle_web.engine import library as web_library

from .conftest import Api, make_client
from .helpers import (
    REAL_WEB_PROBE,
    FakeOpenAI,
    have_ffmpeg,
    make_real_video,
    sha256,
    srt_text,
    tree_hashes,
    write_srt,
)
from .library_fixtures import build_movies, build_tv

MODEL = "gpt-4.1-mini"
REAL_PROBE = cli_coverage.probe_video_subtitles  # captured before fixtures patch it


class SimulatedCrash(BaseException):
    """Stands in for the process dying (not an Exception, so nothing handles it)."""


@pytest.fixture
def library(media: Path) -> Path:
    build_movies(media / "movies")
    build_tv(media / "tv")
    return media


# ---------------------------------------------------------------- helpers


def items(api: Api, library: str = "movies", **params: Any) -> dict[str, dict]:
    response = api.get(
        "/api/library/items", params={"library": library, "page_size": 200, **params}
    )
    assert response.status_code == 200, response.text
    return {item["rel_path"]: item for item in response.json()["items"]}


def subtitle(api: Api, query: str, library: str = "movies") -> dict:
    found = api.get("/api/library/subtitles", params={"library": library, "q": query}).json()
    assert found, f"no subtitle matching {query!r}"
    return found[0]


def plan_single(api: Api, source: dict, **overrides: Any) -> dict:
    body = {
        "model": MODEL,
        "source_lang": "en",
        "target_lang": "pt-BR",
        "batch_size": 4,
        "destination": "alongside",
        **source,
        **overrides,
    }
    response = api.post("/api/plans/translation", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def library_source(sub: dict) -> dict:
    return {"source_type": "library", "item_id": sub["item_id"], "filename": sub["filename"]}


def plan_batch(api: Api, library: str = "movies", **overrides: Any) -> dict:
    body = {"library": library, "all_matching": {}, "model": MODEL, "batch_size": 4, **overrides}
    response = api.post("/api/plans/batch-translation", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def start(api: Api, plan: dict) -> int:
    response = api.confirm(plan)
    assert response.status_code == 201, response.text
    return response.json()["job"]["id"]


def job(api: Api, job_id: int) -> dict:
    response = api.get(f"/api/jobs/{job_id}")
    assert response.status_code == 200, response.text
    return response.json()


def scanned(api: Api) -> None:
    assert api.scan("library", ["movies", "tv"])["status"] == "completed"
    api.scan("coverage", ["movies", "tv"])


# ---------------------------------------------------------------- discovery


def test_scan_discovers_movies_and_tv_with_cli_categories(library: Path, api: Api) -> None:
    scanned(api)
    movies = items(api)
    assert len(movies) == 16  # 15 folders, one of them with two videos
    expected = {
        "Brazil (2001)/Brazil": ("HAS_PT_BR", "SKIP"),
        "Generic (2002)/Generic": ("HAS_GENERIC_PT", "SKIP"),
        "English Only (2003)/English Only": ("HAS_EN_ONLY", "TRANSLATE"),
        "Unlabeled (2004)/Unlabeled": ("HAS_UNLABELED", "SKIP"),
        "Forced Only (2005)/Forced Only": ("HAS_SPECIALIZED_ONLY", "SKIP"),
        "Nothing (2006)/Nothing": ("NO_EXTERNAL_SUBS", "SKIP"),
        "Variant PT (2009)/Variant PT": ("HAS_EN_ONLY", "TRANSLATE"),
        "Mp4 (2012)/Mp4": ("HAS_EN_ONLY", "TRANSLATE"),
        "Two English (2008)/Two English": ("HAS_EN_ONLY", "AMBIGUOUS"),
    }
    for rel, (category, decision) in expected.items():
        assert (movies[rel]["category"], movies[rel]["translate_status"]) == (category, decision)

    tv = items(api, "tv")
    episodes = {(i["show_name"], i["episode_code"]): i for i in tv.values()}
    assert episodes[("Parks and Recreation", "S05E01")]["category"] == "HAS_PT_BR"
    assert episodes[("Parks and Recreation", "S05E02")]["translate_status"] == "TRANSLATE"
    assert episodes[("Parks and Recreation", "S05E03")]["category"] == "HAS_SPECIALIZED_ONLY"
    assert episodes[("Parks and Recreation", "S05E04")]["category"] == "NO_EXTERNAL_SUBS"
    assert episodes[("Toast of London", "S01E01")]["translate_status"] == "TRANSLATE"
    special = episodes[("Toast of London", None)]
    assert special["season"] == 0 and special["category"] == "NO_EXTERNAL_SUBS"  # Specials
    shows = api.get("/api/library/shows", params={"library": "tv"}).json()
    assert {s["show_name"] for s in shows} == {"Parks and Recreation", "Toast of London"}


def test_ambiguous_association_and_multiple_videos(library: Path, api: Api) -> None:
    scanned(api)
    movies = items(api)
    pair = [movies["Ambiguous (2015)/Ambiguous"], movies["Ambiguous (2015)/Ambiguous.eng"]]
    assert all(i["category"] == "AMBIGUOUS" and i["ambiguous"] for i in pair)
    assert all(i["translate_status"] == "AMBIGUOUS" for i in pair)
    detail = api.get(f"/api/library/items/{pair[0]['id']}").json()
    assert detail["ambiguous"] and "Ambiguous.eng.pt-BR.srt" in " ".join(detail["ambiguous"])
    plan = plan_batch(api)
    assert plan["totals"]["ambiguous"] == 3  # both Ambiguous videos + Two English


def test_external_inventory_marks_specialized_variants(library: Path, api: Api) -> None:
    scanned(api)
    movies = items(api)
    forced = api.get(f"/api/library/items/{movies['Forced Only (2005)/Forced Only']['id']}").json()
    (sub,) = forced["external"]
    assert sub["filename"] == "Forced Only.en.forced.srt"
    assert sub["is_specialized_variant"] and "forced" in sub["attributes"]
    # A forced PT-BR subtitle is not full coverage, so the English source still qualifies.
    variant = movies["Variant PT (2009)/Variant PT"]
    assert variant["translate_status"] == "TRANSLATE"
    assert "pt-BR.forced" in variant["external_tags"]


def test_ffprobe_failure_is_reported_not_fatal(library: Path, api: Api) -> None:
    api.scan("library", ["movies"])
    result = api.scan("coverage", ["movies"])
    assert result["status"] in ("completed", "partially_completed")
    broken = items(api)["Probe Error (2011)/Probe Error"]
    assert broken["probe_status"] == "error"
    detail = api.get(f"/api/library/items/{broken['id']}").json()
    assert "corrupt" in detail["probe_error"]
    assert items(api, probe_error="true").keys() == {"Probe Error (2011)/Probe Error"}
    healthy = items(api)["English Only (2003)/English Only"]
    assert healthy["probe_status"] == "ok" and healthy["embedded_count"] == 1


def test_export_matches_listing(library: Path, api: Api) -> None:
    scanned(api)
    csv_text = api.get("/api/library/export", params={"library": "movies", "format": "csv"}).text
    assert len(csv_text.strip().splitlines()) == 1 + 16
    data = api.get("/api/library/export", params={"library": "tv", "format": "json"}).json()
    assert len(data["items"]) == len(items(api, "tv"))


# ---------------------------------------------------------------- extraction


@pytest.mark.ffmpeg
@pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe not installed")
def test_real_ffmpeg_extraction(
    media: Path, api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_coverage, "probe_video_subtitles", REAL_PROBE)
    monkeypatch.setattr(web_library, "probe_subtitle_streams", REAL_WEB_PROBE)
    video = media / "movies" / "Real (2019)" / "Real.mkv"
    make_real_video(
        video,
        [
            {"texts": ["Forced sign."], "lang": "eng", "forced": True},
            {"texts": ["Hello, world.", "This is extracted.", "Goodbye."], "lang": "eng"},
            {"texts": ["Olá."], "lang": "por"},
        ],
        tmp_path / "work",
    )
    before = sha256(video)
    scanned(api)
    item = items(api)["Real (2019)/Real"]
    assert item["extract_status"] == "ELIGIBLE" and item["eligible_tracks"] == 1
    plan = api.post("/api/plans/extraction", json={"library": "movies", "item_ids": [item["id"]]})
    assert plan.status_code == 201, plan.text
    job_id = start(api, plan.json())
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "completed", result
    output = video.with_name("Real.en.srt")
    text = output.read_text(encoding="utf-8")
    assert "Hello, world." in text and "Goodbye." in text and "Forced sign." not in text
    assert sha256(video) == before
    assert items(api)["Real (2019)/Real"]["category"] == "HAS_EN_ONLY"  # inventory refreshed


# ---------------------------------------------------------------- translation


def test_dry_run_plans_call_nothing_and_write_nothing(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    before = tree_hashes(library)
    single = plan_single(api, library_source(subtitle(api, "English Only")))
    batch = plan_batch(api)
    assert single["totals"]["batches"] == 3 and single["totals"]["est_cost_usd"] > 0
    assert single["entries"][0]["output_name"] == "English Only.pt-BR.srt"
    assert batch["totals"]["eligible"] == 3
    assert fake_openai.calls == []
    assert tree_hashes(library) == before
    assert api.get("/api/jobs").json()["total"] == 2  # only the two scans


def test_single_translation_alongside_preserves_every_source(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    before = tree_hashes(library)
    progress: list[int] = []
    plan = plan_single(api, library_source(subtitle(api, "English Only")))
    job_id = start(api, plan)
    fake_openai.hook = lambda _n, _kw: progress.append(job(api, job_id)["batches_done"])
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "completed"
    (item,) = result["items"]
    assert item["validation"]["passed"] and item["downloadable"]
    assert progress == sorted(progress) and result["batches_done"] == 3
    assert result["input_tokens"] == 3 * 120 and result["cost_usd"] > 0

    after = tree_hashes(library)
    new = set(after) - set(before)
    assert new == {"movies/English Only (2003)/English Only.pt-BR.srt"}
    assert {k: after[k] for k in before} == before  # videos and subtitles untouched
    output = library / "movies" / "English Only (2003)" / "English Only.pt-BR.srt"
    assert "[pt-BR] Hello there." in output.read_text(encoding="utf-8")
    download = api.get(f"/api/jobs/{job_id}/items/{item['id']}/download")
    assert download.status_code == 200 and download.content == output.read_bytes()
    refreshed = items(api)["English Only (2003)/English Only"]
    assert refreshed["category"] == "HAS_PT_BR" and refreshed["translate_status"] == "SKIP"


def test_uploaded_srt_download_only(library: Path, api: Api) -> None:
    before = tree_hashes(library)
    response = api.client.post(
        "/api/uploads",
        files={"file": ("My Show.en.srt", srt_text(["One.", "Two."]).encode(), "text/plain")},
        headers=api._headers(None),
    )
    assert response.status_code == 201, response.text
    upload = response.json()
    assert upload["entries"] == 2
    plan = plan_single(
        api,
        {"source_type": "upload", "upload_id": upload["upload_id"]},
        destination="download_only",
        target_lang="es",
    )
    job_id = start(api, plan)
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] == "done" and item["output_name"] == "My Show.es.srt"
    body = api.get(f"/api/jobs/{job_id}/items/{item['id']}/download").text
    assert "[es] One." in body and "[es] Two." in body
    assert tree_hashes(library) == before  # nothing written to the media library


def test_batch_translation_of_all_matching_items(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    plan = plan_batch(api, library="tv")
    assert plan["totals"]["eligible"] == 2
    job_id = start(api, plan)
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "completed"
    assert result["processed_items"] == result["total_items"] == 2
    done = sorted(i["output_name"] for i in result["items"] if i["status"] == "done")
    assert done == [
        "Parks.and.Recreation.S05E02.720p.pt-BR.srt",
        "Toast of London - 1x01 - Addiction.pt-BR.srt",
    ]
    assert result["item_counts"]["skipped"] == len(result["items"]) - 2
    assert len(fake_openai.calls) == 2 * 3


# ---------------------------------------------------------------- duplicates


def test_confirmation_is_idempotent_and_plans_are_single_use(library: Path, api: Api) -> None:
    scanned(api)
    plan = plan_single(api, library_source(subtitle(api, "English Only")))
    key = uuid.uuid4().hex
    first = api.confirm(plan, key)
    again = api.confirm(plan, key)
    other_key = api.confirm(plan)
    assert first.status_code == 201
    assert again.status_code == 200 and again.json()["created"] is False
    assert other_key.status_code == 200 and other_key.json()["created"] is False
    ids = {r.json()["job"]["id"] for r in (first, again, other_key)}
    assert len(ids) == 1
    other_plan = plan_single(api, library_source(subtitle(api, "Mp4")))
    reused = api.confirm(other_plan, key)
    assert reused.status_code == 422  # same key, different request


def test_overlapping_destinations_are_rejected(library: Path, api: Api) -> None:
    scanned(api)
    single = plan_single(api, library_source(subtitle(api, "English Only")))
    batch = plan_batch(api)
    start(api, single)
    conflict = api.confirm(batch)
    assert conflict.status_code == 409
    assert "English Only.pt-BR.srt" in conflict.json()["detail"]
    api.run_jobs()
    # Once the first job finished its reservation is released.
    retry = plan_batch(api)
    assert retry["totals"]["eligible"] == 2
    assert api.confirm(retry).status_code == 201


# ---------------------------------------------------------------- control


def test_pause_then_resume_continues_from_checkpoint(
    library: Path, api: Api, fake_openai: FakeOpenAI, config: Any
) -> None:
    scanned(api)
    plan = plan_single(api, library_source(subtitle(api, "English Only")), batch_size=2)
    job_id = start(api, plan)
    fake_openai.hook = lambda n, _kw: n == 2 and api.post(f"/api/jobs/{job_id}/pause")
    api.run_jobs()
    paused = job(api, job_id)
    assert paused["status"] == "paused" and paused["control"] is None
    assert "resume" in paused["actions"]
    assert list(config.checkpoint_dir.glob("*")), "checkpoint must survive a pause"
    output = library / "movies" / "English Only (2003)" / "English Only.pt-BR.srt"
    assert not output.exists()

    fake_openai.hook = None
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    done = job(api, job_id)
    assert done["status"] == "completed" and done["attempt"] == 2
    assert len(fake_openai.calls) == 5  # 10 entries / 2 per batch, nothing repeated
    assert output.read_text(encoding="utf-8").count("[pt-BR]") == 10


def test_cancel_stops_job_and_releases_destination(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    sub = subtitle(api, "English Only")
    job_id = start(api, plan_single(api, library_source(sub)))
    fake_openai.hook = lambda n, _kw: n == 1 and api.post(f"/api/jobs/{job_id}/cancel")
    api.run_jobs()
    assert job(api, job_id)["status"] == "cancelled"
    assert not (library / "movies" / "English Only (2003)" / "English Only.pt-BR.srt").exists()
    fake_openai.hook = None
    assert api.confirm(plan_single(api, library_source(sub))).status_code == 201


def test_partial_failure_then_retry_only_failed_items(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    write_srt(library / "movies" / "Mp4 (2012)" / "Mp4.EN.srt", ["FAILME one.", "FAILME two."])
    failing = {"on": True}

    def action(payload: dict) -> list[str]:
        targets = [s for s in payload["subtitles"] if s["translate"]]
        if failing["on"] and any("FAILME" in s["text"] for s in targets):
            return []  # wrong entry count, whatever the batch size
        return [f"[pt-BR] {s['text']}" for s in targets]

    fake_openai.script = [action] * 200
    scanned(api)
    job_id = start(api, plan_batch(api))
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "partially_completed"
    statuses = {i["label"].split("/")[0]: i["status"] for i in result["items"]}
    assert statuses["Mp4 (2012)"] == "failed"
    assert statuses["English Only (2003)"] == statuses["Variant PT (2009)"] == "done"
    assert "retry" in result["actions"]

    failing["on"] = False
    assert api.post(f"/api/jobs/{job_id}/retry", json={}).status_code == 200
    api.run_jobs()
    retried = job(api, job_id)
    assert retried["status"] == "completed"
    assert (library / "movies" / "Mp4 (2012)" / "Mp4.pt-BR.srt").exists()


def test_plan_over_ceiling_is_blocked(library: Path, api: Api) -> None:
    scanned(api)
    plan = plan_batch(api, budget_usd=0.0001)
    assert not plan["executable"] and "exceeds ceiling" in plan["blockers"][0]
    refused = api.confirm(plan)
    assert refused.status_code == 409 and "not executable" in refused.json()["detail"]


def test_budget_guard_stops_when_actual_usage_runs_over_estimate(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    plan = plan_batch(api, budget_usd=0.0012)
    assert plan["executable"] and plan["totals"]["est_cost_usd"] <= 0.0012
    # Real usage (3 requests x 120 in / 80 out = $0.000528 per file) is above the
    # CLI estimate, so the third file no longer fits the remaining budget.
    job_id = start(api, plan)
    api.run_jobs()
    result = job(api, job_id)
    assert len(fake_openai.calls) == 6
    assert result["cost_usd"] <= 0.0012
    statuses = sorted(i["status"] for i in result["items"] if i["status"] != "skipped")
    assert statuses == ["budget_exceeded", "done", "done"]
    assert result["status"] == "partially_completed"
    assert "budget" in (result["error"] or "")
    refused = api.post(f"/api/jobs/{job_id}/retry", json={})
    assert refused.status_code == 409  # a new plan with a higher ceiling is required


# ---------------------------------------------------------------- stale plans


def test_source_changed_after_planning_is_not_translated(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    plan = plan_single(api, library_source(subtitle(api, "English Only")))
    write_srt(library / "movies" / "English Only (2003)" / "English Only.en.srt", ["Changed."])
    job_id = start(api, plan)
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] in ("skipped", "failed")
    assert "changed" in item["reason"].lower()
    assert fake_openai.calls == []
    assert not (library / "movies" / "English Only (2003)" / "English Only.pt-BR.srt").exists()


def test_expired_or_tampered_plans_are_refused(library: Path, api: Api, config: Any) -> None:
    scanned(api)
    plan = plan_single(api, library_source(subtitle(api, "English Only")))
    tampered = dict(plan, plan_hash="0" * 64)
    assert api.confirm(tampered).status_code == 422
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE plans SET expires_at = ? WHERE id = ?", (time.time() - 1, plan["id"]))
    expired = api.confirm(plan)
    assert expired.status_code == 409 and "expired" in expired.json()["detail"].lower()


# ---------------------------------------------------------------- restart recovery


def test_crash_during_paid_request_requires_ack_then_resumes_from_checkpoint(
    library: Path, config: Any, tmp_path: Path, fake_probe: None
) -> None:
    snapshot = tmp_path / "at-crash.db"

    def crash_on_second_request(n: int, _kw: dict) -> None:
        if n == 2:
            # The on-disk state at the instant the process dies mid-request.
            Database(config.db_path).backup_to(snapshot)
            raise SimulatedCrash

    first = FakeOpenAI(hook=crash_on_second_request)
    with make_client(config, first) as client:
        api = Api(client)
        api.login()
        scanned(api)
        job_id = start(api, plan_single(api, library_source(subtitle(api, "English Only"))))
        with pytest.raises(SimulatedCrash):
            api.run_jobs()

    for suffix in ("", "-wal", "-shm"):
        Path(f"{config.db_path}{suffix}").unlink(missing_ok=True)
    snapshot.rename(config.db_path)

    second = FakeOpenAI()
    with make_client(config, second) as client:
        api = Api(client)
        api.login()
        interrupted = job(api, job_id)
        assert interrupted["status"] == "interrupted"
        assert interrupted["needs_uncertain_ack"] and interrupted["uncertain_requests"] == 1
        assert api.run_jobs() == 0, "interrupted paid jobs never resume by themselves"
        refused = api.post(f"/api/jobs/{job_id}/resume", json={})
        assert refused.status_code == 409 and "billed" in refused.json()["detail"]
        accepted = api.post(f"/api/jobs/{job_id}/resume", json={"acknowledge_uncertain": True})
        assert accepted.status_code == 200, accepted.text
        api.run_jobs()
        done = job(api, job_id)
        assert done["status"] == "completed"
        assert len(second.calls) == 2  # batch 1 came from the checkpoint
        assert any("acknowledged" in e["message"] for e in done["events"])


def test_crash_after_publish_is_reconciled_without_new_requests(
    library: Path, config: Any, fake_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(_path: Any) -> None:
        raise SimulatedCrash

    with make_client(config, FakeOpenAI()) as client:
        api = Api(client)
        api.login()
        scanned(api)
        job_id = start(api, plan_single(api, library_source(subtitle(api, "English Only"))))
        with monkeypatch.context() as patch, pytest.raises(SimulatedCrash):
            patch.setattr(runners, "remove_checkpoint", crash)  # dies right after publishing
            api.run_jobs()

    output = library / "movies" / "English Only (2003)" / "English Only.pt-BR.srt"
    published = output.read_bytes()
    second = FakeOpenAI()
    with make_client(config, second) as client:
        api = Api(client)
        api.login()
        assert job(api, job_id)["status"] == "interrupted"
        assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
        api.run_jobs()
        result = job(api, job_id)
        assert result["status"] == "completed", result
        assert second.calls == []
        assert output.read_bytes() == published
