"""Coverage, translation planning and extraction planning parity with the CLI."""

from __future__ import annotations

from pathlib import Path

from subtranslate.coverage import CoverageStatus, coverage_result_to_dict, scan_coverage
from subtranslate.extract import ExtractionStatus, extract_embedded
from subtranslate.scanner import ScanStatus, scan_library

from subtitle_web.engine.translation import make_settings

from .library_fixtures import build_movies, build_tv


def _web_items(api, library: str) -> dict[str, dict]:
    result = api.get("/api/library/items", params={"library": library, "page_size": 200}).json()
    return {
        item["rel_path"]: api.get(f"/api/library/items/{item['id']}").json()
        for item in result["items"]
    }


def test_coverage_categories_match_cli(api, media: Path):
    movies = media / "movies"
    build_movies(movies)
    job = api.scan(kind="coverage", libraries=["movies"])
    assert job["status"] == "completed", job

    cli = coverage_result_to_dict(scan_coverage(movies), movies)
    web = _web_items(api, "movies")
    assert len(web) == cli["movies_discovered"]
    for movie in cli["movies"]:
        key = (
            f"{movie['path']}/{movie['movie_name']}"
            if movie["path"] != "."
            else movie["movie_name"]
        )
        item = web[key]
        assert item["category"] == movie["category"], key
        assert sorted(s["filename"] for s in item["external"]) == sorted(
            s["filename"] for s in movie["subtitles"]
        ), key
        assert item["ambiguous"] == movie["ambiguous_reasons"], key
        assert (item["probe_error"] is not None) == (movie["probe_error"] is not None), key
        # Web-only additions (raw dispositions, normalized metadata, eligibility
        # flags) are additive; every CLI field must match exactly.
        web_only = (
            "eligible",
            "selected",
            "ineligible_reason",
            "disposition",
            "normalized",
            "ptbr_eligible",
            "ptbr_selected",
        )
        web_tracks = [
            {k: v for k, v in t.items() if k not in web_only} for t in (item["embedded"] or [])
        ]
        assert web_tracks == movie["embedded_subtitles"], key

    summary = api.get("/api/libraries").json()[0]["summary"]
    assert summary["categories"] == cli["summary"]


def test_every_category_is_represented(api, media: Path):
    build_movies(media / "movies")
    api.scan(kind="coverage", libraries=["movies"])
    categories = {i["category"] for i in _web_items(api, "movies").values()}
    assert categories == {
        CoverageStatus.HAS_PT_BR,
        CoverageStatus.HAS_GENERIC_PT,
        CoverageStatus.HAS_EN_ONLY,
        CoverageStatus.HAS_UNLABELED,
        CoverageStatus.HAS_SPECIALIZED_ONLY,
        CoverageStatus.NO_EXTERNAL_SUBS,
        CoverageStatus.AMBIGUOUS,
    }


def test_tv_episodes_are_individual_items(api, media: Path):
    tv = media / "tv"
    build_tv(tv)
    api.scan(kind="coverage", libraries=["tv"])
    web = _web_items(api, "tv")
    parks = {k: v for k, v in web.items() if k.startswith("Parks and Recreation")}
    assert len(parks) == 4  # four episodes in one season directory, never grouped
    e1 = parks["Parks and Recreation/Season 05/Parks.and.Recreation.S05E01.720p"]
    assert e1["category"] == CoverageStatus.HAS_PT_BR
    assert (e1["show_name"], e1["season"], e1["episode"], e1["episode_code"]) == (
        "Parks and Recreation",
        5,
        1,
        "S05E01",
    )
    e2 = parks["Parks and Recreation/Season 05/Parks.and.Recreation.S05E02.720p"]
    assert e2["category"] == CoverageStatus.HAS_EN_ONLY
    assert [s["filename"] for s in e2["external"]] == ["Parks.and.Recreation.S05E02.720p.en.srt"]
    e3 = parks["Parks and Recreation/Season 05/Parks.and.Recreation.S05E03.720p"]
    assert e3["category"] == CoverageStatus.HAS_SPECIALIZED_ONLY
    e4 = parks["Parks and Recreation/Season 05/Parks.and.Recreation.S05E04.720p"]
    assert e4["category"] == CoverageStatus.NO_EXTERNAL_SUBS
    toast = web["Toast of London/Season 1/Toast of London - 1x01 - Addiction"]
    assert (toast["season"], toast["episode"]) == (1, 1)
    special = web["Toast of London/Specials/Toast Special"]
    assert special["season"] == 0 and special["episode"] is None
    # CLI coverage agrees on per-episode categories.
    cli = coverage_result_to_dict(scan_coverage(tv), tv)
    for movie in cli["movies"]:
        assert web[f"{movie['path']}/{movie['movie_name']}"]["category"] == movie["category"]


def _plan_batch(api, library: str) -> dict:
    response = api.post(
        "/api/plans/batch-translation",
        json={
            "library": library,
            "model": "gpt-4.1-mini",
            "batch_size": 40,
            "budget_usd": None,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_translation_plan_matches_cli_scan_library(api, media: Path):
    movies = media / "movies"
    build_movies(movies)
    api.scan(libraries=["movies"])
    plan = _plan_batch(api, "movies")
    cli = scan_library(
        movies,
        make_settings(model="gpt-4.1-mini", source_lang="en", target_lang="pt-BR", batch_size=40),
    )
    cli_by_dir = {
        str(item.movie_dir.relative_to(movies)): item
        for item in cli.items
        if item.movie_dir != movies
    }
    compared = 0
    for entry in plan["entries"]:
        rel_dir = entry["item_key"].rpartition("/")[0]
        # Documented web difference: ambiguous coverage is never translated.
        if rel_dir.startswith("Ambiguous"):
            assert entry["status"] == ScanStatus.AMBIGUOUS
            continue
        cli_item = cli_by_dir.get(rel_dir)
        if cli_item is None:  # directories without any SRT (no CLI decision)
            assert entry["reason"] == "No recognized English subtitle"
            continue
        compared += 1
        assert entry["status"] == cli_item.status, rel_dir
        assert entry["reason"] == cli_item.reason, rel_dir
        if cli_item.output_path:
            assert entry["output_rel"] == str(cli_item.output_path.relative_to(movies))
        if cli_item.dry_run_info:
            assert entry["est_input_tokens"] == cli_item.dry_run_info.estimated_input_tokens
            assert entry["est_output_tokens"] == cli_item.dry_run_info.estimated_output_tokens
            assert entry["est_cost_usd"] == cli_item.dry_run_info.estimated_cost_usd
    assert compared >= 10
    totals = plan["totals"]
    assert totals["eligible"] == cli.eligible_count
    assert totals["est_cost_usd"] == cli.total_estimated_cost_usd


def test_documented_planning_differences(api, media: Path):
    """Legacy-named Portuguese and orphan subtitles: web is stricter than CLI scan."""
    movies = media / "movies"
    legacy = movies / "Legacy (2020)"
    from .helpers import fake_video, write_srt

    fake_video(legacy / "Legacy.mkv")
    write_srt(legacy / "Legacy.eng.srt")
    write_srt(legacy / "Legacy.eng.pt-BR.srt")  # earlier translation, legacy naming
    orphan = movies / "Orphan (2021)"
    orphan.mkdir()
    write_srt(orphan / "Orphan.en.srt")  # no video
    api.scan(libraries=["movies"])
    plan = _plan_batch(api, "movies")
    cli = scan_library(
        movies,
        make_settings(model="gpt-4.1-mini", source_lang="en", target_lang="pt-BR", batch_size=40),
    )
    cli_status = {
        str(i.movie_dir.relative_to(movies)): i.status
        for i in cli.items
        if i.movie_name in ("Legacy", "Orphan")
    }
    assert cli_status == {"Legacy (2020)": "TRANSLATE", "Orphan (2021)": "TRANSLATE"}
    by_dir = {e["item_key"].rpartition("/")[0]: e for e in plan["entries"]}
    assert by_dir["Legacy (2020)"]["status"] == ScanStatus.SKIP
    assert by_dir["Legacy (2020)"]["reason"] == "Brazilian Portuguese subtitle already exists"
    assert "Orphan (2021)" not in by_dir


def test_include_variants_matches_cli(api, media: Path):
    movies = media / "movies"
    build_movies(movies)
    api.scan(libraries=["movies"])
    response = api.post(
        "/api/plans/batch-translation",
        json={
            "library": "movies",
            "model": "gpt-4.1-mini",
            "batch_size": 40,
            "include_variants": True,
        },
    )
    plan = response.json()
    entry = next(e for e in plan["entries"] if e["item_key"].startswith("Forced Only"))
    cli = scan_library(
        movies,
        make_settings(model="gpt-4.1-mini", source_lang="en", target_lang="pt-BR", batch_size=40),
        include_variants=True,
    )
    cli_item = next(i for i in cli.items if i.movie_name == "Forced Only")
    assert (entry["status"], entry["reason"]) == (cli_item.status, cli_item.reason)
    assert entry["output_name"] == "Forced Only.pt-BR.forced.srt"


def test_extraction_plan_matches_cli_dry_run(api, media: Path):
    movies = media / "movies"
    build_movies(movies)
    api.scan(kind="coverage", libraries=["movies"])
    response = api.post("/api/plans/extraction", json={"library": "movies"})
    assert response.status_code == 201, response.text
    plan = response.json()
    cli = extract_embedded(movies, dry_run=True)
    cli_outcomes = {str(o.video_path.relative_to(movies)): o for o in cli.outcomes if o.video_path}
    assert len(plan["entries"]) == len(cli_outcomes)
    for entry in plan["entries"]:
        outcome = cli_outcomes[entry["video_rel"]]
        assert entry["status"] == outcome.status, entry["video_rel"]
        assert entry["reason"] == outcome.reason, entry["video_rel"]
        if outcome.track is not None:
            assert entry["track"]["subtitle_stream_index"] == outcome.track.subtitle_stream_index
            assert entry["track"]["stream_index"] == outcome.track.stream_index
    would = [e for e in plan["entries"] if e["status"] == ExtractionStatus.WOULD_EXTRACT]
    assert plan["totals"]["would_extract"] == cli.performed == len(would)
    embedded = next(e for e in plan["entries"] if e["video_rel"].startswith("Embedded"))
    # Prefers SubRip over ASS, excludes image, SDH-titled and unknown-language tracks.
    assert embedded["track"]["stream_index"] == 5
