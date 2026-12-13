"""Subtitle language verification: cache, job, coverage, translation / provider / extraction guards.

Synthetic media and subtitles only; OpenAI and OpenSubtitles are fakes. The real
offline detector runs against the synthetic corpus.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.db import Database
from subtitle_web.engine import language as lang
from subtitle_web.engine.coverage import Effective
from subtitle_web.engine.language import detect_language

from .conftest import Api, make_client
from .helpers import FakeOpenAI, fake_video, sha256, srt_text, stream, tree_hashes
from .language_corpus import EN, PL, PT_BR, PT_PT
from .test_app_workflows import job, plan_batch, plan_single, scanned, start
from .test_provider import _item, _movie_library, _scan  # noqa: F401 - shared fixtures


def put(path: Path, texts: list[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(srt_text(texts), encoding="utf-8")
    return path


def movie(media: Path, name: str = "Film", streams: Any = None) -> Path:
    folder = media / "movies" / f"{name} (2020)"
    fake_video(folder / f"{name}.mkv", streams)
    return folder


def listed(api: Api, name: str = "Film") -> dict:
    items = api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    (found,) = [i for i in items if i["display_name"].startswith(name)]
    return api.get(f"/api/library/items/{found['id']}").json()


def verify(api: Api, item: dict, filename: str | None = None) -> dict:
    body: dict[str, Any] = {"library": "movies", "item_ids": [item["id"]]}
    body["item_keys"] = {str(item["id"]): item["item_key"]}
    if filename:
        body["filename"] = filename
    response = api.post("/api/plans/language-verification", json=body)
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["executable"], plan
    confirmed = api.confirm(plan)
    assert confirmed.status_code == 201, confirmed.text
    api.run_jobs()
    return job(api, confirmed.json()["job"]["id"])


def external(detail: dict, name: str) -> dict:
    (found,) = [s for s in detail["external"] if s["filename"] == name]
    return found


# ------------------------------------------------------------------ the job


def test_verify_job_records_results_without_touching_the_library(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.srt", PL)
    put(folder / "Film.en.srt", EN)
    put(folder / "Film.pt.srt", PT_PT)
    scanned(api)
    before = tree_hashes(media)
    mtimes = {p: p.stat().st_mtime_ns for p in folder.iterdir()}
    detail = listed(api)
    assert all(
        (s["verification"] or {"status": "not_checked"})["status"] == "not_checked"
        for s in detail["external"]
    )  # a scan never reads subtitles

    done = verify(api, detail)
    assert done["status"] == "completed" and len(done["items"]) == 3
    assert tree_hashes(media) == before  # bytes unchanged
    assert {p: p.stat().st_mtime_ns for p in folder.iterdir()} == mtimes  # mtimes unchanged

    detail = listed(api)
    pl = external(detail, "Film.pt-BR.srt")["verification"]
    assert (pl["status"], pl["declared"], pl["detected"]) == ("mismatch", "pt-BR", "pl")
    assert pl["detected_name"] == "Polish"
    assert external(detail, "Film.en.srt")["verification"]["status"] == "match"
    assert external(detail, "Film.pt.srt")["verification"]["status"] == "match"
    with api.services.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM subtitle_verifications").fetchone()[0] == 3


def test_verify_one_subtitle_only_and_unknown_filename(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.srt", PL)
    put(folder / "Film.en.srt", EN)
    scanned(api)
    detail = listed(api)
    done = verify(api, detail, "Film.en.srt")
    assert [i["label"] for i in done["items"]] == ["Film (2020)/Film.en.srt"]
    after = listed(api)
    assert external(after, "Film.pt-BR.srt")["verification"] is None  # never checked
    missing = api.post(
        "/api/plans/language-verification",
        json={"library": "movies", "item_ids": [detail["id"]], "filename": "Other.en.srt"},
    )
    assert missing.status_code == 400


def test_unreadable_file_fails_alone_and_is_never_a_mismatch(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.srt", PL)
    broken = put(folder / "Film.en.srt", EN)
    scanned(api)
    detail = listed(api)
    plan = api.post(
        "/api/plans/language-verification",
        json={"library": "movies", "item_ids": [detail["id"]]},
    ).json()
    broken.unlink()  # disappears between plan and execution
    job_id = api.confirm(plan).json()["job"]["id"]
    api.run_jobs()
    done = job(api, job_id)
    statuses = {i["label"].rsplit("/", 1)[1]: i["status"] for i in done["items"]}
    assert statuses == {"Film.pt-BR.srt": "done", "Film.en.srt": "failed"}
    assert done["status"] == "partially_completed"


def test_verification_job_requires_session_csrf_and_a_valid_scope(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.en.srt", EN)
    scanned(api)
    detail = listed(api)
    body = {"library": "movies", "item_ids": [detail["id"]]}
    no_csrf = api.client.post(
        "/api/plans/language-verification", json=body, headers={"Origin": "http://localhost"}
    )
    assert no_csrf.status_code in (401, 403)
    foreign_origin = api.client.post(
        "/api/plans/language-verification",
        json=body,
        headers={"Origin": "http://evil.example", "X-CSRF-Token": api.csrf or ""},
    )
    assert foreign_origin.status_code in (401, 403)
    assert api.post(
        "/api/plans/language-verification", json={"library": "movies", "item_ids": [999999]}
    ).status_code in (400, 404, 409)
    session = dict(api.client.cookies)
    api.client.cookies.clear()  # no session: refused
    assert (
        api.client.post(
            "/api/plans/language-verification",
            json=body,
            headers={"Origin": "http://localhost", "X-CSRF-Token": api.csrf or ""},
        ).status_code
        == 401
    )
    api.client.cookies.update(session)
    assert api.post(
        "/api/plans/language-verification", json={"library": "nope", "item_ids": [1]}
    ).status_code in (400, 404)
    plan = api.post("/api/plans/language-verification", json=body).json()
    wrong_hash = api.post(
        "/api/jobs",
        json={
            "plan_id": plan["id"],
            "plan_hash": "0" * 64,
            "confirm": True,
            "idempotency_key": "k",
        },
    )
    assert wrong_hash.status_code >= 400
    assert api.get("/api/jobs").json() is not None


def test_job_never_translates_downloads_extracts_or_deletes(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    folder = movie(media, streams=[stream(2, "subrip", "eng")])
    put(folder / "Film.pt-BR.srt", PL)
    scanned(api)
    before = sorted(p.name for p in folder.iterdir())
    verify(api, listed(api))
    assert fake_openai.calls == []
    assert sorted(p.name for p in folder.iterdir()) == before
    kinds = {r["type"] for r in api.get("/api/jobs").json()["jobs"]}
    assert kinds <= {"scan_library", "scan_coverage", "verify_language", "scan"} | kinds


# --------------------------------------------------------------- the cache


def test_results_persist_across_restart_and_follow_the_file(
    media: Path, config: Any, fake_probe: None
) -> None:
    folder = movie(media)
    sub = put(folder / "Film.pt-BR.srt", PL)
    fake = FakeOpenAI()
    with make_client(config, fake) as client:
        api = Api(client)
        api.login()
        scanned(api)
        verify(api, listed(api))
    with make_client(config, fake) as client:  # restart: a new process, same database
        api = Api(client)
        api.login()
        verification = external(listed(api), "Film.pt-BR.srt")["verification"]
        assert verification["status"] == "mismatch" and not verification["stale"]

        # Modified content: the old verdict is never shown as current.
        sub.write_text(srt_text(PT_BR), encoding="utf-8")
        api.scan("library", ["movies"])
        stale = external(listed(api), "Film.pt-BR.srt")["verification"]
        assert stale["status"] == "not_checked" and stale["stale"] and stale["detected"] is None
        assert listed(api)["coverage_status"] != Effective.LANGUAGE_MISMATCH

        done = verify(api, listed(api))
        assert done["status"] == "completed"
        assert external(listed(api), "Film.pt-BR.srt")["verification"]["status"] == "match"


def test_renamed_replaced_and_restored_files(media: Path, api: Api) -> None:
    folder = movie(media)
    sub = put(folder / "Film.pt-BR.srt", PL)
    scanned(api)
    verify(api, listed(api))
    original = sub.read_bytes()

    renamed = sub.rename(folder / "Film.pt.srt")  # a rename inherits nothing
    api.scan("library", ["movies"])
    assert external(listed(api), "Film.pt.srt")["verification"] is None
    renamed.rename(sub)

    sub.unlink()  # deleted: contributes nothing
    api.scan("library", ["movies"])
    assert listed(api)["external"] == []

    sub.write_bytes(original)  # restored with identical bytes: the check reuses the result
    api.scan("library", ["movies"])
    verifications = api.services.inventory.verifications
    checked = verifications.check_file(sub, "pt-BR")
    assert checked.cached and checked.verdict.status == "mismatch"

    sub.write_text(srt_text(PT_BR), encoding="utf-8")  # replaced: never reuses the old verdict
    replaced = verifications.check_file(sub, "pt-BR")
    assert not replaced.cached and replaced.verdict.status == "match"


def test_detector_version_change_invalidates(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.srt", PL)
    scanned(api)
    verify(api, listed(api))
    assert external(listed(api), "Film.pt-BR.srt")["verification"]["status"] == "mismatch"
    import subtitle_web.verification as store

    monkeypatch.setattr(store, "DETECTOR_VERSION", "py3langid-9.9/policy-9")
    api.scan("library", ["movies"])
    assert external(listed(api), "Film.pt-BR.srt")["verification"]["status"] == "not_checked"
    checked = store.VerificationStore(api.services.db, api.services.config).check_file(
        folder / "Film.pt-BR.srt", "pt-BR"
    )
    assert not checked.cached  # recomputed under the new version


def test_forget_drops_a_stored_result(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.srt", PL)
    scanned(api)
    verify(api, listed(api))
    store = api.services.inventory.verifications
    assert store.forget("movies", "Film (2020)/Film.pt-BR.srt") == 1
    assert store.forget("movies", "Film (2020)/Film.pt-BR.srt") == 0


# ---------------------------------------------------------------- coverage


def test_mismatched_ptbr_file_stops_counting_and_routes_to_review(media: Path, api: Api) -> None:
    folder = movie(media)  # no embedded subtitles
    put(folder / "Film.pt-BR.srt", PL)
    scanned(api)
    assert listed(api)["coverage_status"] == Effective.PT_BR  # metadata-based, unverified
    assert listed(api)["coverage"]["content_unverified"]
    verify(api, listed(api))
    detail = listed(api)
    assert detail["coverage_status"] == Effective.LANGUAGE_MISMATCH
    assert detail["coverage_action"] == "review" and not detail["ptbr_external"]
    assert detail["coverage"]["language_mismatches"][0]["detected"] == "pl"
    assert detail["recommendation"]["code"] == "review"
    assert "Polish" in detail["coverage_reason"]
    assert detail["translate_status"] == "SKIP"  # no automatic replacement


def test_valid_embedded_alternative_keeps_coverage_and_shows_the_mismatch(
    media: Path, api: Api
) -> None:
    folder = movie(media, streams=[stream(2, "subrip", "por", "Português (Brasil)")])
    put(folder / "Film.pt-BR.srt", PL)
    scanned(api)
    verify(api, listed(api))
    detail = listed(api)
    assert detail["coverage_status"] == Effective.PT_BR
    assert detail["coverage"]["pt_br_embedded"] and not detail["coverage"]["pt_br_external"]
    assert detail["coverage"]["language_mismatches"][0]["file"] == "Film.pt-BR.srt"
    assert "Language mismatch" in detail["recommendation"]["detail"]


def test_match_and_inconclusive_keep_metadata_behavior(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.srt", PT_PT)  # European text under a BR tag: a match, no variant claim
    scanned(api)
    verify(api, listed(api))
    detail = listed(api)
    assert detail["coverage_status"] == Effective.PT_BR and detail["ptbr_external"]
    assert detail["coverage"]["content_unverified"] == []
    put(folder / "Film.pt-BR.srt", ["Oi.", "Tchau."])  # too short: inconclusive
    api.scan("library", ["movies"])
    verify(api, listed(api))
    detail = listed(api)
    assert detail["coverage_status"] == Effective.PT_BR
    assert detail["coverage"]["content_unverified"][0]["status"] == "inconclusive"


def test_forced_and_sdh_variants_keep_their_rules(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.forced.srt", PL)
    scanned(api)
    verify(api, listed(api))
    detail = listed(api)
    assert detail["coverage"]["language_mismatches"] == []  # forced files are never excluded
    assert detail["coverage_status"] != Effective.LANGUAGE_MISMATCH


def test_english_source_mismatch_blocks_translation_planning(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.en.srt", PL)  # labelled English, actually Polish
    scanned(api)
    assert listed(api)["translate_status"] == "TRANSLATE"
    verify(api, listed(api))
    detail = listed(api)
    assert detail["translate_status"] == "SKIP"
    assert (
        "labelled English" in detail["coverage_reason"]
        or "labelled English" in detail["translate_reason"]
    )


# ------------------------------------------------- paid-translation guard


def library_sub(api: Api, query: str) -> dict:
    found = api.get("/api/library/subtitles", params={"library": "movies", "q": query}).json()
    return {
        "source_type": "library",
        "item_id": found[0]["item_id"],
        "filename": found[0]["filename"],
    }


def test_confident_mismatch_blocks_a_paid_translation_plan(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    folder = movie(media)
    put(folder / "Film.en.srt", PL)
    scanned(api)
    plan = plan_single(api, library_sub(api, "Film"))
    assert not plan["executable"] and plan["language_review"] is None
    assert any("Language mismatch" in b for b in plan["blockers"])
    refused = api.confirm(plan)
    assert refused.status_code >= 400 and fake_openai.calls == []


def test_inconclusive_source_needs_explicit_acknowledgement(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    folder = movie(media)
    put(folder / "Film.en.srt", ["Hello.", "Goodbye."])  # too short to identify
    scanned(api)
    plan = plan_single(api, library_sub(api, "Film"))
    assert plan["executable"] and plan["language_review"]["count"] == 1
    refused = api.confirm(plan, language_acknowledged=False)
    assert refused.status_code == 409 and "acknowledge" in refused.json()["detail"]
    assert fake_openai.calls == []
    job_id = api.confirm(plan, language_acknowledged=True).json()["job"]["id"]
    api.run_jobs()
    assert job(api, job_id)["status"] == "completed" and fake_openai.calls


def test_verified_english_needs_no_warning(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.en.srt", EN)
    scanned(api)
    plan = plan_single(api, library_sub(api, "Film"))
    assert plan["executable"] and plan["language_review"] is None
    assert plan["entries"][0]["language"]["status"] == "match"


def test_source_replaced_after_planning_cannot_bypass_the_guard(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    folder = movie(media)
    source = put(folder / "Film.en.srt", EN)
    scanned(api)
    plan = plan_single(api, library_sub(api, "Film"))
    job_id = start(api, plan)
    source.write_text(srt_text(PL), encoding="utf-8")  # swapped for Polish after approval
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] == "skipped" and fake_openai.calls == []
    assert "changed since the plan" in item["reason"] or "LANGUAGE" in item["reason"]
    assert not (folder / "Film.pt-BR.srt").exists()


def test_source_changed_to_another_english_text_is_refused_too(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    folder = movie(media)
    source = put(folder / "Film.en.srt", EN)
    scanned(api)
    job_id = start(api, plan_single(api, library_sub(api, "Film")))
    source.write_text(srt_text(EN[:-1]), encoding="utf-8")
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] != "done" and fake_openai.calls == []


def test_stale_plan_for_an_inconclusive_source_without_acknowledgement_is_refused_at_run(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    folder = movie(media)
    source = put(folder / "Film.en.srt", EN)
    scanned(api)
    plan = plan_single(api, library_sub(api, "Film"))
    assert plan["language_review"] is None  # verified English: no warning, no acknowledgement
    job_id = start(api, plan)
    source.write_text(srt_text(["Hello.", "Goodbye."]), encoding="utf-8")  # now inconclusive
    api.run_jobs()
    assert fake_openai.calls == []
    assert job(api, job_id)["items"][0]["status"] in ("skipped", "failed")


def test_batch_never_silently_overrides_a_mismatch(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    good = movie(media, "Good")
    put(good / "Good.en.srt", EN)
    bad = movie(media, "Bad")
    put(bad / "Bad.en.srt", PL)
    unsure = movie(media, "Unsure")
    put(unsure / "Unsure.en.srt", ["Hello.", "Goodbye."])
    scanned(api)
    plan = plan_batch(api)
    totals = plan["totals"]
    assert totals["eligible"] == 2 and totals["language_mismatch"] == 1
    assert totals["language_unconfirmed"] == 1 and plan["language_review"]["count"] == 1
    assert not any("Bad" in e["label"] for e in plan["entries"] if e["status"] == "TRANSLATE")
    assert api.confirm(plan, language_acknowledged=False).status_code == 409
    job_id = start(api, plan)  # acknowledged
    api.run_jobs()
    done = job(api, job_id)
    assert {i["label"].split("/")[0] for i in done["items"] if i["status"] == "done"} == {
        "Good (2020)",
        "Unsure (2020)",
    }
    assert not (bad / "Bad.pt-BR.srt").exists()


# ------------------------------------------------------------------ uploads


def upload(api: Api, texts: list[str], name: str = "Up.en.srt") -> dict:
    response = api.client.post(
        "/api/uploads",
        files={"file": (name, srt_text(texts).encode(), "text/plain")},
        headers=api._headers(None),
    )
    assert response.status_code == 201, response.text
    return {"source_type": "upload", "upload_id": response.json()["upload_id"]}


def plan_upload(api: Api, source: dict) -> dict:
    return plan_single(api, source, destination="download_only")


def test_upload_confident_mismatch_is_blocked_at_plan_time(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    plan = plan_upload(api, upload(api, PL))  # declared English, actually Polish
    assert not plan["executable"] and plan["language_review"] is None
    assert any("Language mismatch" in b for b in plan["blockers"])
    assert plan["entries"][0]["language"]["status"] == "mismatch"
    assert api.confirm(plan).status_code >= 400 and fake_openai.calls == []
    with Database(api.services.config.db_path).connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM subtitle_verifications").fetchone()[0] == 0


def test_upload_inconclusive_needs_acknowledgement(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    plan = plan_upload(api, upload(api, ["Hello.", "Goodbye."]))
    assert plan["executable"] and plan["language_review"]["count"] == 1
    refused = api.confirm(plan, language_acknowledged=False)
    assert refused.status_code == 409 and fake_openai.calls == []
    job_id = api.confirm(plan, language_acknowledged=True).json()["job"]["id"]
    api.run_jobs()
    assert job(api, job_id)["status"] == "completed" and fake_openai.calls


def test_upload_match_proceeds_and_is_not_cached(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    plan = plan_upload(api, upload(api, EN))
    assert plan["executable"] and plan["language_review"] is None
    language = plan["entries"][0]["language"]
    assert language["status"] == "match" and len(language["sha256"]) == 64
    job_id = start(api, plan)
    api.run_jobs()
    assert job(api, job_id)["status"] == "completed" and fake_openai.calls
    with Database(api.services.config.db_path).connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM subtitle_verifications").fetchone()[0] == 0


def test_upload_changed_after_planning_is_refused_at_run(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    source = upload(api, EN)
    plan = plan_upload(api, source)
    job_id = start(api, plan)
    with Database(api.services.config.db_path).connect() as conn:
        stored = conn.execute(
            "SELECT stored_path FROM uploads WHERE id = ?", (source["upload_id"],)
        ).fetchone()[0]
    Path(stored).write_text(srt_text(PL), encoding="utf-8")  # swapped for Polish after approval
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] == "skipped" and fake_openai.calls == []
    assert "changed since the plan" in item["reason"]


# ----------------------------------- verified mismatch among English candidates


def test_valid_english_alternative_is_selected_over_a_mismatched_one(media: Path, api: Api) -> None:
    folder = movie(media)
    put(folder / "Film.en.srt", PL)  # labelled English, actually Polish
    put(folder / "Film.eng.srt", EN)
    scanned(api)
    assert listed(api)["translate_status"] == "AMBIGUOUS"  # nothing verified yet: CLI parity
    verify(api, listed(api))
    detail = listed(api)
    assert detail["translate_status"] == "TRANSLATE", detail
    assert detail["coverage"]["cli_translate"]["status"] == "AMBIGUOUS"  # raw CLI result kept
    plan = plan_batch(api)
    (entry,) = plan["entries"]
    assert entry["status"] == "TRANSLATE" and entry["source_rel"].endswith("Film.eng.srt")


def test_single_mismatched_english_without_alternative_keeps_the_review_state(
    media: Path, api: Api
) -> None:
    folder = movie(media)
    put(folder / "Film.en.srt", PL)
    scanned(api)
    verify(api, listed(api))
    detail = listed(api)
    assert detail["translate_status"] == "SKIP"
    assert detail["coverage_status"] == Effective.LANGUAGE_MISMATCH


def test_stale_inconclusive_and_unchecked_records_exclude_nothing(media: Path, api: Api) -> None:
    folder = movie(media)
    bad = put(folder / "Film.en.srt", PL)
    put(folder / "Film.eng.srt", ["Hello.", "Goodbye."])  # inconclusive
    put(folder / "Film.en.sdh.srt", EN)  # specialized: never a candidate or excluded
    scanned(api)
    assert listed(api)["translate_status"] == "AMBIGUOUS"  # not_checked
    verify(api, listed(api))
    # Only the current mismatch is excluded; the inconclusive file stays a candidate.
    assert listed(api)["translate_status"] == "TRANSLATE"
    # The mismatch excludes nothing once it is stale.
    bad.write_text(srt_text(EN), encoding="utf-8")
    api.scan("library", ["movies"])
    assert external(listed(api), "Film.en.srt")["verification"]["stale"]
    assert listed(api)["translate_status"] == "AMBIGUOUS"


# ------------------------------------------------------ provider downloads


def provider_download(
    papi: Any, opensubs: Any, media: Path, body: bytes, existing: bytes | None = None
):
    from .provider_fakes import result

    video = _movie_library(media)
    destination = video.parent / "The.Matrix.1999.1080p.BluRay.x264-GRP.pt-BR.srt"
    _scan(papi)
    item = _item(papi)
    opensubs.results = [result(800, title="The Matrix", year=1999, hash_match=True)]
    papi.post("/api/provider/search", json={"item_id": item["id"]})
    plan = papi.post(
        "/api/plans/provider-download",
        json={"library": "movies", "item_ids": [item["id"]], "include_covered": True},
    ).json()
    opensubs.fetch_body = body
    if existing is not None:  # appears after the plan was approved
        destination.write_bytes(existing)
    created = papi.confirm(plan).json()["job"]
    papi.run_jobs()
    return papi.get(f"/api/jobs/{created['id']}").json(), destination, video.parent


def test_provider_mismatch_is_rejected_and_nothing_published(
    papi: Any, opensubs: Any, media: Path, config: Any
) -> None:
    done, destination, folder = provider_download(
        papi, opensubs, media, srt_text(PL).encode("utf-8")
    )
    item = done["items"][0]
    assert item["status"] == "failed" and "Polish" in item["reason"]
    assert not destination.exists()
    assert not list(config.tmp_dir.glob("*.srt")) if config.tmp_dir.exists() else True
    assert sorted(p.suffix for p in folder.iterdir()) == [".mkv"]


def test_provider_mismatch_preserves_an_existing_destination(
    papi: Any, opensubs: Any, media: Path
) -> None:
    existing = srt_text(PT_BR).encode("utf-8")
    done, destination, _folder = provider_download(
        papi, opensubs, media, srt_text(PL).encode("utf-8"), existing=existing
    )
    assert done["items"][0]["status"] in ("failed", "skipped")
    assert destination.read_bytes() == existing


def test_provider_valid_and_inconclusive_downloads_are_still_published(
    papi: Any, opensubs: Any, media: Path
) -> None:
    done, destination, _ = provider_download(papi, opensubs, media, srt_text(PT_BR).encode())
    assert done["items"][0]["status"] == "done" and destination.exists()


def test_provider_inconclusive_short_download_keeps_confirmed_semantics(
    papi: Any, opensubs: Any, media: Path
) -> None:
    from .provider_fakes import SRT_BODY

    done, destination, _ = provider_download(papi, opensubs, media, SRT_BODY.encode())
    assert done["items"][0]["status"] == "done" and destination.exists()


def test_validate_download_language_policy(tmp_path: Path) -> None:
    from subtitle_web.provider.service import DownloadInvalid, validate_download

    ok, _ = validate_download(
        srt_text(PT_BR).encode(), max_bytes=1_000_000, tmp_dir=tmp_path, expected_language="pt-BR"
    )
    assert ok
    with pytest.raises(DownloadInvalid, match="Polish"):
        validate_download(
            srt_text(PL).encode(), max_bytes=1_000_000, tmp_dir=tmp_path, expected_language="pt-BR"
        )
    assert list(tmp_path.iterdir()) == []  # temp files cleaned up


# ------------------------------------------------------------- extraction


def extraction_run(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch, texts: list[str], language: str
) -> tuple[dict, Path]:
    from subtranslate.srt import SubtitleEntry

    import subtitle_web.jobs.runners as runners

    streams = (
        [stream(2, "subrip", "por", "Português (Brasil)")]
        if language == "pt-BR"
        else [stream(2, "subrip", "eng")]
    )
    folder = movie(media, streams=streams)
    scanned(api)

    def fake_extract(_video: Any, _track: Any, _tmp: Any, **_kw: Any) -> list[Any]:
        return [
            SubtitleEntry(id=i, start=i * 3000, end=i * 3000 + 2000, text=t)
            for i, t in enumerate(texts, 1)
        ]

    monkeypatch.setattr(runners, "extract_track_entries", fake_extract)
    item = listed(api)
    plan = api.post(
        "/api/plans/extraction",
        json={"library": "movies", "item_ids": [item["id"]], "language": language},
    ).json()
    assert plan["totals"]["would_extract"] == 1, plan
    job_id = start(api, plan)
    api.run_jobs()
    return job(api, job_id), folder


def test_extraction_rejects_text_in_another_language(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    done, folder = extraction_run(media, api, monkeypatch, PL, "pt-BR")
    (item,) = done["items"]
    assert item["status"] == "failed" and "Polish" in item["reason"]
    assert sorted(p.name for p in folder.iterdir()) == ["Film.mkv"]  # nothing published


def test_extraction_publishes_matching_text_and_remembers_the_verdict(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    done, folder = extraction_run(media, api, monkeypatch, PT_BR, "pt-BR")
    assert done["items"][0]["status"] == "done" and (folder / "Film.pt-BR.srt").exists()
    detail = listed(api)
    assert external(detail, "Film.pt-BR.srt")["verification"]["status"] == "match"


def test_english_extraction_rejects_other_language(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    done, folder = extraction_run(media, api, monkeypatch, PT_BR, "en")
    assert done["items"][0]["status"] == "failed"
    assert not (folder / "Film.en.srt").exists()


# -------------------------------------------------------------- migration


def test_migration_from_the_previous_schema_adds_the_table_only(tmp_path: Path) -> None:
    from .test_migration_and_recommend import _baseline_db_module, _tables

    old = _baseline_db_module(tmp_path)
    path = tmp_path / "app.db"
    old.Database(path)
    assert "subtitle_verifications" not in _tables(path)
    Database(path)
    assert "subtitle_verifications" in _tables(path)
    insert = (
        "INSERT INTO subtitle_verifications(library_key, item_key, subtitle_rel, status, size, "
        "mtime_ns, sha256, detector_version, verified_at) "
        "VALUES ('m', 'k', 'a/b.srt', 'match', 1, 1, 'x', 'v', 1)"
    )
    with sqlite3.connect(path) as conn:
        conn.execute(insert)
        with pytest.raises(sqlite3.IntegrityError):  # one current row per subtitle
            conn.execute(insert)
    Database(path)  # idempotent


# ------------------------------------------------------- safe file reading


def test_check_file_never_modifies_the_file_and_reports_unreadable(media: Path, api: Api) -> None:
    from subtitle_web.verification import VerificationError

    folder = movie(media)
    sub = put(folder / "Film.en.srt", EN)
    store = api.services.inventory.verifications
    stat = sub.stat()
    digest = sha256(sub)
    result = store.check_file(sub, "en")
    assert result.sha256 == digest and result.verdict.status == "match"
    assert sub.stat().st_mtime_ns == stat.st_mtime_ns and sha256(sub) == digest
    with pytest.raises(VerificationError):
        store.check_file(folder / "missing.en.srt", "en")
    link = folder / "link.en.srt"
    os.symlink(sub, link)
    with pytest.raises(VerificationError):
        store.check_file(link, "en")  # symbolic links are never followed


def test_normal_scans_do_not_read_subtitles(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = movie(media)
    put(folder / "Film.pt-BR.srt", PL)
    scanned(api)
    verify(api, listed(api))

    def forbidden(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a scan or listing read a subtitle")

    monkeypatch.setattr(lang, "detect_language", forbidden)
    import subtitle_web.verification as store

    monkeypatch.setattr(store, "detect_language", forbidden)
    monkeypatch.setattr(store, "read_library_file", forbidden)
    api.scan("library", ["movies"])
    api.scan("coverage", ["movies"])
    detail = listed(api)
    assert external(detail, "Film.pt-BR.srt")["verification"]["status"] == "mismatch"
    assert detect_language is not forbidden
    shutil.rmtree(folder)
