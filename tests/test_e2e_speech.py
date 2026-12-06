"""Browser acceptance of Advanced Speech Verification (v1.4.1).

Run with ``uv run pytest -m e2e tests/test_e2e_speech.py``. Analyses are real
(FFsubsync on the synthetic clip); the real speech worker runs in a thread on
a temporary spool with the stand-in recognizer of ``speech_fakes.py``, which
"hears" the clip's known dialogue (moved in one sample to model a part with
other timing). Set ``ST_SHOTS=/some/dir`` to capture screenshots (light and
dark, desktop and phone); keep them out of the repository.
"""

from __future__ import annotations

import os
import re
from dataclasses import replace

import pytest

from subtitle_web.config import SpeechConfig
from subtitle_web.speech.runtime import SpeechRuntime

from . import speech_fakes
from .sync_fixtures import make_video, srt_bytes
from .test_e2e_autosync import Env, close_dialogs, expect, is_focused, open_auto_sync, sha, tab_to
from .test_e2e_localized import login, shot

pytestmark = [pytest.mark.e2e]

SCALE = 25 / (24000 / 1001)


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory):
    base = tmp_path_factory.mktemp("speech-e2e")
    environment = Env(base)
    movies = environment.movies
    for name, files in {
        "Speech Check (2022)": {"Speech Check.en.srt": srt_bytes(offset=-2.0)},
        "Speech Cut (2022)": {"Speech Cut.en.srt": srt_bytes(offset=-2.0)},
        "Speech Batch (2022)": {"Speech Batch.en.srt": srt_bytes(offset=-2.5)},
        "Speech Ref (2022)": {
            "Speech Ref.pt-BR.srt": srt_bytes(scale=SCALE, offset=-3.2, crlf=True),
            "Speech Ref.en.srt": srt_bytes(scale=SCALE, offset=-3.2),
        },
    }.items():
        folder = movies / name
        make_video(folder / f"{name.split(' (')[0]}.mkv")
        for filename, data in files.items():
            (folder / filename).write_bytes(data)
    patcher = pytest.MonkeyPatch()
    (base / "speech").mkdir()
    spool, fake, stop = speech_fakes.install(patcher, base / "speech")
    services = environment.services
    services.speech.config = replace(
        services.speech.config, speech=SpeechConfig(enabled=True, spool_dir=spool)
    )
    services.speech.runtime = SpeechRuntime(spool)
    environment.fake = fake
    try:
        yield environment
    finally:
        stop()
        patcher.undo()
        environment.server.stop()


@pytest.fixture(scope="module")
def browser():
    from .test_e2e_autosync import playwright_api

    with playwright_api.sync_playwright() as p:
        try:
            instance = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - browsers not installed
            pytest.skip(f"Chromium is not available: {exc}")
        yield instance
        instance.close()


@pytest.fixture
def page(browser, env: Env):
    context, page, errors = login(browser, env)
    yield page
    context.close()
    assert errors == []


def analyzed(page, env: Env, query: str, filename: str):
    open_auto_sync(page, env, "movies", query, filename)
    dialog = page.locator("dialog").last
    dialog.locator(".choice").filter(has_text="Audio 1 · eng").click()
    page.click("[data-sync-analyze]")
    expect(dialog.locator("[data-sync-result][data-outcome=candidate]")).to_be_visible(
        timeout=120_000
    )
    return dialog


def run_verification(page, dialog) -> None:
    panel = dialog.locator("[data-speech]")
    panel.locator("[data-speech-run-btn]").click()
    expect(panel.locator("[data-speech-latest], [data-speech-progress]").first).to_be_visible(
        timeout=30_000
    )
    expect(dialog.locator("[data-speech-latest]")).to_be_visible(timeout=120_000)


def test_supported_result_is_shown_and_grants_nothing(page, env: Env) -> None:
    env.fake.shift_ms = {}
    target = env.movies / "Speech Check (2022)" / "Speech Check.en.srt"
    before = sha(target)
    dialog = analyzed(page, env, "Speech Check", target.name)
    panel = dialog.locator("[data-speech]")
    expect(panel).to_have_attribute("data-speech-status", "not_evaluated")
    expect(panel).to_contain_text("Advanced speech verification")
    expect(panel.locator("[data-speech-run-btn]")).to_have_text(
        re.compile("Run advanced verification")
    )
    expect(dialog.locator("[data-sync-apply]")).to_be_enabled()
    shot(page, "speech-01-available-desktop-light", dialog)
    # Keyboard: the run button is reachable and starts the job.
    tab_to(page, "[data-speech-run-btn]")
    assert is_focused(page, "[data-speech-run-btn]")
    page.keyboard.press("Enter")
    expect(dialog.locator("[data-speech-latest]")).to_be_visible(timeout=120_000)
    expect(panel).to_have_attribute("data-speech-status", "supported")
    expect(panel).to_contain_text("Supported by sampled dialogue")
    expect(panel).to_contain_text("does not approve, unblock")
    expect(panel.locator(".spv-seg")).to_have_count(5)
    expect(panel.locator(".spv-seg").first).to_have_attribute(
        "aria-label", re.compile(r"Sample 1, 0:00:0\d: Consistent")
    )
    expect(panel.locator("[data-speech-windows] tbody tr")).to_have_count(5)
    expect(panel.locator("[data-speech-window='1']")).to_contain_text(
        re.compile(r"0:00:0\d – 0:00:3\d")
    )
    assert float(panel.locator(".spv-seg").first.get_attribute("data-w")) > 10  # 30 s of 3 min
    expect(panel.locator("[data-speech-timeline] .loc-legend")).to_contain_text("Consistent (5)")
    expect(panel.locator("[data-stat=speech-windows]")).to_have_text("5")
    # Nothing new is allowed: the same apply button as before the verification.
    expect(dialog.locator("[data-sync-apply]")).to_be_enabled()
    expect(dialog.locator("[data-sync-apply]")).to_have_text(re.compile("Apply with backup"))
    expect(dialog.locator(".results-meta")).to_contain_text("Speech")
    shot(page, "speech-02-supported-desktop-light", dialog)
    panel.locator("[data-speech-evidence] summary").click()
    expect(panel.locator(".speech-lines li").first).to_contain_text("heard")
    shot(page, "speech-03-evidence-desktop-light", dialog)
    assert sha(target) == before


def test_mismatch_blocks_replacement_in_the_browser(page, env: Env, browser) -> None:
    env.fake.shift_ms = {2: 3000}
    target = env.movies / "Speech Cut (2022)" / "Speech Cut.en.srt"
    before = sha(target)
    dialog = analyzed(page, env, "Speech Cut", target.name)
    run_verification(page, dialog)
    panel = dialog.locator("[data-speech]")
    expect(panel).to_have_attribute("data-speech-status", "mismatch")
    expect(panel).to_contain_text("Replacement not offered")
    expect(panel.locator("[data-speech-window='3']")).to_have_attribute("data-state", "mismatch")
    expect(dialog.locator("[data-sync-apply]")).to_be_disabled()
    expect(dialog.locator("[data-sync-download]")).to_have_attribute("href", re.compile("download"))
    shot(page, "speech-04-mismatch-desktop-light", dialog)
    # Dark theme and phone width show the same state.
    for theme, width, height, name in (
        ("dark", 1280, 900, "speech-05-mismatch-desktop-dark"),
        ("light", 390, 844, "speech-06-mismatch-phone-light"),
        ("dark", 390, 844, "speech-07-mismatch-phone-dark"),
    ):
        context, other, errors = login(browser, env, theme=theme, width=width, height=height)
        open_auto_sync(other, env, "movies", "Speech Cut", target.name)
        again = other.locator("dialog").last
        expect(again.locator("[data-speech]")).to_have_attribute("data-speech-status", "mismatch")
        expect(again.locator("[data-sync-apply]")).to_be_disabled()
        shot(other, name, again)
        close_dialogs(other)
        context.close()
        assert errors == []
    env.fake.shift_ms = {}
    assert sha(target) == before


def test_ptbr_uses_an_english_reference(page, env: Env) -> None:
    env.fake.shift_ms = {}
    target = env.movies / "Speech Ref (2022)" / "Speech Ref.pt-BR.srt"
    dialog = analyzed(page, env, "Speech Ref", target.name)
    panel = dialog.locator("[data-speech]")
    refs = panel.locator("[data-speech-refs]")
    expect(refs).to_contain_text("Speech Ref.en.srt")
    expect(refs.locator("input[name=speech-ref]:checked")).to_have_value("Speech Ref.en.srt")
    expect(refs).to_contain_text("translation accuracy is not checked")
    shot(page, "speech-08-ptbr-reference-desktop-light", dialog)
    run_verification(page, dialog)
    expect(panel).to_have_attribute("data-speech-status", "supported")
    panel.locator("details", has_text="How this was decided").locator("summary").click()
    expect(panel).to_contain_text("through the English reference")
    shot(page, "speech-09-ptbr-supported-desktop-light", dialog)


def test_unavailable_worker_is_explained(page, env: Env) -> None:
    services = env.services
    original = services.speech.runtime
    services.speech.runtime = SpeechRuntime(env.base / "no-spool")
    try:
        target = env.movies / "Speech Check (2022)" / "Speech Check.en.srt"
        open_auto_sync(page, env, "movies", "Speech Check", target.name)
        dialog = page.locator("dialog").last
        panel = dialog.locator("[data-speech]")
        expect(panel.locator("[data-speech-availability]")).to_contain_text("Unavailable")
        shot(page, "speech-10-unavailable-desktop-light", dialog)
    finally:
        services.speech.runtime = original
    assert os.path.exists(original.spool)


def test_job_review_dialog_withdraws_apply_after_a_mismatch(page, env: Env) -> None:
    """The result dialog opened from a job review refreshes its footer button."""
    env.fake.shift_ms = {}
    target = env.movies / "Speech Batch (2022)" / "Speech Batch.en.srt"
    before = sha(target)
    open_auto_sync(page, env, "movies", "Speech Batch", target.name)
    dialog = page.locator("dialog").last
    dialog.locator(".choice").filter(has_text="Audio 1 · eng").click()
    page.click("[data-sync-analyze]")
    expect(dialog.locator("[data-sync-result][data-outcome=candidate]")).to_be_visible(
        timeout=120_000
    )
    with env.services.db.connect() as conn:
        job = conn.execute("SELECT MAX(id) FROM jobs WHERE type = 'sync_analyze'").fetchone()[0]
    close_dialogs(page)
    page.goto(f"{env.url}/#/jobs/{job}")
    review = page.locator("[data-sync-review]")
    expect(review).to_be_visible(timeout=30_000)
    review.locator("[data-sync-view]").first.click()
    modal = page.locator("dialog").last
    expect(modal.locator("[data-sync-apply-one]")).to_be_visible()
    env.fake.shift_ms = {2: 3000}
    run_verification(page, modal)
    expect(modal.locator("[data-speech]")).to_have_attribute("data-speech-status", "mismatch")
    expect(modal.locator("[data-sync-apply-one]")).to_be_hidden()
    expect(modal.locator("a[download]")).to_be_visible()  # download stays
    env.fake.shift_ms = {}
    assert sha(target) == before
