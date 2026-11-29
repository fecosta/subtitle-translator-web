"""Regression tests for the findings of the consolidated review (stage 10).

Each test reproduces a confirmed defect on disposable fixtures with a fake
OpenAI client; none of them touches the NAS or makes a real request.
"""

from __future__ import annotations

import math
import os
import shutil
import threading
import time
from pathlib import Path, PosixPath
from typing import Any

import pytest
import subtranslate.coverage as cli_coverage

import subtitle_web.jobs.runners as runners
from subtitle_web.auth import LoginRateLimiter
from subtitle_web.engine import library as web_library
from subtitle_web.engine.output import publish_to_library
from subtitle_web.engine.pricing import calculate_cost
from subtitle_web.paths import PathRejected
from subtitle_web.storage import StorageMonitor

from .conftest import Api, make_client, with_config
from .helpers import (
    REAL_WEB_PROBE,
    FakeOpenAI,
    fake_video,
    have_ffmpeg,
    make_real_video,
    rate_limit_error,
)
from .library_fixtures import build_movies, build_tv
from .test_app_workflows import (
    MODEL,
    REAL_PROBE,
    SimulatedCrash,
    job,
    library_source,
    plan_batch,
    plan_single,
    scanned,
    start,
    subtitle,
)


@pytest.fixture
def library(media: Path) -> Path:
    build_movies(media / "movies")
    build_tv(media / "tv")
    return media


def ceiling(usd: float) -> float:
    """The API keeps four decimals; round up so the plan stays executable."""
    return math.ceil(usd * 10_000) / 10_000


def non_skipped(result: dict) -> list[str]:
    return sorted(i["status"] for i in result["items"] if i["status"] != "skipped")


# ------------------------------------------------- 1. symlinks swapped in late


def test_directory_swapped_for_symlink_after_planning_is_not_followed(
    media: Path, api: Api
) -> None:
    season = media / "tv" / "Show" / "Season 1"
    fake_video(season / "Show S01E01.mkv")
    (season / "Show S01E01.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nHello.\n", encoding="utf-8"
    )
    api.scan("library", ["tv"])
    plan = plan_batch(api, "tv")
    assert plan["totals"]["eligible"] == 1
    job_id = start(api, plan)

    outside = media / "downloads" / "Show"
    shutil.copytree(media / "tv" / "Show", outside)
    shutil.rmtree(media / "tv" / "Show")
    os.symlink(outside, media / "tv" / "Show")
    api.run_jobs()

    result = job(api, job_id)
    item = result["items"][0]
    assert item["status"] == "skipped" and "rejected" in item["reason"]
    assert not list(outside.rglob("*.pt-BR.srt"))
    assert not list(media.rglob("*.stweb-*"))


@pytest.mark.parametrize("replacement", ["symlink", "directory"])
def test_destination_directory_swapped_during_publish_is_refused(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    folder = media / "movies" / "Film (2020)"
    folder.mkdir()
    elsewhere = media / "elsewhere"
    storage, journal = api.services.storage, api.services.journal
    original = StorageMonitor.verify_destination_dir

    def swap_then_verify(self: StorageMonitor, destination: Path, dir_fd: int) -> None:
        folder.rename(elsewhere)
        if replacement == "symlink":
            os.symlink(elsewhere, folder)
        else:
            folder.mkdir()
        original(self, destination, dir_fd)

    monkeypatch.setattr(StorageMonitor, "verify_destination_dir", swap_then_verify)
    data = b"1\n00:00:01,000 --> 00:00:02,000\nOla.\n"
    with pytest.raises(PathRejected):
        publish_to_library(
            data, folder / "Film.pt-BR.srt", storage=storage, journal=journal, job_id=None
        )
    assert not list(media.rglob("*.srt"))
    assert not list(media.rglob(".*.stweb-*"))  # the temp file was removed too


# ------------------------------------------------- 2. overlapping storage checks


class SlowPath(PosixPath):
    def read_text(self, *args: Any, **kwargs: Any) -> str:
        time.sleep(0.05)  # a CIFS round trip
        return super().read_text(*args, **kwargs)


def test_overlapping_storage_checks_do_not_report_the_nas_down(config: Any) -> None:
    monitor = StorageMonitor(with_config(config, mountinfo_path=SlowPath(config.mountinfo_path)))
    results: list[Any] = []

    def check() -> None:
        results.append(monitor.check(force=True))

    threads = [threading.Thread(target=check) for _ in range(4)]
    for thread in threads:
        thread.start()
        time.sleep(0.01)
    for thread in threads:
        thread.join()
    assert [r.state for r in results] == ["ok"] * 4
    monitor.require_ok()  # the worker's own check still runs and passes


# ------------------------------------------------- 3. ceiling and resumed files


def test_paused_file_resumes_under_a_ceiling(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    source = library_source(subtitle(api, "English Only"))
    estimate = plan_single(api, source, batch_size=2)["totals"]["est_cost_usd"]
    # Make real usage match the estimate (5 batches), so the ceiling is never hit.
    per_token = calculate_cost(MODEL, 1_000_000, 0) / 1_000_000
    fake_openai.usage = (int(estimate / 5 / per_token), 0)
    budget = ceiling(estimate * 1.3)
    plan = plan_single(api, source, batch_size=2, budget_usd=budget)
    assert plan["executable"], plan
    job_id = start(api, plan)
    fake_openai.hook = lambda n, _kw: n == 2 and api.post(f"/api/jobs/{job_id}/pause")
    api.run_jobs()
    assert job(api, job_id)["status"] == "paused"
    spent = api.services.store.spent_for_budget(job_id)
    assert spent + estimate > budget  # the old whole-file check would refuse to resume

    fake_openai.hook = None
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "completed", result
    assert len(fake_openai.calls) == 5  # nothing repeated
    assert api.services.store.spent_for_budget(job_id) <= budget


# ------------------------------------------------- 4. responses without usage


def test_responses_without_usage_count_and_stop_a_ceilinged_batch(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    create = fake_openai.chat.completions.create

    def without_usage(**kwargs: Any) -> Any:
        response = create(**kwargs)
        response.usage = None
        return response

    fake_openai.chat.completions.create = without_usage
    scanned(api)
    job_id = start(api, plan_batch(api, budget_usd=1.0))
    api.run_jobs()
    result = job(api, job_id)
    assert non_skipped(result) == ["budget_exceeded", "budget_exceeded", "done"]
    reasons = {i["reason"] for i in result["items"] if i["status"] == "budget_exceeded"}
    assert reasons == {"Cannot verify budget: runtime cost unknown"}
    assert result["status"] == "partially_completed"
    assert api.services.store.spent_for_budget(job_id) > 0  # counted at the estimate


# ------------------------------------------------- 5. startup temp cleanup


def test_startup_cleanup_spares_temp_files_of_the_new_process(config: Any) -> None:
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    stale = config.tmp_dir / "out-stale.srt"
    stale.write_text("x")
    with make_client(config, FakeOpenAI()) as client:
        services = client.app.state.services
        assert not stale.exists()  # private tmp is emptied before the worker starts
        journal = services.journal
        old = config.data_dir / ".old.srt.stweb-000000000001.tmp"
        new = config.data_dir / ".new.srt.stweb-000000000002.tmp"
        for path in (old, new):
            path.write_text("partial")
            journal.add(path, None)
        cutoff = time.time()
        time.sleep(0.01)
        newer = config.data_dir / ".newer.srt.stweb-000000000003.tmp"
        newer.write_text("in use")
        journal.add(newer, None)
        removed = journal.cleanup(allowed=lambda _p: True, created_before=cutoff)
        assert sorted(Path(p).name for p in removed) == sorted([old.name, new.name])
        assert newer.exists()


# ------------------------------------------------- 6. SDK-level retries


def test_rate_limit_is_retried_inside_the_meter(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    fake_openai.script = [rate_limit_error()]
    job_id = start(api, plan_single(api, library_source(subtitle(api, "English Only"))))
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "completed", result
    assert len(fake_openai.calls) == 4  # 3 batches + 1 SDK-level retry
    assert result["requests"] == 4  # both attempts of the retried batch were metered
    events = [e["message"] for e in api.get(f"/api/jobs/{job_id}").json()["events"]]
    assert not [m for m in events if "transient OpenAI error" in m]  # not the CLI loop


def test_pause_cuts_a_retry_backoff_short(library: Path, api: Api, fake_openai: FakeOpenAI) -> None:
    scanned(api)
    fake_openai.script = [rate_limit_error()]
    job_id = start(api, plan_single(api, library_source(subtitle(api, "English Only"))))
    fake_openai.hook = lambda n, _kw: n == 1 and api.post(f"/api/jobs/{job_id}/pause")
    api.run_jobs()
    assert job(api, job_id)["status"] == "paused"
    assert len(fake_openai.calls) == 1  # no retry after the pause
    fake_openai.hook = None
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    assert job(api, job_id)["status"] == "completed"


# ------------------------------------------------- 7. login limiter atomicity


def test_concurrent_attempts_cannot_exceed_the_login_limit() -> None:
    limiter = LoginRateLimiter(per_client=5, global_limit=30)
    barrier = threading.Barrier(20)
    granted: list[float | None] = []

    def attempt() -> None:
        barrier.wait()
        granted.append(limiter.acquire("203.0.113.9")[1])

    threads = [threading.Thread(target=attempt) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(stamp is not None for stamp in granted) == 5


def test_successful_logins_do_not_use_up_the_global_limit() -> None:
    limiter = LoginRateLimiter(per_client=5, global_limit=30)
    for _ in range(40):
        wait, stamp = limiter.acquire("192.0.2.20")
        assert wait == 0 and stamp is not None
        limiter.release("192.0.2.20", stamp)


# ------------------------------------------------- 8. item statuses


def test_failed_job_leaves_no_item_running(
    library: Path, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanned(api)

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(runners, "serialize_and_validate", broken)
    job_id = start(api, plan_single(api, library_source(subtitle(api, "English Only"))))
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "failed"
    assert [i["status"] for i in result["items"]] == ["failed"]


@pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe needed")
def test_extraction_interrupted_after_publish_is_reconciled(
    media: Path, config: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_coverage, "probe_video_subtitles", REAL_PROBE)
    monkeypatch.setattr(web_library, "probe_subtitle_streams", REAL_WEB_PROBE)
    video = media / "movies" / "Real (2019)" / "Real.mkv"
    make_real_video(video, [{"texts": ["Hello.", "Goodbye."], "lang": "eng"}], tmp_path / "w")
    real_publish = runners.publish_to_library

    def publish_then_die(*args: Any, **kwargs: Any) -> str:
        real_publish(*args, **kwargs)
        raise SimulatedCrash

    with make_client(config, FakeOpenAI()) as client:
        api = Api(client)
        api.login()
        scanned(api)
        item = api.get("/api/library/items", params={"library": "movies"}).json()["items"][0]
        plan = api.post(
            "/api/plans/extraction", json={"library": "movies", "item_ids": [item["id"]]}
        )
        job_id = start(api, plan.json())
        with monkeypatch.context() as patch, pytest.raises(SimulatedCrash):
            patch.setattr(runners, "publish_to_library", publish_then_die)
            api.run_jobs()

    output = video.with_name("Real.en.srt")
    published = output.read_bytes()
    with make_client(config, FakeOpenAI()) as client:
        api = Api(client)
        api.login()
        assert job(api, job_id)["status"] == "interrupted"
        assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
        api.run_jobs()
        result = job(api, job_id)
        assert result["status"] == "completed", result
        assert result["items"][0]["status"] == "done", result["items"][0]["reason"]
        assert result["items"][0]["reason"].startswith("Recovered")
        assert output.read_bytes() == published


def test_file_stopped_by_the_ceiling_continues_under_a_new_plan(
    library: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    scanned(api)
    source = library_source(subtitle(api, "English Only"))
    estimate = plan_single(api, source, batch_size=2)["totals"]["est_cost_usd"]
    per_token = calculate_cost(MODEL, 1_000_000, 0) / 1_000_000
    normal = (int(estimate / 5 / per_token), 0)  # usage matches the estimate
    fake_openai.usage = normal
    # Twice the real cost per request: the ceiling stops the file part-way.
    fake_openai.hook = lambda n, _kw: (
        n == 2 and setattr(fake_openai, "usage", (int(estimate / per_token), 0))
    )
    first = start(api, plan_single(api, source, batch_size=2, budget_usd=ceiling(estimate)))
    api.run_jobs()
    stopped = job(api, first)
    assert stopped["status"] == "failed" and non_skipped(stopped) == ["budget_exceeded"]
    calls_before = len(fake_openai.calls)
    assert 0 < calls_before < 5

    fake_openai.hook, fake_openai.usage = None, normal
    second = start(api, plan_single(api, source, batch_size=2, budget_usd=ceiling(estimate * 3)))
    api.run_jobs()
    assert job(api, second)["status"] == "completed"
    assert len(fake_openai.calls) == 5  # the checkpoint was reused: no batch paid twice
    output = library / "movies" / "English Only (2003)" / "English Only.pt-BR.srt"
    assert output.read_text(encoding="utf-8").count("[pt-BR]") == 10
