"""Effective subtitle coverage: regression tests for embedded-subtitle awareness.

Reproduces the confirmed production failure with synthetic, anonymized
fixtures: an episode whose video embeds a Brazilian Portuguese track tagged
``por`` and titled "Português (Brasil)" was translated again (paid) because only
external subtitles were considered. Every scenario of the specification's
regression table is covered here; OpenAI is a fake that records calls, so
"no request" is asserted directly.
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

import pytest
from subtranslate.coverage import _parse_embedded_stream

import subtitle_web.planning as planning
from subtitle_web.engine.coverage import (
    is_brazilian_target,
    normalize_track,
    override_allows,
    title_language,
)
from subtitle_web.engine.decisions import PtBrSkipReason
from subtitle_web.engine.library import disposition_of, embedded_to_dict, probe_item_videos

from .conftest import Api, make_client
from .helpers import (
    FakeOpenAI,
    fake_video,
    have_ffmpeg,
    make_real_video,
    sha256,
    srt_text,
    stream,
    write_mountinfo,
    write_srt,
)
from .test_app_workflows import (
    SimulatedCrash,
    job,
    library_source,
    plan_batch,
    plan_single,
    start,
    subtitle,
)

SHOW = "Sample Show"
BR_TITLE = "Português (Brasil)"
# The production episode's subtitle streams (release-group title anonymized).
PRODUCTION_STREAMS = [
    stream(2, "subrip", "eng", title="ReleaseGroup - tagline"),
    stream(3, "subrip", "eng", title="SDH"),  # hearing_impaired=0: SDH only by title
    stream(17, "subrip", "por", title=BR_TITLE),
    stream(18, "subrip", "por", title="Português", comment=True),
]


# ---------------------------------------------------------------- helpers


def episode(media: Path, code: str, streams: Any, subs: tuple[str, ...] = ()) -> Path:
    season = media / "tv" / SHOW / "Season 01"
    stem = f"{SHOW.replace(' ', '.')}.{code}.720p.WEB.x264-GROUP"
    video = fake_video(season / f"{stem}.mkv", streams)
    for suffix in subs:
        write_srt(season / f"{stem}{suffix}")
    return video


def movie(
    media: Path, name: str, streams: Any = None, subs: tuple[str, ...] = (), ext: str = ".mkv"
) -> Path:
    directory = media / "movies" / f"{name} (2020)"
    video = fake_video(directory / f"{name}{ext}", streams)
    for suffix in subs:
        write_srt(directory / f"{name}{suffix}")
    return video


def listing(api: Api, library: str = "movies", **filters: Any) -> dict[str, dict]:
    response = api.get(
        "/api/library/items", params={"library": library, "page_size": 200, **filters}
    )
    assert response.status_code == 200, response.text
    return {item["rel_path"]: item for item in response.json()["items"]}


def find(api: Api, needle: str, library: str = "movies") -> dict:
    found = [item for key, item in listing(api, library).items() if needle in key]
    assert len(found) == 1, (needle, sorted(listing(api, library)))
    return found[0]


def detail(api: Api, item: dict) -> dict:
    response = api.get(f"/api/library/items/{item['id']}")
    assert response.status_code == 200, response.text
    return response.json()


def names(found: dict[str, dict]) -> set[str]:
    return {item["display_name"] for item in found.values()}


def scan_all(api: Api, coverage: bool = True) -> None:
    assert api.scan("library", ["movies", "tv"])["status"] == "completed"
    if coverage:
        api.scan("coverage", ["movies", "tv"])


def entry_for(plan: dict, needle: str) -> dict:
    found = [e for e in plan["entries"] if needle in e["label"]]
    assert len(found) == 1, (needle, [e["label"] for e in plan["entries"]])
    return found[0]


def confirm(api: Api, plan: dict, **extra: Any) -> Any:
    return api.post(
        "/api/jobs",
        json={
            "plan_id": plan["id"],
            "plan_hash": plan["plan_hash"],
            "confirm": True,
            "idempotency_key": uuid.uuid4().hex,
            **extra,
        },
    )


def english_sub(api: Api, name: str, library: str = "movies") -> dict:
    found = api.get("/api/library/subtitles", params={"library": library, "q": name}).json()
    english = [s for s in found if s["filename"].endswith(".en.srt") and name in s["filename"]]
    assert len(english) == 1, (name, [s["filename"] for s in found])
    return english[0]


def summary(api: Api, library: str = "movies") -> dict:
    status = api.get("/api/status").json()
    return next(lib["summary"] for lib in status["libraries"] if lib["key"] == library)


def track(
    tag: str | None,
    title: str = "",
    codec: str = "subrip",
    *,
    forced: bool = False,
    hi: bool = False,
    comment: bool = False,
    dispositions: bool = True,
) -> dict[str, Any]:
    """A track dict exactly as the application builds it from ffprobe output."""
    raw = stream(2, codec, tag, title=title, forced=forced, hi=hi, comment=comment)
    parsed = _parse_embedded_stream(raw, 0, Path("Video.mkv"))
    return embedded_to_dict(parsed, disposition_of(raw) if dispositions else None)


# ---------------------------------------------------------------- normalization


@pytest.mark.parametrize(
    ("tag", "title"),
    [
        ("por", "Português (Brasil)"),
        ("por", "PORTUGUÊS (BRASIL)"),
        ("por", "portugues (brasil)"),
        ("por", "Português Brasileiro"),
        ("por", "Brazilian Portuguese"),
        ("por", "Portuguese (Brazil)"),
        ("por", "Portuguese (Brazilian)"),
        ("por", "PT-BR"),
        ("por", "pt_BR"),
        (None, "Português (Brasil)"),
        ("und", "Brazilian Portuguese"),
        ("pt-BR", ""),
        ("pt_BR", ""),
        ("pob", ""),
        ("pt-BR", "Português"),
    ],
)
def test_brazilian_portuguese_indicators_are_recognized(tag: str | None, title: str) -> None:
    normalized = normalize_track(track(tag, title))
    assert normalized["language"] == "pt-BR", normalized
    assert normalized["conflict"] is None
    assert normalized["variant"] == "standard"


def test_generic_portuguese_title_stays_generic() -> None:
    normalized = normalize_track(track("por", "Português"))
    assert normalized["language"] == "pt" and not normalized["refined_by_title"]
    assert normalize_track(track("por"))["language"] == "pt"


@pytest.mark.parametrize(
    ("tag", "title"),
    [
        ("pt-PT", ""),
        ("por", "Português (Portugal)"),
        ("por", "European Portuguese"),
        ("por", "Português Europeu"),
        (None, "Portuguese (Portugal)"),
    ],
)
def test_european_portuguese_is_not_brazilian(tag: str | None, title: str) -> None:
    assert normalize_track(track(tag, title))["language"] == "pt-PT"


@pytest.mark.parametrize("title", ["Brazil", "Welcome to Brazil", "Brazil (1985) commentary-free"])
def test_unrelated_brazil_in_a_title_is_not_evidence(title: str) -> None:
    assert title_language(title) == (None, None)
    assert normalize_track(track("eng", title))["language"] == "en"
    assert normalize_track(track("por", title))["language"] == "pt"


@pytest.mark.parametrize(
    ("tag", "title"),
    [
        ("eng", "Português (Brasil)"),
        ("pt-PT", "Português (Brasil)"),
        ("pt-BR", "Português (Portugal)"),
        ("por", "Português (Brasil) / Português (Portugal)"),
    ],
)
def test_contradictory_metadata_requires_review(tag: str, title: str) -> None:
    normalized = normalize_track(track(tag, title))
    assert normalized["language"] is None
    assert normalized["conflict"] and normalized["conflict_involves_portuguese"]


def test_sdh_title_is_recognized_with_hearing_impaired_zero() -> None:
    data = track("eng", "SDH", hi=False)
    assert data["disposition"]["hearing_impaired"] == 0
    normalized = normalize_track(data)
    assert normalized["sdh"] and normalized["variant"] == "sdh"
    assert "SDH/HI/CC (title)" in normalized["markers"]
    for title in (
        "English SDH",
        "CC",
        "Hearing Impaired",
        "Closed Captions",
        "Legendas para surdos",
    ):
        assert normalize_track(track("eng", title))["sdh"], title
    for title in ("Hindi", "Chinese", "Archive", "Signs & Songs"):
        assert not normalize_track(track("eng", title))["sdh"], title


@pytest.mark.parametrize(
    "title", ["Hi-Res", "English Hi-Res", "Hi Res", "HI-FI", "Hi-Def", "Hi10P"]
)
def test_technical_release_labels_are_not_hearing_impaired(title: str) -> None:
    normalized = normalize_track(track("eng", title))
    assert not normalized["sdh"] and normalized["variant"] == "standard", title
    # A real disposition still wins over the label.
    assert normalize_track(track("eng", title, hi=True))["sdh"]


@pytest.mark.parametrize("title", ["HI", "English (HI)", "SDH", "English [CC]", "Hearing Impaired"])
def test_legitimate_hearing_impaired_titles_are_kept(title: str) -> None:
    assert normalize_track(track("eng", title))["variant"] == "sdh", title


def test_legacy_probes_keep_the_cli_flag_until_rediscovery() -> None:
    # Cached before dispositions were recorded: the CLI flag cannot be split
    # into disposition and title, so it is kept (blocks rather than allows).
    legacy = normalize_track(track("eng", "Hi-Res", dispositions=False))
    assert legacy["sdh"] and legacy["markers"] == ["SDH/HI/CC (CLI rules)"]


NEGATED_BR_TITLES = [
    "Português (Brasil) (Non-Forced)",
    "Português (Brasil) Full / Not Forced",
    "Português (Brasil) completa (não forçada)",
    "Português (Brasil) - sem comentários",
    "Portuguese (Brazil) Unforced",
]


@pytest.mark.parametrize("title", NEGATED_BR_TITLES)
def test_negated_forced_or_commentary_titles_are_regular_tracks(title: str) -> None:
    normalized = normalize_track(track("por", title))
    assert normalized["language"] == "pt-BR" and normalized["conflict"] is None, title
    assert normalized["variant"] == "standard", (title, normalized["markers"])
    english = normalize_track(track("eng", "English (Non-Forced)"))
    assert english["variant"] == "standard" and english["language"] == "en"


@pytest.mark.parametrize(
    "title", ["Portuguese (Brazil) [Forced]", "Português (Brasil) Forçadas", "Forced"]
)
def test_genuinely_forced_titles_stay_forced(title: str) -> None:
    normalized = normalize_track(track("por", title))
    assert normalized["variant"] == "forced" and normalized["conflict"] is None, title


@pytest.mark.parametrize(
    "title", ["Português (Brasil) Full (Forced)", "Português (Brasil) Forced - not SDH"]
)
def test_contradictory_specialized_wording_requires_review(title: str) -> None:
    normalized = normalize_track(track("por", title))
    assert normalized["language"] is None and normalized["conflict_involves_portuguese"], title


def test_legacy_negated_forced_flag_requires_review() -> None:
    # Cached before dispositions were recorded: the CLI's "forced" flag may be its
    # title rule (which ignores negation) or the real disposition; never guess.
    legacy = normalize_track(track("por", "Português (Brasil) Non-Forced", dispositions=False))
    assert legacy["language"] is None and legacy["conflict_involves_portuguese"]
    # A plain title with the CLI flag set came from the disposition.
    flagged = normalize_track(track("por", BR_TITLE, forced=True, dispositions=False))
    assert flagged["variant"] == "forced" and flagged["conflict"] is None


def test_negated_titles_never_authorize_paid_translation(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    for number, title in enumerate(NEGATED_BR_TITLES):
        movie(
            media, f"Negated{number}", [stream(2, "subrip", "por", title=title)], subs=(".en.srt",)
        )
    movie(
        media,
        "Unclear",
        [stream(2, "subrip", "por", title="Português (Brasil) Full (Forced)")],
        subs=(".en.srt",),
    )
    scan_all(api)
    for number in range(len(NEGATED_BR_TITLES)):
        item = find(api, f"Negated{number}")
        assert item["coverage_status"] == "PT_BR" and item["translate_status"] == "SKIP", item
    unclear = find(api, "Unclear")
    assert unclear["coverage_status"] == "AMBIGUOUS" and unclear["translate_status"] == "SKIP"
    batch = plan_batch(api)
    assert batch["totals"]["eligible"] == 0 and batch["totals"]["est_cost_usd"] == 0
    single = plan_single(api, library_source(subtitle(api, "Negated0")))
    assert not single["executable"] and single["override_available"]
    assert fake_openai.calls == []


@pytest.mark.parametrize(
    "title",
    [
        "Português (pt_BR)",
        "Portuguese (PT BR)",
        "Portuguese PT.BR",
        "Português (PT_BR) SDH",
        "Português pt br",
    ],
)
def test_separated_pt_br_titles_are_brazilian_not_conflicting(title: str) -> None:
    assert title_language(title) == ("pt-BR", None), title
    for tag in ("por", "pob", "pt-BR"):
        assert normalize_track(track(tag, title))["language"] == "pt-BR", (tag, title)


@pytest.mark.parametrize(
    "title", ["Português (PT)", "Portuguese - PT", "Português (Portugal)", "Portuguese pt-PT"]
)
def test_european_titles_stay_european(title: str) -> None:
    assert title_language(title) == ("pt-PT", None), title


def test_every_brazilian_target_spelling_gets_the_coverage_policy(media: Path, api: Api) -> None:
    for tag in ("pt-BR", "pt_BR", "PT-BR", "pob", "ptbr", "por-BR", "porbr"):
        assert is_brazilian_target(tag), tag
    for tag in ("pt", "por", "pt-PT", "en", "es", "", None):
        assert not is_brazilian_target(tag), tag
    movie(media, "Target", [stream(2, "subrip", "por", title=BR_TITLE)], subs=(".en.srt",))
    scan_all(api)
    plan = plan_single(api, library_source(subtitle(api, "Target")), target_lang="por-BR")
    assert not plan["executable"]
    assert plan["entries"][0]["coverage"]["status"] == "PT_BR"


def test_probe_budget_is_enforced_per_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from subtitle_web.engine import library

    calls: list[str] = []

    def prober(video: Path) -> tuple[list, None, dict]:
        calls.append(video.name)
        return [], None, {}

    monkeypatch.setattr(library, "probe_subtitle_streams", prober)
    videos = [fake_video(tmp_path / f"Video{n}.mkv") for n in range(3)]
    probes = probe_item_videos(videos, None, max_fresh=1)
    assert calls == ["Video0.mkv"] and probes.fresh == 1 and probes.not_probed
    assert [probes.states[v.name]["state"] for v in videos] == ["ok", "not_probed", "not_probed"]


def test_forced_and_commentary_from_dispositions_and_titles() -> None:
    assert normalize_track(track("por", BR_TITLE, forced=True))["variant"] == "forced"
    assert normalize_track(track("por", "Português (Brasil) Forçadas"))["variant"] == "forced"
    assert normalize_track(track("por", "Português", comment=True))["variant"] == "commentary"
    assert normalize_track(track("eng", "Director's Commentary"))["variant"] == "commentary"
    assert normalize_track(track("eng", "SDH", hi=True))["markers"] == [
        "hearing impaired (disposition)",
        "SDH/HI/CC (title)",
    ]


def test_legacy_tracks_without_dispositions_still_normalize_titles() -> None:
    legacy = track("por", BR_TITLE, dispositions=False)
    assert "disposition" not in legacy
    normalized = normalize_track(legacy)
    assert normalized["language"] == "pt-BR" and not normalized["disposition_known"]


def test_image_tracks_play_but_are_not_extractable() -> None:
    normalized = normalize_track(track("por", BR_TITLE, codec="hdmv_pgs_subtitle"))
    assert normalized["playback"] is True and normalized["extractable"] is False
    unknown = normalize_track(track("por", BR_TITLE, codec="weird_codec"))
    assert unknown["playback"] is None and unknown["extractable"] is False


def test_override_evidence_must_not_grow() -> None:
    assert override_allows(["a", "b"], ["a"])
    assert override_allows(["a"], ["a"])
    assert not override_allows(["a"], ["a", "b"])
    assert not override_allows(None, [])


# ---------------------------------------------------------------- the production regression


def test_production_regression_embedded_ptbr_blocks_paid_translation(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    # S01E02 after its English track had been extracted (the production path),
    # S01E03 untouched.
    episode(media, "S01E02", PRODUCTION_STREAMS, subs=(".en.srt",))
    episode(media, "S01E03", PRODUCTION_STREAMS)
    scan_all(api)

    item = find(api, "S01E02", "tv")
    assert item["category"] == "HAS_EN_ONLY"  # CLI external coverage is preserved
    assert item["coverage_status"] == "PT_BR"
    assert item["coverage_action"] == "extract_pt_br"
    assert item["ptbr_embedded"] and not item["ptbr_external"]
    assert item["translate_status"] == "SKIP"
    assert BR_TITLE in item["coverage_reason"] and "stream #17" in item["coverage_reason"]
    assert item["embedded_languages"][:2] == ["pt-BR", "pt"]

    tracks = {t["stream_index"]: t for t in detail(api, item)["embedded"]}
    assert tracks[17]["raw_language_tag"] == "por" and tracks[17]["language_tag"] == "pt"
    assert tracks[17]["normalized"]["language"] == "pt-BR"
    assert tracks[17]["normalized"]["refined_by_title"]
    assert tracks[17]["ptbr_eligible"] and tracks[17]["ptbr_selected"]
    assert tracks[3]["normalized"]["sdh"] and tracks[3]["disposition"]["hearing_impaired"] == 0
    assert tracks[18]["normalized"]["commentary"] and not tracks[18]["ptbr_eligible"]
    assert tracks[2]["selected"]  # the English extraction default is unchanged

    # The exact production path: single translation of the extracted English file.
    plan = plan_single(api, library_source(subtitle(api, "S01E02", "tv")))
    entry = plan["entries"][0]
    assert not plan["executable"] and plan["override_available"] and plan["override"] is None
    assert entry["status"] == "SKIP" and entry["coverage"]["status"] == "PT_BR"
    assert plan["totals"]["eligible"] == 0 and not plan["totals"]["est_cost_usd"]
    assert confirm(api, plan).status_code == 409

    # Batch: excluded with an explicit reason and no cost.
    batch = plan_batch(api, "tv")
    batch_entry = entry_for(batch, "S01E02")
    assert batch_entry["status"] == "SKIP" and batch_entry["policy_skip"]
    assert batch_entry["coverage"]["status"] == "PT_BR"
    assert BR_TITLE in batch_entry["reason"]
    assert batch["totals"]["eligible"] == 0 and not batch["totals"]["est_cost_usd"]
    assert batch["totals"]["covered"] == 2 and batch["totals"]["excluded_by_coverage"] == 1

    # Optional, no-cost extraction of the embedded track.
    response = api.post(
        "/api/plans/extraction",
        json={"library": "tv", "item_ids": [item["id"]], "language": "pt-BR"},
    )
    assert response.status_code == 201, response.text
    extraction = response.json()
    (would,) = [e for e in extraction["entries"] if e["status"] == "would_extract"]
    assert would["output_name"].endswith("S01E02.720p.WEB.x264-GROUP.pt-BR.srt")
    assert would["track"]["stream_index"] == 17 and would["language"] == "pt-BR"
    assert fake_openai.calls == []


# ---------------------------------------------------------------- coverage scenarios


def test_existing_external_ptbr_skips_default_translation(media: Path, api: Api) -> None:
    movie(media, "External", [stream(2, "subrip", "eng")], subs=(".en.srt", ".pt-BR.srt"))
    scan_all(api)
    item = find(api, "External")
    assert item["coverage_status"] == "PT_BR" and item["ptbr_external"]
    assert item["coverage_action"] == "none" and item["translate_status"] == "SKIP"


def test_existing_embedded_ptbr_skips_default_translation(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    movie(media, "Embedded", [stream(2, "subrip", "pob")], subs=(".en.srt",))
    scan_all(api)
    item = find(api, "Embedded")
    assert item["coverage_status"] == "PT_BR" and item["translate_status"] == "SKIP"
    assert entry_for(plan_batch(api), "Embedded")["status"] == "SKIP"
    assert fake_openai.calls == []


def test_external_and_embedded_ptbr_count_once(media: Path, api: Api) -> None:
    movie(
        media, "Both", [stream(2, "subrip", "por", title=BR_TITLE)], subs=(".en.srt", ".pt-BR.srt")
    )
    movie(media, "ExtOnly", subs=(".pt-BR.srt",))
    movie(media, "EmbOnly", [stream(2, "subrip", "pob")])
    movie(media, "Generic", [stream(2, "subrip", "por", title="Português")], subs=(".en.srt",))
    movie(media, "Needs", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)

    s = summary(api)
    assert s["total"] == 5
    assert s["ptbr_effective"] == 3  # Both is counted once
    assert (s["ptbr_external"], s["ptbr_embedded"], s["ptbr_both"]) == (2, 2, 1)
    assert s["generic_pt"] == 1 and s["needs_review"] == 1 and s["translatable"] == 1
    assert s["extract_ptbr"] == 1 and s["missing_pt_br"] == 2 and s["discovery_incomplete"] == 0
    assert s["effective"]["PT_BR"] == 3 and s["effective"]["NEEDS_TRANSLATION"] == 1
    assert s["categories"]["HAS_PT_BR"] == 2  # external-only CLI categories unchanged

    assert names(listing(api, ptbr_available=True)) == {"Both", "ExtOnly", "EmbOnly"}
    assert names(listing(api, ptbr_embedded=True)) == {"Both", "EmbOnly"}
    assert names(listing(api, ptbr_external=True)) == {"Both", "ExtOnly"}
    assert names(listing(api, generic_pt=True)) == {"Generic"}
    assert names(listing(api, needs_review=True)) == {"Generic"}
    assert names(listing(api, missing_ptbr=True)) == {"Generic", "Needs"}
    assert names(listing(api, extract_ptbr=True)) == {"EmbOnly"}
    assert names(listing(api, translatable=True)) == {"Needs"}

    csv = api.get(
        "/api/library/export", params={"library": "movies", "format": "csv", "ptbr_embedded": True}
    ).text
    header = csv.splitlines()[0]
    assert "effective_ptbr_coverage" in header and "recommended_action" in header
    assert len(csv.strip().splitlines()) == 3


def test_image_based_ptbr_is_playback_coverage_without_extraction(media: Path, api: Api) -> None:
    movie(
        media,
        "Image",
        [stream(2, "hdmv_pgs_subtitle", "por", title=BR_TITLE)],
        subs=(".en.srt",),
    )
    scan_all(api)
    item = find(api, "Image")
    assert item["coverage_status"] == "PT_BR" and item["translate_status"] == "SKIP"
    assert item["coverage_action"] == "none" and "image-based" in item["coverage_reason"]
    info = detail(api, item)
    assert any("image-based" in note for note in info["coverage"]["notes"])
    (pgs,) = info["embedded"]
    assert pgs["normalized"]["playback"] and not pgs["normalized"]["extractable"]
    assert not pgs["ptbr_eligible"]
    plan = api.post(
        "/api/plans/extraction",
        json={"library": "movies", "item_ids": [item["id"]], "language": "pt-BR"},
    ).json()
    assert plan["totals"]["would_extract"] == 0
    assert plan["entries"][0]["reason"] == PtBrSkipReason.IMAGE_ONLY


def test_forced_only_ptbr_is_not_standard_coverage(media: Path, api: Api) -> None:
    movie(
        media,
        "ForcedEmbedded",
        [stream(2, "subrip", "por", title=BR_TITLE, forced=True)],
        subs=(".en.srt",),
    )
    movie(media, "ForcedExternal", subs=(".en.srt", ".pt-BR.forced.srt"))
    scan_all(api)
    embedded = find(api, "ForcedEmbedded")
    assert embedded["coverage_status"] == "NEEDS_TRANSLATION"
    assert embedded["translate_status"] == "TRANSLATE"
    assert any("Forced" in n for n in detail(api, embedded)["coverage"]["notes"])
    external = find(api, "ForcedExternal")
    assert external["coverage_status"] == "NEEDS_TRANSLATION"
    assert external["translate_status"] == "TRANSLATE"


def test_target_sdh_only_is_shown_and_needs_an_explicit_decision(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    movie(
        media,
        "SdhEmbedded",
        [stream(2, "subrip", "por", title="Português (Brasil) SDH", hi=True)],
        subs=(".en.srt",),
    )
    movie(media, "SdhExternal", subs=(".en.srt", ".pt-BR.sdh.srt"))
    scan_all(api)
    for name in ("SdhEmbedded", "SdhExternal"):
        item = find(api, name)
        assert item["coverage_status"] == "PT_BR_SPECIALIZED", name
        assert item["coverage_action"] == "review" and item["translate_status"] == "SKIP"
        plan = plan_single(api, library_source(english_sub(api, name)))
        assert not plan["executable"] and plan["override_available"], name
    batch = plan_batch(api)
    assert batch["totals"]["review"] == 2 and batch["totals"]["eligible"] == 0
    # A PT-BR SDH track is visible and extractable only by explicit choice.
    sdh = detail(api, find(api, "SdhEmbedded"))["embedded"][0]
    assert sdh["ptbr_eligible"] and not sdh["ptbr_selected"]
    assert fake_openai.calls == []


def test_generic_portuguese_only_is_never_translated_automatically(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    movie(media, "GenericEmb", [stream(2, "subrip", "por", title="Português")], subs=(".en.srt",))
    movie(
        media,
        "European",
        [stream(2, "subrip", "por", title="Português (Portugal)")],
        subs=(".en.srt",),
    )
    scan_all(api)
    generic = find(api, "GenericEmb")
    assert generic["coverage_status"] == "GENERIC_PT" and generic["translate_status"] == "SKIP"
    european = find(api, "European")
    assert european["coverage_status"] == "GENERIC_PT"
    assert "European Portuguese" in european["coverage_reason"]
    batch = plan_batch(api)
    assert batch["totals"]["eligible"] == 0 and batch["totals"]["review"] == 2
    plan = plan_single(api, library_source(subtitle(api, "GenericEmb")))
    assert not plan["executable"] and plan["override_available"]
    assert fake_openai.calls == []


def test_english_only_with_successful_probe_is_eligible(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    movie(
        media,
        "EnglishOnly",
        [stream(2, "subrip", "eng"), stream(3, "subrip", "spa")],
        subs=(".en.srt",),
    )
    scan_all(api)
    item = find(api, "EnglishOnly")
    assert item["coverage_status"] == "NEEDS_TRANSLATION"
    assert item["coverage_action"] == "translate" and item["translate_status"] == "TRANSLATE"
    batch = plan_batch(api)
    assert batch["totals"]["eligible"] == 1 and batch["totals"]["est_cost_usd"] > 0
    job_id = start(api, batch)
    api.run_jobs()
    assert job(api, job_id)["status"] == "completed"
    assert fake_openai.calls  # paid work happens only here
    assert (media / "movies" / "EnglishOnly (2020)" / "EnglishOnly.pt-BR.srt").exists()


def test_embedded_english_only_recommends_extraction(media: Path, api: Api) -> None:
    movie(media, "EmbeddedEnglish", [stream(2, "subrip", "eng")])
    scan_all(api)
    item = find(api, "EmbeddedEnglish")
    assert item["coverage_status"] == "NEEDS_EXTRACTION"
    assert item["coverage_action"] == "extract_en" and item["translate_status"] == "SKIP"
    assert item["extract_status"] == "ELIGIBLE"


def test_failed_ffprobe_never_authorizes_paid_translation(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    video = movie(media, "Broken", subs=(".en.srt",))
    video.write_text('{"error": "corrupt"}')
    scan_all(api)
    item = find(api, "Broken")
    assert item["coverage_status"] == "PROBE_FAILED" and item["coverage_action"] == "refresh"
    # The dashboard's "Discovery incomplete" count and its link agree.
    assert summary(api)["discovery_incomplete"] == 1
    assert names(listing(api, discovery_incomplete=True)) == {"Broken"}
    assert item["translate_status"] == "SKIP"
    batch = plan_batch(api)
    assert batch["totals"]["eligible"] == 0 and batch["totals"]["discovery"] == 1
    assert any("not inspected yet or could not be inspected" in w for w in batch["warnings"])
    single = plan_single(api, library_source(subtitle(api, "Broken")))
    assert not single["executable"] and single["entries"][0]["coverage"]["status"] == "PROBE_FAILED"
    assert fake_openai.calls == []


def test_unprobed_media_requires_discovery(
    media: Path, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    movie(media, "Unprobed", [stream(2, "subrip", "por", title=BR_TITLE)], subs=(".en.srt",))
    movie(media, "NoSource", [stream(2, "subrip", "spa")])
    scan_all(api, coverage=False)
    item = find(api, "Unprobed")
    assert item["coverage_status"] == "NOT_INSPECTED" and item["coverage_action"] == "discover"
    assert item["translate_status"] == "SKIP"
    assert "not been inspected" in item["translate_reason"]
    # Without an English source the CLI reason stands; discovery would not change it.
    no_source = find(api, "NoSource")
    assert no_source["coverage_status"] == "NOT_INSPECTED"
    assert no_source["translate_reason"] == "No recognized English subtitle"
    assert names(listing(api, not_inspected=True)) == {"Unprobed", "NoSource"}
    assert summary(api)["discovery_incomplete"] == 2
    assert names(listing(api, discovery_incomplete=True)) == {"Unprobed", "NoSource"}

    # Beyond the per-plan probe budget, items are skipped instead of probed in-request.
    monkeypatch.setattr(planning, "PLAN_PROBE_LIMIT", 0)
    skipped = plan_batch(api)
    assert entry_for(skipped, "Unprobed")["coverage"]["status"] == "NOT_INSPECTED"
    assert entry_for(skipped, "NoSource")["reason"] == "No recognized English subtitle"
    assert skipped["totals"]["discovery"] == 1 and skipped["totals"]["eligible"] == 0

    # Within the budget, the plan inspects the video and finds the PT-BR track.
    monkeypatch.setattr(planning, "PLAN_PROBE_LIMIT", 25)
    probed = plan_batch(api)
    assert entry_for(probed, "Unprobed")["coverage"]["status"] == "PT_BR"


def test_default_ptbr_track_shown_is_the_one_extracted(media: Path, api: Api) -> None:
    movie(
        media,
        "TwoTracks",
        [
            stream(2, "ass", "por", title=BR_TITLE),
            stream(3, "subrip", "pob"),
            stream(4, "subrip", "por", title="Português (Brasil) SDH", hi=True),
        ],
    )
    scan_all(api)
    item = find(api, "TwoTracks")
    shown = [t["stream_index"] for t in detail(api, item)["embedded"] if t["ptbr_selected"]]
    plan = api.post(
        "/api/plans/extraction",
        json={"library": "movies", "item_ids": [item["id"]], "language": "pt-BR"},
    ).json()
    (entry,) = plan["entries"]
    assert shown == [3] and entry["track"]["stream_index"] == 3
    assert (
        entry["track"]["selection"] == "default" and entry["output_name"] == "TwoTracks.pt-BR.srt"
    )


def test_hi_res_labelled_tracks_are_standard_end_to_end(media: Path, api: Api) -> None:
    movie(media, "EnglishLabel", [stream(2, "subrip", "eng", title="English Hi-Res")])
    movie(media, "BrazilLabel", [stream(2, "subrip", "por", title="Português (Brasil) Hi-Res")])
    movie(media, "RealHi", [stream(2, "subrip", "eng", title="English Hi-Res", hi=True)])
    scan_all(api)
    english = find(api, "EnglishLabel")
    assert (
        english["coverage_status"] == "NEEDS_EXTRACTION" and english["extract_status"] == "ELIGIBLE"
    )
    (track_data,) = detail(api, english)["embedded"]
    assert track_data["selected"] and not track_data["is_sdh"]
    brazil = find(api, "BrazilLabel")
    assert brazil["coverage_status"] == "PT_BR" and brazil["coverage_action"] == "extract_pt_br"
    assert detail(api, brazil)["embedded"][0]["ptbr_selected"]
    real = find(api, "RealHi")
    assert real["extract_status"] != "ELIGIBLE"
    assert detail(api, real)["embedded"][0]["normalized"]["variant"] == "sdh"


def test_multiple_videos_are_evaluated_individually(media: Path, api: Api) -> None:
    partial = media / "movies" / "Multi (2020)"
    fake_video(partial / "Multi.mkv", [stream(2, "subrip", "por", title=BR_TITLE)])
    fake_video(partial / "Multi.mp4", [stream(1, "mov_text", "eng")])
    write_srt(partial / "Multi.en.srt")
    full = media / "movies" / "MultiFull (2020)"
    fake_video(full / "MultiFull.mkv", [stream(2, "subrip", "pob")])
    fake_video(full / "MultiFull.mp4", [stream(1, "mov_text", "por", title="Brazilian Portuguese")])
    write_srt(full / "MultiFull.en.srt")
    scan_all(api)

    item = find(api, "Multi (2020)")
    assert item["coverage_status"] == "PT_BR_PARTIAL" and item["translate_status"] == "SKIP"
    videos = {v["video"]: v for v in detail(api, item)["coverage"]["videos"]}
    assert videos["Multi.mkv"]["pt_br"] == "embedded" and videos["Multi.mp4"]["pt_br"] is None
    assert find(api, "MultiFull")["coverage_status"] == "PT_BR"
    counts = summary(api)
    assert counts["ptbr_effective"] == 1 and counts["ptbr_embedded"] == 1
    assert counts["ptbr_external"] == 0 and counts["ptbr_both"] == 0


def test_contradictory_metadata_requires_review_and_blocks_english_extraction(
    media: Path, api: Api
) -> None:
    movie(media, "Conflict", [stream(2, "subrip", "eng", title=BR_TITLE)], subs=(".en.srt",))
    scan_all(api)
    item = find(api, "Conflict")
    assert item["coverage_status"] == "AMBIGUOUS" and item["translate_status"] == "SKIP"
    (data,) = detail(api, item)["embedded"]
    assert data["normalized"]["conflict"] and not data["eligible"]
    assert data["ineligible_reason"] == "conflicting language metadata"


def test_other_target_languages_are_unaffected(media: Path, api: Api) -> None:
    movie(media, "Covered", [stream(2, "subrip", "por", title=BR_TITLE)], subs=(".en.srt",))
    scan_all(api)
    plan = plan_single(api, library_source(subtitle(api, "Covered")), target_lang="es")
    assert plan["executable"] and plan["entries"][0]["status"] == "TRANSLATE"
    assert "coverage" not in plan["entries"][0] and not plan["coverage_policy"]


# ---------------------------------------------------------------- batch cost


def test_skipped_items_add_no_cost_and_make_no_requests(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    episode(media, "S01E01", PRODUCTION_STREAMS, subs=(".en.srt",))
    episode(media, "S01E02", PRODUCTION_STREAMS, subs=(".en.srt",))
    episode(media, "S01E03", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    batch = plan_batch(api, "tv")
    eligible = [e for e in batch["entries"] if e["status"] == "TRANSLATE"]
    assert [e["label"].split("/")[-1].split(".")[2] for e in eligible] == ["S01E03"]
    assert batch["totals"]["est_cost_usd"] == pytest.approx(eligible[0]["est_cost_usd"])
    assert all(not e.get("est_cost_usd") for e in batch["entries"] if e["status"] != "TRANSLATE")
    job_id = start(api, batch)
    api.run_jobs()
    result = job(api, job_id)
    done = [i for i in result["items"] if i["status"] == "done"]
    assert len(done) == 1 and "S01E03" in done[0]["label"]
    assert result["coverage_skips"] == 2
    assert len(fake_openai.calls) == done[0]["batches_total"]
    assert result["cost_usd"] == pytest.approx(done[0]["cost_usd"])


def test_batch_has_no_blanket_override(media: Path, api: Api, fake_openai: FakeOpenAI) -> None:
    movie(media, "Covered", [stream(2, "subrip", "por", title=BR_TITLE)], subs=(".en.srt",))
    scan_all(api)
    response = api.post(
        "/api/plans/batch-translation",
        json={
            "library": "movies",
            "all_matching": {},
            "model": "gpt-4.1-mini",
            "batch_size": 4,
            "override_existing": True,
        },
    )
    if response.status_code == 201:
        assert entry_for(response.json(), "Covered")["status"] == "SKIP"
    else:
        assert response.status_code == 422
    assert fake_openai.calls == []


# ---------------------------------------------------------------- execution revalidation


def test_target_track_added_after_planning_skips_paid_work(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    first = movie(media, "First", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    movie(media, "Second", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    batch = plan_batch(api)
    assert batch["totals"]["eligible"] == 2
    job_id = start(api, batch)
    # A version of the video with an embedded PT-BR track replaces the old one.
    fake_video(first, [stream(2, "subrip", "eng"), stream(3, "subrip", "por", title=BR_TITLE)])
    api.run_jobs()
    result = job(api, job_id)
    statuses = {i["label"].split(" (")[0]: i for i in result["items"]}
    assert statuses["First"]["status"] == "skipped"
    assert statuses["First"]["reason"].startswith("COVERAGE: Existing target-language coverage")
    assert statuses["Second"]["status"] == "done"
    assert len(fake_openai.calls) == statuses["Second"]["batches_total"]
    assert not (first.parent / "First.pt-BR.srt").exists()
    assert result["coverage_skips"] == 1
    assert any("no OpenAI request" in e["message"] for e in result["events"])


def test_paused_job_is_revalidated_on_resume_and_keeps_its_checkpoint(
    media: Path, api: Api, config: Any, fake_openai: FakeOpenAI
) -> None:
    video = movie(media, "Paused", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    plan = plan_single(api, library_source(subtitle(api, "Paused")), batch_size=2)
    job_id = start(api, plan)
    fake_openai.hook = lambda n, _kw: n == 2 and api.post(f"/api/jobs/{job_id}/pause")
    api.run_jobs()
    paused = job(api, job_id)
    assert paused["status"] == "paused" and len(fake_openai.calls) == 2
    checkpoints = sorted(p.name for p in config.checkpoint_dir.iterdir())
    assert checkpoints
    cost = paused["cost_usd"]

    fake_video(video, [stream(2, "subrip", "eng"), stream(3, "subrip", "pob")])
    fake_openai.hook = None
    assert api.post(f"/api/jobs/{job_id}/resume", json={}).status_code == 200
    api.run_jobs()
    resumed = job(api, job_id)
    (item,) = resumed["items"]
    assert item["status"] == "skipped" and item["reason"].startswith("COVERAGE:")
    assert len(fake_openai.calls) == 2  # nothing after the resume
    assert resumed["cost_usd"] == pytest.approx(cost)
    assert sorted(p.name for p in config.checkpoint_dir.iterdir()) == checkpoints


def test_retry_of_a_failed_item_is_revalidated(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    video = movie(media, "Retry", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    fake_openai.script = [lambda _payload: []] * 20  # wrong entry count: the file fails
    job_id = start(api, plan_single(api, library_source(subtitle(api, "Retry"))))
    api.run_jobs()
    failed = job(api, job_id)
    assert failed["items"][0]["status"] == "failed" and "retry" in failed["actions"]
    calls = len(fake_openai.calls)

    fake_video(video, [stream(2, "subrip", "eng"), stream(3, "subrip", "por", title=BR_TITLE)])
    fake_openai.script = []
    assert api.post(f"/api/jobs/{job_id}/retry", json={}).status_code == 200
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] == "skipped" and item["reason"].startswith("COVERAGE:")
    assert len(fake_openai.calls) == calls


def test_jobs_stored_by_the_previous_version_are_revalidated(
    media: Path, api: Api, config: Any, fake_openai: FakeOpenAI
) -> None:
    video = movie(media, "Legacy", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    job_id = start(api, plan_single(api, library_source(subtitle(api, "Legacy"))))
    # The previous version stored only these parameters (no override, no language).
    import json

    with sqlite3.connect(config.db_path) as conn:
        (raw,) = conn.execute("SELECT params_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
        params = {
            k: v for k, v in json.loads(raw).items() if k in ("settings", "library", "destination")
        }
        conn.execute("UPDATE jobs SET params_json = ? WHERE id = ?", (json.dumps(params), job_id))
    fake_video(video, [stream(2, "subrip", "eng"), stream(3, "subrip", "por", title=BR_TITLE)])
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] == "skipped" and item["reason"].startswith("COVERAGE:")
    assert fake_openai.calls == []


def test_stale_probe_cache_is_revalidated_before_paid_work(
    media: Path, api: Api, config: Any, fake_openai: FakeOpenAI
) -> None:
    video = movie(media, "Stale", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    # The file changes but the cache identity still matches: the cache is stale.
    fake_video(video, [stream(2, "subrip", "eng"), stream(3, "subrip", "por", title=BR_TITLE)])
    info = video.stat()
    with sqlite3.connect(config.db_path) as conn:
        changed = conn.execute(
            "UPDATE probe_cache SET size = ?, mtime_ns = ? WHERE path = ?",
            (info.st_size, info.st_mtime_ns, str(video)),
        ).rowcount
    assert changed == 1
    plan = plan_single(api, library_source(subtitle(api, "Stale")))
    assert plan["executable"]  # planning trusted the (stale) cache
    job_id = start(api, plan)
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] == "skipped" and item["reason"].startswith("COVERAGE:")
    assert fake_openai.calls == []


def test_plans_created_before_the_policy_cannot_run(
    media: Path, api: Api, fake_openai: FakeOpenAI, monkeypatch: pytest.MonkeyPatch
) -> None:
    movie(media, "Plain", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    with monkeypatch.context() as patch:
        patch.setattr(planning, "PLAN_VERSION", 1)
        old_single = plan_single(api, library_source(subtitle(api, "Plain")))
        old_batch = plan_batch(api)
    for old in (old_single, old_batch):
        assert old["executable"] and old["version"] == 1
        refused = api.confirm(old)
        assert refused.status_code == 409
        assert "before existing-subtitle checks" in refused.json()["detail"]
    assert api.get("/api/jobs", params={"type": "translate"}).json()["total"] == 0
    assert fake_openai.calls == []


def test_individual_override_requires_explicit_confirmation(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    movie(media, "Covered", [stream(2, "subrip", "por", title=BR_TITLE)], subs=(".en.srt",))
    scan_all(api)
    source = library_source(subtitle(api, "Covered"))
    plain = plan_single(api, source)
    assert not plain["executable"] and plain["override_available"]

    override = plan_single(api, source, override_existing=True)
    assert override["executable"] and override["override"]["status"] == "PT_BR"
    assert override["override"]["evidence"][0]["stream_index"] == 2
    assert any("retranslates anyway" in w for w in override["warnings"])
    refused = confirm(api, override)
    assert refused.status_code == 409 and "override" in refused.json()["detail"]
    assert api.get("/api/jobs", params={"type": "translate"}).json()["total"] == 0

    accepted = confirm(api, override, override_confirmed=True)
    assert accepted.status_code == 201, accepted.text
    api.run_jobs()
    result = job(api, accepted.json()["job"]["id"])
    assert result["status"] == "completed", result
    assert fake_openai.calls
    assert result["params"]["override"]["evidence_keys"]
    assert any("override confirmed" in e["message"] for e in result["events"])
    assert (media / "movies" / "Covered (2020)" / "Covered.pt-BR.srt").exists()


def test_override_is_void_when_new_target_coverage_appears(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    movie(media, "Covered", [stream(2, "subrip", "por", title=BR_TITLE)], subs=(".en.srt",))
    scan_all(api)
    plan = plan_single(api, library_source(subtitle(api, "Covered")), override_existing=True)
    response = confirm(api, plan, override_confirmed=True)
    assert response.status_code == 201
    write_srt(media / "movies" / "Covered (2020)" / "Covered.pt-BR.sdh.srt")  # new evidence
    api.run_jobs()
    (item,) = job(api, response.json()["job"]["id"])["items"]
    assert item["status"] == "skipped"
    assert "changed since the retranslation override" in item["reason"]
    assert fake_openai.calls == []


def test_manual_upload_is_preserved_without_coverage_claims(
    api: Api, fake_openai: FakeOpenAI
) -> None:
    response = api.client.post(
        "/api/uploads",
        files={"file": ("Clip.en.srt", srt_text(["One.", "Two."]).encode(), "text/plain")},
        headers=api._headers(None),
    )
    assert response.status_code == 201, response.text
    plan = plan_single(
        api,
        {"source_type": "upload", "upload_id": response.json()["upload_id"]},
        destination="download_only",
    )
    assert plan["executable"] and not plan["coverage_policy"]
    assert any("not evaluated" in note for note in plan["notes"])
    job_id = start(api, plan)
    api.run_jobs()
    (item,) = job(api, job_id)["items"]
    assert item["status"] == "done" and item["output_name"] == "Clip.pt-BR.srt"
    assert fake_openai.calls


def test_nas_unavailable_keeps_existing_safeguards(
    media: Path, api: Api, config: Any, fake_openai: FakeOpenAI
) -> None:
    movie(media, "Film", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    scan_all(api)
    source = library_source(subtitle(api, "Film"))
    job_id = start(api, plan_single(api, source))
    write_mountinfo(config.mountinfo_path, media, source="//other.nas/share")
    api.run_jobs()
    stopped = job(api, job_id)
    assert stopped["status"] in ("interrupted", "failed", "paused"), stopped["status"]
    assert fake_openai.calls == []
    assert not (media / "movies" / "Film (2020)" / "Film.pt-BR.srt").exists()
    refused = api.post(
        "/api/plans/translation",
        json={
            "model": "gpt-4.1-mini",
            "source_lang": "en",
            "target_lang": "pt-BR",
            "batch_size": 4,
            "destination": "alongside",
            **source,
        },
    )
    assert refused.status_code == 400 and "unavailable" in refused.json()["detail"]
    extraction = api.post(
        "/api/plans/extraction", json={"library": "movies", "all_matching": {}, "language": "pt-BR"}
    )
    assert extraction.status_code == 400

    write_mountinfo(config.mountinfo_path, media)
    action = "resume" if "resume" in stopped["actions"] else "retry"
    assert api.post(f"/api/jobs/{job_id}/{action}", json={}).status_code == 200
    api.run_jobs()
    assert job(api, job_id)["status"] == "completed"


def test_interrupted_job_resume_revalidates_coverage_and_keeps_checkpoints(
    media: Path, config: Any, tmp_path: Path, fake_probe: None
) -> None:
    from subtitle_web.db import Database

    video = movie(media, "Resume", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    snapshot = tmp_path / "at-crash.db"

    def crash_on_second_request(n: int, _kw: dict) -> None:
        if n == 2:
            Database(config.db_path).backup_to(snapshot)
            raise SimulatedCrash

    first = FakeOpenAI(hook=crash_on_second_request)
    with make_client(config, first) as client:
        api = Api(client)
        api.login()
        scan_all(api)
        job_id = start(api, plan_single(api, library_source(subtitle(api, "Resume"))))
        with pytest.raises(SimulatedCrash):
            api.run_jobs()

    for suffix in ("", "-wal", "-shm"):
        Path(f"{config.db_path}{suffix}").unlink(missing_ok=True)
    snapshot.rename(config.db_path)
    checkpoints_before = sorted(p.name for p in config.checkpoint_dir.iterdir())
    assert checkpoints_before  # batch 1 was checkpointed before the crash

    # While the application was down, an embedded PT-BR track appeared.
    fake_video(video, [stream(2, "subrip", "eng"), stream(3, "subrip", "pob")])
    os.utime(video.parent)

    second = FakeOpenAI()
    with make_client(config, second) as client:
        api = Api(client)
        api.login()
        interrupted = job(api, job_id)
        assert interrupted["status"] == "interrupted" and interrupted["needs_uncertain_ack"]
        cost_before = interrupted["cost_usd"]
        accepted = api.post(f"/api/jobs/{job_id}/resume", json={"acknowledge_uncertain": True})
        assert accepted.status_code == 200, accepted.text
        api.run_jobs()
        result = job(api, job_id)
        (item,) = result["items"]
        assert item["status"] == "skipped" and item["reason"].startswith("COVERAGE:")
        assert second.calls == []
        assert result["cost_usd"] == pytest.approx(cost_before)  # history is kept
    assert sorted(p.name for p in config.checkpoint_dir.iterdir()) == checkpoints_before
    assert not (video.parent / "Resume.pt-BR.srt").exists()


# ---------------------------------------------------------------- PT-BR extraction (real ffmpeg)


@pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe required")
def test_real_ffprobe_production_metadata_and_ptbr_extraction(
    media: Path, api: Api, fake_openai: FakeOpenAI, real_probe: None, tmp_path: Path
) -> None:
    season = media / "tv" / SHOW / "Season 01"
    stem = "Sample.Show.S01E02.720p.WEB.x264-GROUP"
    video = make_real_video(
        season / f"{stem}.mkv",
        [
            {"texts": ["Group intro."], "lang": "eng", "title": "ReleaseGroup - tagline"},
            {"texts": ["[door creaks] Hello, class."], "lang": "eng", "title": "SDH"},
            {"texts": ["Olá, turma.", "Bom dia, pessoal."], "lang": "por", "title": BR_TITLE},
            {
                "texts": ["Comentário do diretor."],
                "lang": "por",
                "title": "Português",
                "comment": True,
            },
        ],
        tmp_path / "work",
    )
    english = write_srt(season / f"{stem}.en.srt", ["Hello, class.", "Good morning."])
    video_hash, english_hash = sha256(video), sha256(english)
    scan_all(api)

    item = find(api, "S01E02", "tv")
    assert item["coverage_status"] == "PT_BR" and item["coverage_action"] == "extract_pt_br"
    tracks = detail(api, item)["embedded"]
    by_title = {t["title"]: t for t in tracks}
    assert by_title[BR_TITLE]["normalized"]["language"] == "pt-BR"  # accents survive ffprobe
    assert by_title["SDH"]["normalized"]["sdh"]
    assert by_title["Português"]["disposition"]["comment"] == 1  # read by the web prober
    assert by_title["Português"]["normalized"]["variant"] == "commentary"
    assert not plan_single(api, library_source(subtitle(api, "S01E02", "tv")))["executable"]

    response = api.post(
        "/api/plans/extraction",
        json={"library": "tv", "item_ids": [item["id"]], "language": "pt-BR"},
    )
    assert response.status_code == 201, response.text
    job_id = start(api, response.json())
    api.run_jobs()
    result = job(api, job_id)
    assert result["status"] == "completed", result
    assert not result["paid"] and not result["cost_usd"]
    (done,) = result["items"]
    assert done["validation"]["passed"]
    output = season / f"{stem}.pt-BR.srt"
    text = output.read_text(encoding="utf-8")
    assert "Olá, turma." in text and "Bom dia, pessoal." in text
    assert "Comentário" not in text and "Hello" not in text
    assert sha256(video) == video_hash and sha256(english) == english_hash
    assert fake_openai.calls == []

    refreshed = find(api, "S01E02", "tv")
    assert refreshed["ptbr_external"] and refreshed["ptbr_embedded"]
    assert summary(api, "tv")["ptbr_effective"] == 1  # one episode, counted once
    again = api.post(
        "/api/plans/extraction",
        json={"library": "tv", "item_ids": [item["id"]], "language": "pt-BR"},
    ).json()
    assert again["totals"]["would_extract"] == 0
    assert again["entries"][0]["reason"].startswith(PtBrSkipReason.HAS_EXTERNAL)


@pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe required")
def test_ptbr_extraction_never_overwrites(
    media: Path, api: Api, fake_openai: FakeOpenAI, real_probe: None, tmp_path: Path
) -> None:
    directory = media / "movies" / "Real (2020)"
    make_real_video(
        directory / "Real.mkv",
        [{"texts": ["Olá."], "lang": "por", "title": "Brazilian Portuguese"}],
        tmp_path / "work",
    )
    scan_all(api)
    item = find(api, "Real")
    plan = api.post(
        "/api/plans/extraction",
        json={"library": "movies", "item_ids": [item["id"]], "language": "pt-BR"},
    ).json()
    assert plan["totals"]["would_extract"] == 1
    job_id = start(api, plan)
    existing = write_srt(directory / "Real.pt-BR.srt", ["Someone else's subtitle."])
    before = sha256(existing)
    api.run_jobs()
    (entry,) = job(api, job_id)["items"]
    assert entry["status"] == "skipped", entry
    assert sha256(existing) == before
    assert fake_openai.calls == []


@pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe required")
def test_explicit_ptbr_sdh_extraction_uses_an_attribute_filename(
    media: Path, api: Api, real_probe: None, tmp_path: Path
) -> None:
    directory = media / "movies" / "Access (2020)"
    make_real_video(
        directory / "Access.mkv",
        [
            {
                "texts": ["[música] Olá."],
                "lang": "por",
                "title": "Português (Brasil) SDH",
                "hearing_impaired": True,
            }
        ],
        tmp_path / "work",
    )
    scan_all(api)
    item = find(api, "Access")
    default = api.post(
        "/api/plans/extraction",
        json={"library": "movies", "item_ids": [item["id"]], "language": "pt-BR"},
    ).json()
    assert default["totals"]["would_extract"] == 0  # SDH is never chosen implicitly
    explicit = api.post(
        "/api/plans/extraction",
        json={
            "library": "movies",
            "item_ids": [item["id"]],
            "language": "pt-BR",
            "track_overrides": {str(item["id"]): {"Access.mkv": 0}},
        },
    ).json()
    (entry,) = explicit["entries"]
    assert entry["status"] == "would_extract" and entry["output_name"] == "Access.pt-BR.sdh.srt"
    job_id = start(api, explicit)
    api.run_jobs()
    assert job(api, job_id)["status"] == "completed"
    assert "[música] Olá." in (directory / "Access.pt-BR.sdh.srt").read_text(encoding="utf-8")


# ---------------------------------------------------------------- upgrade / migration


def test_upgrade_backfills_coverage_without_rescan_or_probing(
    media: Path, config: Any, fake_probe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    movie(
        media,
        "Legacy",
        [stream(2, "subrip", "eng"), stream(3, "subrip", "por", title=BR_TITLE)],
        subs=(".en.srt",),
    )
    with make_client(config, FakeOpenAI()) as client:
        api = Api(client)
        api.login()
        scan_all(api)

    # Recreate the previous release's database: no coverage columns, no
    # dispositions in stored tracks, the external-only CLI decision.
    import json

    with sqlite3.connect(config.db_path) as conn:
        conn.execute("DROP INDEX media_items_coverage")
        for column in (
            "coverage_status",
            "coverage_action",
            "ptbr_external",
            "ptbr_embedded",
            "generic_pt",
            "coverage_json",
        ):
            conn.execute(f"ALTER TABLE media_items DROP COLUMN {column}")
        for row_id, embedded in conn.execute(
            "SELECT id, embedded_json FROM media_items"
        ).fetchall():
            tracks = [
                {k: v for k, v in t.items() if k != "disposition"} for t in json.loads(embedded)
            ]
            conn.execute(
                "UPDATE media_items SET embedded_json = ?, translate_status = 'TRANSLATE', "
                "translate_reason = 'legacy' WHERE id = ?",
                (json.dumps(tracks), row_id),
            )

    probes: list[Path] = []

    def no_probe(video: Path):
        probes.append(video)
        raise AssertionError("startup must not probe media")

    from subtitle_web.engine import library as web_library

    monkeypatch.setattr(web_library, "probe_subtitle_streams", no_probe)
    with make_client(config, FakeOpenAI()) as client:
        api = Api(client)
        api.login()
        item = find(api, "Legacy")
        assert item["coverage_status"] == "PT_BR" and item["translate_status"] == "SKIP"
        assert summary(api)["ptbr_embedded"] == 1
    assert probes == []


_NEW_COLUMNS = (
    "coverage_status",
    "coverage_action",
    "ptbr_external",
    "ptbr_embedded",
    "generic_pt",
    "coverage_json",
)


def _snapshot(path: Path) -> dict[str, list[tuple]]:
    """Every table's rows over the previous release's columns."""
    with sqlite3.connect(path) as conn:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        result = {}
        for table in sorted(tables):
            columns = [
                r[1]
                for r in conn.execute(f"PRAGMA table_info({table})")
                if r[1] not in _NEW_COLUMNS
            ]
            result[table] = conn.execute(
                f"SELECT {', '.join(columns)} FROM {table} ORDER BY rowid"
            ).fetchall()
    return result


def test_additive_migration_is_repeatable_and_preserves_records(
    media: Path, config: Any, fake_probe: None
) -> None:
    from subtitle_web.db import SCHEMA_VERSION, Database

    movie(media, "Kept", [stream(2, "subrip", "eng")], subs=(".en.srt",))
    with make_client(config, FakeOpenAI()) as client:
        api = Api(client)
        api.login()
        scan_all(api)
        api.services.db.set_settings({"default_model": "gpt-4.1-nano", "page_size": 100})
        plan_single(api, library_source(subtitle(api, "Kept")))

    # The previous release's database: same data, none of the additive columns.
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("DROP INDEX media_items_coverage")
        for column in _NEW_COLUMNS:
            conn.execute(f"ALTER TABLE media_items DROP COLUMN {column}")
    before = _snapshot(config.db_path)
    assert before["jobs"] and before["plans"] and before["media_items"] and before["settings"]

    for _ in range(3):  # every start migrates; repeating must be harmless
        Database(config.db_path)
    with sqlite3.connect(config.db_path) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(media_items)")}
        versions = [r[0] for r in conn.execute("SELECT version FROM schema_version")]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert set(_NEW_COLUMNS) <= columns
    assert versions == [SCHEMA_VERSION]  # unchanged: the previous image still opens it
    assert _snapshot(config.db_path) == before

    with make_client(config, FakeOpenAI()) as client:  # startup backfill on the old rows
        api = Api(client)
        api.login()
        assert find(api, "Kept")["coverage_status"] == "NEEDS_TRANSLATION"
        assert api.services.db.get_setting("default_model") == "gpt-4.1-nano"
