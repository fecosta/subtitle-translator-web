"""Season filtering, server-enforced operation scope and scoped coverage discovery."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .helpers import fake_video, stream, write_srt


@pytest.fixture
def tv(media: Path) -> Path:
    show = media / "tv" / "Sample Show"
    for season, episodes in ((1, 3), (2, 2)):
        for ep in range(1, episodes + 1):
            video = fake_video(
                show / f"Season {season:02d}" / f"Sample.Show.S{season:02d}E{ep:02d}.mkv",
                [stream(0, "subrip", "eng")],
            )
            write_srt(video.with_name(video.stem + ".en.srt"))
    fake_video(show / "Specials" / "Sample.Show.Making.Of.mkv")
    fake_video(media / "tv" / "Other Show" / "Season 01" / "Other.Show.S01E01.mkv")
    # An episode without season information.
    fake_video(media / "tv" / "Loose Show" / "Loose Show Pilot.mkv")
    return show


def _items(api: Any, **params: Any) -> dict[str, Any]:
    response = api.get("/api/library/items", params={"library": "tv", **params})
    assert response.status_code == 200, response.text
    return response.json()


def test_season_options_are_dynamic(api: Any, tv: Path) -> None:
    api.scan("library")
    seasons = api.get("/api/library/seasons", params={"library": "tv", "show": "Sample Show"})
    assert [(s["key"], s["label"], s["episodes"]) for s in seasons.json()] == [
        ("0", "Specials", 1),
        ("1", "Season 1", 3),
        ("2", "Season 2", 2),
    ]
    every = api.get("/api/library/seasons", params={"library": "tv"}).json()
    assert every[-1]["key"] == "unknown" and every[-1]["label"] == "Unknown season"
    other = api.get("/api/library/seasons", params={"library": "tv", "show": "Other Show"}).json()
    assert [s["key"] for s in other] == ["1"]


def test_season_filter_values(api: Any, tv: Path) -> None:
    api.scan("library")
    assert _items(api, show="Sample Show", season="1")["total"] == 3
    assert _items(api, show="Sample Show", season="0")["total"] == 1
    assert _items(api, season="1")["total"] == 4  # every show's season 1
    unknown = _items(api, season="unknown")
    assert [i["show_name"] for i in unknown["items"]] == ["Loose Show"]
    assert _items(api, season="UNKNOWN")["total"] == 1
    for bad in ("-1", "1; DROP TABLE", "abc", "12345"):
        assert (
            api.get("/api/library/items", params={"library": "tv", "season": bad}).status_code
            == 422
        )
    # Pagination keeps the scope.
    page = _items(api, show="Sample Show", season="1", page_size=10, page=1)
    assert page["pages"] == 1 and all(i["season"] == 1 for i in page["items"])
    # Exports honour the season scope.
    export = api.get(
        "/api/library/export",
        params={"library": "tv", "show": "Sample Show", "season": "2", "format": "json"},
    ).json()
    assert len(export["items"]) == 2 and {i["season"] for i in export["items"]} == {2}
    csv = api.get(
        "/api/library/export",
        params={"library": "tv", "show": "Sample Show", "season": "0", "format": "csv"},
    ).text
    assert len(csv.strip().splitlines()) == 2


def _plan_extraction(api: Any, **body: Any):
    return api.post("/api/plans/extraction", json={"library": "tv", **body})


def test_selection_outside_scope_is_refused(api: Any, tv: Path) -> None:
    api.scan("library")
    s1 = [i["id"] for i in _items(api, show="Sample Show", season="1")["items"]]
    s2 = [i["id"] for i in _items(api, show="Sample Show", season="2")["items"]]
    scope = {"kind": "selection", "show": "Sample Show", "season": "1"}
    ok = _plan_extraction(api, item_ids=s1, scope=scope)
    assert ok.status_code == 201, ok.text
    assert ok.json()["scope"]["season"] == "1" and ok.json()["scope"]["count"] == 3
    stale = _plan_extraction(api, item_ids=[*s1, s2[0]], scope=scope)
    assert stale.status_code == 409 and "no longer in this scope" in stale.json()["detail"]
    # Ids that no longer exist (rescans replace rows) are refused, never ignored.
    gone = _plan_extraction(api, item_ids=[*s1, 999_999])
    assert gone.status_code == 409
    # "All matching" must match the declared scope.
    mismatch = _plan_extraction(
        api, all_matching={"show": "Sample Show", "season": "2"}, scope=scope
    )
    assert mismatch.status_code == 409
    # The declared count must still be true when the plan is built.
    counted = _plan_extraction(
        api,
        all_matching={"show": "Sample Show", "season": "1"},
        scope={**scope, "kind": "all_matching", "count": 7},
    )
    assert counted.status_code == 409 and "3 item(s)" in counted.json()["detail"]
    whole = _plan_extraction(api, scope={"kind": "season", "show": "Sample Show", "season": "2"})
    assert whole.status_code == 201
    assert whole.json()["scope"]["count"] == 2
    assert len(whole.json()["entries"]) == 2


def test_season_scope_rejected_for_movies(api: Any, tv: Path) -> None:
    response = api.post(
        "/api/plans/extraction",
        json={"library": "movies", "scope": {"kind": "season", "season": "1"}},
    )
    assert response.status_code == 400


def test_batch_translation_records_scope(api: Any, tv: Path) -> None:
    api.scan("coverage")
    response = api.post(
        "/api/plans/batch-translation",
        json={
            "library": "tv",
            "all_matching": {"show": "Sample Show", "season": "2"},
            "scope": {"kind": "all_matching", "show": "Sample Show", "season": "2", "count": 2},
            "model": "gpt-4o-mini",
            "batch_size": 50,
        },
    )
    assert response.status_code == 201, response.text
    plan = response.json()
    assert plan["scope"]["count"] == 2 and plan["totals"]["eligible"] == 2
    assert all("S02" in e["label"] for e in plan["entries"])


def test_scoped_coverage_discovery_only_inspects_the_scope(
    api: Any, tv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from subtitle_web.engine import library

    api.scan("library")
    assert _items(api, show="Sample Show", season="2")["items"][0]["coverage_status"] == (
        "NOT_INSPECTED"
    )
    probed: list[str] = []
    real = library.probe_subtitle_streams

    def tracking(video: Path):
        probed.append(video.name)
        return real(video)

    monkeypatch.setattr(library, "probe_subtitle_streams", tracking)
    response = api.post(
        "/api/scans",
        json={
            "kind": "coverage",
            "libraries": ["tv"],
            "scope": {"kind": "season", "show": "Sample Show", "season": "2", "count": 2},
        },
    )
    assert response.status_code == 202, response.text
    api.run_jobs()
    job = api.get(f"/api/jobs/{response.json()['job_id']}").json()
    assert job["status"] == "completed" and job["total_items"] == 2
    assert sorted(probed) == ["Sample.Show.S02E01.mkv", "Sample.Show.S02E02.mkv"]
    statuses = {i["season"]: i["coverage_status"] for i in _items(api, show="Sample Show")["items"]}
    assert statuses[2] == "NEEDS_TRANSLATION"
    assert statuses[1] == "NOT_INSPECTED"  # outside the scope: untouched


def test_scoped_discovery_validates_scope(api: Any, tv: Path) -> None:
    api.scan("library")
    bad = api.post(
        "/api/scans",
        json={"kind": "library", "libraries": ["tv"], "scope": {"show": "Sample Show"}},
    )
    assert bad.status_code == 400
    stale = api.post(
        "/api/scans",
        json={"kind": "coverage", "libraries": ["tv"], "item_ids": [999_999]},
    )
    assert stale.status_code == 409


def test_reused_ids_after_a_rescan_are_refused(api: Any, tv: Path) -> None:
    api.scan("library")
    s1 = _items(api, show="Sample Show", season="1", sort="episode")["items"]
    chosen = s1[1]  # S01E02
    keys = {str(chosen["id"]): chosen["item_key"]}
    scope = {"kind": "selection", "show": "Sample Show", "season": "1", "count": 1}
    ok = _plan_extraction(api, item_ids=[chosen["id"]], item_keys=keys, scope=scope)
    assert ok.status_code == 201, ok.text
    # A rescan replaces the rows; SQLite may hand the same id to another episode.
    for path in (tv / "Season 01").glob("Sample.Show.S01E01*"):
        path.unlink()
    api.scan("library")
    stale = _plan_extraction(api, item_ids=[chosen["id"]], item_keys=keys, scope=scope)
    current = {i["id"]: i["item_key"] for i in _items(api, show="Sample Show")["items"]}
    if current.get(chosen["id"]) == chosen["item_key"]:
        assert stale.status_code == 201  # same id, same episode: still valid
    else:
        assert stale.status_code == 409, stale.text
    # A mismatched pair is always refused, whatever the ids are.
    other = next(i for i in current if current[i] != chosen["item_key"])
    wrong = _plan_extraction(api, item_ids=[other], item_keys={str(other): chosen["item_key"]})
    assert wrong.status_code == 409
