"""Browser acceptance of localized sync verification (v1.4.0).

Run with ``uv run pytest -m e2e tests/test_e2e_localized.py``. Analyses are
real (FFsubsync, WebRTC VAD, the worker's localized windows) on the synthetic
speech fixtures. The 3-minute clips are too short for a real localized error
to pass the global assessment, so some tests then store a localized result
built from the analysis's own measurements with chosen windows disagreeing,
exactly as the application would classify and store them, and reopen the
result. Set ``ST_SHOTS=/some/dir`` to also capture screenshots for visual
review (light and dark, desktop and phone); keep them out of the repository.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.engine import localized as local_check

from .devserver import PASSWORD
from .test_e2e_autosync import (
    Env,
    call,
    close_dialogs,
    confirm,
    expect,
    is_focused,
    open_auto_sync,
    playwright_api,
    sha,
    tab_to,
    wait_job,
)

pytestmark = [pytest.mark.e2e]

SHOTS = os.environ.get("ST_SHOTS")


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory):
    environment = Env(tmp_path_factory.mktemp("localized-e2e"))
    try:
        yield environment
    finally:
        environment.server.stop()


@pytest.fixture(scope="module")
def browser():
    with playwright_api.sync_playwright() as p:
        try:
            instance = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - browsers not installed
            pytest.skip(f"Chromium is not available: {exc}")
        yield instance
        instance.close()


def login(browser, env: Env, *, theme: str = "light", width: int = 1280, height: int = 900):
    context = browser.new_context(
        viewport={"width": width, "height": height}, color_scheme=theme, accept_downloads=True
    )
    context.add_init_script(
        f"try {{ localStorage.setItem('st-theme', '{theme}'); }} catch (e) {{}}"
    )
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(env.url)
    page.fill("#username", "admin")
    page.fill("#password", PASSWORD)
    page.keyboard.press("Enter")
    page.wait_for_selector(".shell")
    if not getattr(env, "scanned", False):
        for library in ("movies", "tv"):
            job = call(page, "POST", "/api/scans", {"libraries": [library], "kind": "library"})
            wait_job(page, job["data"]["job_id"])
        env.scanned = True
    return context, page, errors


@pytest.fixture
def page(browser, env: Env):
    context, page, errors = login(browser, env)
    yield page
    context.close()
    assert errors == []


def shot(page, name: str, locator: Any = None) -> None:
    if not SHOTS:
        return
    Path(SHOTS).mkdir(parents=True, exist_ok=True)
    target = locator if locator is not None else page
    target.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def store_localized(env: Env, analysis_id: str, change: Callable[[dict], None] | None) -> None:
    """Re-classify an analysis from its own measurements after ``change`` (None: pre-v1.4)."""
    db = env.services.db
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT result_json FROM sync_analyses WHERE analysis_id = ?", (analysis_id,)
        ).fetchone()
        result = json.loads(row["result_json"])
        if change is None:
            result.pop("localized", None)
        else:
            raw = json.loads(json.dumps(result["evidence"]["localized"]))
            change(raw)
            result["localized"] = local_check.assess(raw)
        conn.execute(
            "UPDATE sync_analyses SET result_json = ? WHERE analysis_id = ?",
            (json.dumps(result), analysis_id),
        )


def disagree(*indexes: int, best: float = -4.0) -> Callable[[dict], None]:
    def change(raw: dict) -> None:
        windows = raw["windows"]
        for i in indexes:
            windows[i if i >= 0 else len(windows) + i].update(
                usable=True, retained=0.04, best_s=best
            )

    return change


def unmeasured(raw: dict) -> None:
    for w in raw["windows"][1:]:
        w.update(usable=False, retained=None)


def analyzed(page, env: Env, query: str, filename: str) -> str:
    """Analyze one subtitle against its video's audio in the dialog; the new analysis id."""
    open_auto_sync(page, env, "movies", query, filename)
    dialog = page.locator("dialog").last
    dialog.locator(".choice").filter(has_text="Audio 1 · eng").click()
    before = dialog.locator("[data-sync-download]").get_attribute("href")
    page.click("[data-sync-analyze]")
    handle = page.wait_for_function(
        """before => {
          const a = document.querySelector('dialog[open] [data-sync-download]');
          const done = document.querySelector(
            'dialog[open] [data-sync-result][data-outcome=candidate]');
          const href = a && a.getAttribute('href');
          return done && href && href !== before ? href : null;
        }""",
        arg=before,
        timeout=120_000,
    )
    return re.search(r"analyses/([0-9a-f]{32})/", handle.json_value())[1]


def reopen(page, env: Env, query: str, filename: str):
    open_auto_sync(page, env, "movies", query, filename)
    dialog = page.locator("dialog").last
    expect(dialog.locator("[data-sync-result]")).to_be_visible()
    return dialog


def test_consistent_result_shows_global_and_localized_separately(page, env: Env) -> None:
    target = env.movies / "Sync Late (2021)" / "Sync Late.pt-BR.srt"
    before = sha(target)
    analyzed(page, env, "Sync Late", target.name)
    dialog = page.locator("dialog").last
    result = dialog.locator("[data-sync-result]")
    expect(result.locator("[data-stat=offset]")).to_be_visible()
    expect(result.locator("[data-stat=localized]")).to_have_text("Consistent")
    panel = result.locator("[data-localized]")
    expect(panel).to_have_attribute("data-loc-status", "consistent")
    expect(panel).to_contain_text("Locally consistent")
    expect(panel).to_contain_text("not what is said")
    expect(panel).to_contain_text("does not guarantee perfect playback")
    segments = panel.locator(".loc-seg")
    expect(segments).to_have_count(5)  # 37 entries: five sections of about 8 entries
    expect(segments.first).to_have_attribute("aria-label", re.compile(r"Section 1, 0:00:0\d to"))
    expect(panel.locator(".loc-legend")).to_contain_text("Consistent (5)")
    # Keyboard: the sections are buttons; Enter shows a section's details.
    segments.nth(2).focus()
    page.keyboard.press("Enter")
    expect(panel.locator("[data-loc-detail='3']")).to_contain_text("entries 17–24")
    expect(segments.nth(2)).to_have_attribute("aria-pressed", "true")
    expect(dialog.locator("[data-sync-apply]")).to_be_enabled()
    expect(dialog.locator("[data-sync-apply]")).to_have_text(re.compile("Apply with backup"))
    shot(page, "01-consistent-desktop-light", dialog)
    assert sha(target) == before


def test_potential_mismatch_blocks_replacement(page, env: Env, browser) -> None:
    target = env.movies / "Sync Late (2021)" / "Sync Late.pt-BR.srt"
    before = sha(target)
    analysis = analyzed(page, env, "Sync Late", target.name)
    store_localized(env, analysis, disagree(-2, -1))  # the end of the subtitle, 4 s off
    dialog = reopen(page, env, "Sync Late", target.name)
    result = dialog.locator("[data-sync-result]")
    expect(result).to_contain_text("Synchronization candidate available")  # global: unchanged
    expect(result.locator("[data-localized]")).to_have_attribute("data-loc-status", "mismatch")
    expect(result).to_contain_text("Replacement not offered.")
    expect(result.locator("[data-stat=localized]")).to_have_text("Potential mismatch")
    expect(dialog.locator("[data-sync-apply]")).to_be_disabled()
    expect(dialog.locator("[data-sync-download]")).not_to_have_attribute("aria-disabled", "true")
    detail = result.locator("[data-loc-details]")
    expect(detail).to_contain_text("fits the speech best 4.0 s earlier")
    expect(detail).to_contain_text("Playback checkpoint")
    problems = result.locator("[data-loc-problems]")
    expect(problems).to_contain_text("section(s) to check in playback")
    shot(page, "02-mismatch-desktop-light", dialog)
    # The same in the dark theme and on a phone.
    for theme, width, height in (("dark", 1280, 900), ("light", 390, 844), ("dark", 390, 844)):
        context, other, errors = login(browser, env, theme=theme, width=width, height=height)
        try:
            panel = reopen(other, env, "Sync Late", target.name).locator("[data-localized]")
            expect(panel).to_have_attribute("data-loc-status", "mismatch")
            shot(other, f"02-mismatch-{'mobile' if width < 500 else 'desktop'}-{theme}", panel)
            if width < 500:
                shot(other, f"02-mismatch-mobile-{theme}-dialog")
        finally:
            context.close()
        assert errors == []
    # The server refuses a replacement plan as well (not only the disabled button).
    plan = call(page, "POST", "/api/plans/sync-apply", {"analysis_ids": [analysis]})["data"]
    assert not plan["executable"] and "Potential localized mismatch" in plan["blockers"][0]
    assert sha(target) == before


def test_ambiguous_result_requires_individual_acknowledgment(page, env: Env, browser) -> None:
    target = env.movies / "Sync Late (2021)" / "Sync Late.pt-BR.srt"
    original = target.read_bytes()
    analysis = analyzed(page, env, "Sync Late", target.name)
    store_localized(env, analysis, disagree(4, best=2.6))  # one isolated window
    dialog = reopen(page, env, "Sync Late", target.name)
    result = dialog.locator("[data-sync-result]")
    expect(result.locator("[data-localized]")).to_have_attribute("data-loc-status", "ambiguous")
    expect(result).to_contain_text("Individual review required.")
    apply = dialog.locator("[data-sync-apply]")
    expect(apply).to_have_text(re.compile("Review and apply with backup"))
    shot(page, "03-ambiguous-desktop-light", dialog)
    apply.click()
    plan = page.locator("dialog").last
    expect(plan.locator("[data-review-required]")).to_contain_text("ambiguous localized evidence")
    ack = plan.locator("[data-review-ack] input[name=review_ack]")
    expect(ack).to_have_attribute("required", "")
    shot(page, "04-acknowledgment-desktop-light", plan)
    # Only the ordinary confirmation checked: the browser does not submit.
    plan.locator("input[name=ack]").check()
    plan.locator("button[type=submit]").click()
    page.wait_for_timeout(300)
    assert target.read_bytes() == original
    assert page.evaluate(
        "() => document.querySelector('dialog[open] [name=review_ack]').validity.valueMissing"
    )
    # Keyboard: the acknowledgment is reachable and toggled with Space.
    ack.focus()
    page.keyboard.press("Space")
    expect(ack).to_be_checked()
    confirm(page)
    assert target.read_bytes() != original
    page.click("[data-job-tab=log]")  # the job page: the acknowledgment is in its log
    expect(page.locator("ol.log")).to_contain_text("Individual review acknowledged")
    shot(page, "08-job-log-desktop-light", page.locator("ol.log"))
    # The previous file is restorable from its backup.
    page.goto(f"{env.url}/#/library?lib=movies&q=Sync%20Late")
    page.locator("[data-open]").first.click()
    page.click("dialog [data-detail-tab=history]")
    expect(page.locator("dialog [data-backups]")).to_contain_text("before Auto Sync")
    page.locator("dialog [data-restore]").first.click()
    confirm(page)
    assert target.read_bytes() == original
    # Dark theme and phone layout of the acknowledgment.
    for theme, width, height in (("dark", 1280, 900), ("light", 390, 844)):
        context, other, errors = login(browser, env, theme=theme, width=width, height=height)
        try:
            again = analyzed(other, env, "Sync Late", target.name)
            store_localized(env, again, disagree(4, best=2.6))
            dialog = reopen(other, env, "Sync Late", target.name)
            dialog.locator("[data-sync-apply]").click()
            plan = other.locator("dialog").last
            expect(plan.locator("[data-review-ack]")).to_be_visible()
            name = "mobile" if width < 500 else "desktop"
            shot(other, f"04-acknowledgment-{name}-{theme}", plan if width > 500 else None)
            close_dialogs(other)
        finally:
            context.close()
        assert errors == []


def test_insufficient_and_older_results(page, env: Env) -> None:
    target = env.movies / "Sync Late (2021)" / "Sync Late.pt-BR.srt"
    analysis = analyzed(page, env, "Sync Late", target.name)
    store_localized(env, analysis, unmeasured)
    dialog = reopen(page, env, "Sync Late", target.name)
    panel = dialog.locator("[data-localized]")
    expect(panel).to_have_attribute("data-loc-status", "insufficient")
    expect(panel).to_contain_text("could be checked on their own")
    expect(panel.locator(".loc-legend")).to_contain_text("Insufficient evidence")
    expect(dialog).to_contain_text("Individual review required.")
    expect(dialog.locator("[data-sync-apply]")).to_be_enabled()
    shot(page, "05-insufficient-desktop-light", dialog)

    store_localized(env, analysis, None)  # as recorded by v1.3.x
    dialog = reopen(page, env, "Sync Late", target.name)
    expect(dialog.locator("[data-localized]")).to_have_attribute("data-loc-status", "not_evaluated")
    expect(dialog).to_contain_text("Fresh analysis required.")
    expect(dialog).to_contain_text("before localized verification")
    expect(dialog.locator("[data-sync-apply]")).to_be_disabled()
    expect(dialog.locator(".loc-seg")).to_have_count(0)
    shot(page, "06-older-analysis-desktop-light", dialog)


def test_batch_review_separates_eligibility(page, env: Env, browser) -> None:
    season = env.tv / "Sync Show" / "Season 01"
    files = {n: season / f"Sync.Show.S01E{n:02d}.1080p.WEB.pt-BR.srt" for n in (1, 2, 3)}
    originals = {n: f.read_bytes() for n, f in files.items()}
    page.goto(f"{env.url}/#/library?lib=tv&show=Sync%20Show&season=1")
    expect(page.locator("table.table tbody tr")).to_have_count(3)
    page.check("[data-select-page]")
    page.click("button[aria-label='More batch actions']")
    page.click("[data-bulk-sync]")
    page.click("[data-sync-batch] button[type=submit]")
    confirm(page)
    review = page.locator("[data-sync-review]")
    expect(review).to_be_visible(timeout=30_000)
    review_url = page.url
    rows = review.locator("[data-sync-results] tbody tr")
    expect(rows).to_have_count(3)
    second = rows.filter(has_text="S01E02").get_attribute("data-analysis")
    store_localized(env, second, disagree(3, best=3.1))
    page.reload()
    review = page.locator("[data-sync-review]")
    expect(review).to_be_visible(timeout=30_000)
    rows = review.locator("[data-sync-results] tbody tr")
    first, middle, last = (rows.filter(has_text=f"S01E0{n}") for n in (1, 2, 3))
    expect(first.locator("[data-sync-eligibility]")).to_have_text("Eligible for batch approval")
    expect(middle.locator("[data-sync-eligibility]")).to_have_text("Individual review required")
    expect(last.locator("[data-sync-eligibility]")).to_have_text("Not applicable")
    expect(middle.locator("[data-sync-pick]")).to_be_disabled()
    expect(last.locator("[data-sync-pick]")).to_be_disabled()
    expect(review).to_contain_text("1 result(s) need individual review")
    review.locator("[data-sync-select-applicable]").click()
    expect(review.locator("[data-sync-selected]")).to_have_text("1 selected")
    shot(page, "07-batch-desktop-light", review)
    # The individual result is reviewed and applied on its own, with the acknowledgment.
    middle.locator("[data-sync-view]").click()
    modal = page.locator("dialog").last
    expect(modal.locator("[data-localized]")).to_have_attribute("data-loc-status", "ambiguous")
    modal.locator("[data-sync-apply-one]").click()
    plan = page.locator("dialog").last
    expect(plan.locator("[data-review-ack]")).to_be_visible()
    plan.locator("[data-review-ack] input").check()
    confirm(page)
    assert files[2].read_bytes() != originals[2]
    assert files[1].read_bytes() == originals[1] and files[3].read_bytes() == originals[3]
    for theme, width, height in (("dark", 1280, 900), ("light", 390, 844)):
        context, other, errors = login(browser, env, theme=theme, width=width, height=height)
        try:
            other.goto(review_url)
            expect(other.locator("[data-sync-review]")).to_be_visible(timeout=30_000)
            name = "mobile" if width < 500 else "desktop"
            shot(other, f"07-batch-{name}-{theme}", other.locator("[data-sync-review]"))
        finally:
            context.close()
        assert errors == []


def test_keyboard_reaches_timeline_and_details(page, env: Env) -> None:
    target = env.movies / "Sync Late (2021)" / "Sync Late.pt-BR.srt"
    analysis = analyzed(page, env, "Sync Late", target.name)
    store_localized(env, analysis, disagree(-2, -1))
    close_dialogs(page)
    open_auto_sync(page, env, "movies", "Sync Late", target.name)
    tab_to(page, "dialog[open] .loc-seg")
    page.keyboard.press("Tab")
    assert is_focused(page, "dialog[open] .loc-seg[data-loc-section='2']")
    for _ in range(3):
        page.keyboard.press("Tab")
    page.keyboard.press("Enter")
    expect(page.locator("dialog[open] [data-loc-detail='5']")).to_contain_text("Potential mismatch")
    close_dialogs(page)
