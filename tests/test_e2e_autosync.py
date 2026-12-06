"""Browser acceptance of Auto Sync (scenarios A–E of the v1.3 specification).

Run with ``uv run pytest -m e2e tests/test_e2e_autosync.py``. The real
frontend and application run against disposable synthetic media: videos carry
the committed synthetic speech recording and every subtitle's true timing is
known (``tests/sync_fixtures.py``). FFsubsync runs for real; nothing calls
OpenAI or OpenSubtitles, and no NAS is touched.
"""

from __future__ import annotations

import hashlib
import re
import socket
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from .devserver import PASSWORD, ServerThread, build_environment, slow_fake
from .helpers import have_ffmpeg, write_mountinfo
from .sync_fixtures import dialogue

playwright_api = pytest.importorskip("playwright.sync_api")
expect = playwright_api.expect

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe needed for the speech fixtures"),
]

AUDIO_TOLERANCE = 0.25  # seconds, clean synthetic speech (documented target)
REFERENCE_TOLERANCE = 0.1  # seconds, reference subtitle
TIME = re.compile(rb"(\d\d):(\d\d):(\d\d),(\d\d\d) --> (\d\d):(\d\d):(\d\d),(\d\d\d)")

_API = """async ([method, path, body]) => {
  const s = await (await fetch('/api/session')).json();
  const r = await fetch(path, {method, headers: {'Content-Type': 'application/json',
    'X-CSRF-Token': s.csrf_token}, body: body ? JSON.stringify(body) : undefined});
  return {status: r.status, data: await r.json().catch(() => null)};
}"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Env:
    def __init__(self, base: Path) -> None:
        self.base = base
        self.config = build_environment(base, sync_fixtures=True)
        self.movies = base / "media" / "movies"
        self.tv = base / "media" / "tv"
        self.server = ServerThread(self.config, slow_fake(0.0), _free_port()).start()
        self.url = self.server.url

    @property
    def services(self) -> Any:
        return self.server.server.config.app.state.services

    def sync_settings(self, **changes: Any) -> None:
        sync = self.services.sync
        sync.config = replace(sync.config, autosync=replace(sync.config.autosync, **changes))


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory):
    environment = Env(tmp_path_factory.mktemp("autosync-e2e"))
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


@pytest.fixture
def page(browser, env: Env):
    context = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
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
    yield page
    context.close()
    assert errors == []


def call(page, method: str, path: str, body: dict | None = None) -> dict:
    return page.evaluate(_API, [method, path, body])


def wait_job(page, job_id: int, timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = call(page, "GET", f"/api/jobs/{job_id}")["data"]
        if job["status"] in ("completed", "partial", "failed", "cancelled"):
            return job
        time.sleep(0.3)
    raise AssertionError(f"job {job_id} did not finish")


def analysis_jobs(page) -> int:
    return call(page, "GET", "/api/jobs?type=sync_analyze&page_size=5")["data"]["total"]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def starts(data: bytes) -> list[float]:
    return [
        int(m[0]) * 3600 + int(m[1]) * 60 + int(m[2]) + int(m[3]) / 1000 for m in TIME.findall(data)
    ]


def texts(data: bytes) -> list[str]:
    """Subtitle text with timestamps removed (line endings normalized)."""
    blocks = re.split(r"\n\s*\n", data.decode("utf-8").replace("\r\n", "\n").strip())
    return ["\n".join(b.split("\n")[2:]) for b in blocks]


def assert_synchronized(data: bytes, tolerance: float) -> None:
    truth = [start for start, _end, _text in dialogue()]
    found = starts(data)
    assert len(found) == len(truth)
    for index in (0, len(truth) // 2, len(truth) - 1):  # beginning, middle, end
        assert abs(found[index] - truth[index]) <= tolerance, (index, found[index], truth[index])


def offset_seconds(text: str) -> float:
    return float(text.replace("−", "-").replace("+", "").removesuffix(" s"))


def close_dialogs(page) -> None:
    for _ in range(5):
        if not page.locator("dialog[open]").count():
            return
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)


def open_auto_sync(page, env: Env, library: str, query: str, filename: str) -> None:
    close_dialogs(page)
    page.goto(f"{env.url}/#/library?lib={library}&q={query.replace(' ', '%20')}")
    page.locator("[data-open]").first.click()
    page.click("dialog [data-detail-tab=external]")
    page.click(f"dialog [data-sync-file='{filename}']")
    page.wait_for_selector(
        "[data-sync-refs], [data-auto-sync] .empty-state, [data-auto-sync] .callout"
    )


def analyze(page, outcome: str | None = None, timeout: int = 120_000) -> None:
    page.click("[data-sync-analyze]")
    selector = f"[data-sync-result][data-outcome={outcome}]" if outcome else "[data-sync-result]"
    page.wait_for_selector(selector, timeout=timeout)


def confirm(page) -> None:
    page.check("dialog [data-confirm] input[name=ack]")
    before = page.url
    page.click("dialog [data-confirm] button[type=submit]")
    page.wait_for_url(lambda url: re.search(r"#/jobs/\d+", url) is not None and url != before)
    expect(page.locator(".header-side .badge").first).to_have_text("Completed", timeout=120_000)


def slow_engine(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Delay the real engine (stoppable) so the browser can observe or cancel the analysis."""
    from subtitle_web.engine import autosync

    real = autosync.run_engine

    def delayed(request: dict, **kwargs: Any) -> dict:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if kwargs["should_stop"]():
                raise autosync.EngineStopped("cancelled", "The analysis was stopped")
            time.sleep(0.05)
        return real(request, **kwargs)

    monkeypatch.setattr(autosync, "run_engine", delayed)


def test_scenario_a_audio_synchronization(page, env: Env, monkeypatch) -> None:
    target = env.movies / "Sync Late (2021)" / "Sync Late.pt-BR.srt"
    before = sha(target)
    open_auto_sync(page, env, "movies", "Sync Late", target.name)
    dialog = page.locator("dialog").last
    expect(dialog.locator("[data-sync-target]")).to_contain_text("Sync Late")
    # Audio synchronization with the intended (only) dialogue stream.
    audio = dialog.locator(".choice").filter(has_text="Audio 1 · eng")
    audio.click()
    expect(audio.locator("input")).to_be_checked()

    slow_engine(monkeypatch, 1.5)
    page.click("[data-sync-analyze]")
    expect(dialog.locator("[data-sync-progress]")).to_be_visible()  # the analysis job
    page.wait_for_selector("[data-sync-result][data-outcome=candidate]", timeout=120_000)
    monkeypatch.undo()

    result = dialog.locator("[data-sync-result]")
    expect(result).to_contain_text("Synchronization candidate available")
    measured = offset_seconds(result.locator("[data-stat=offset]").inner_text())
    assert abs(measured - (-1.8)) <= AUDIO_TOLERANCE
    expect(result.locator("[data-stat=scale]")).to_have_text("No change")
    # v1.3.1: the audio method shows its agreement and the three sections, not the peak margin.
    expect(result.locator("[data-stat=sections]")).to_have_text("All three agree")
    expect(result.locator("[data-stat=agreement]")).to_be_visible()
    # One correction for the whole subtitle: a localized error can still pass.
    expect(result.locator("[data-sync-local-note]")).to_contain_text("last minutes")
    result.locator("[data-sync-evidence] summary").click()
    expect(result.locator("[data-sync-sections]")).to_contain_text(
        "beginning agrees · middle agrees · end agrees"
    )
    expect(result.locator("[data-sync-sections]")).to_contain_text("line up with the start")
    expect(result.locator("[data-sync-evidence]")).to_contain_text("shown for information")
    expect(result).to_contain_text("not a probability")
    samples = result.locator("[data-sync-samples]")
    for section in ("Beginning", "Middle", "End"):
        expect(samples).to_contain_text(section)
    expect(result).to_contain_text("does not prove the subtitles match")

    with page.expect_download() as info:
        page.click("[data-sync-download]")
    copy = Path(info.value.path()).read_bytes()
    assert_synchronized(copy, AUDIO_TOLERANCE)
    assert texts(copy) == texts(target.read_bytes())
    assert sha(target) == before  # analysis and download never touch the library file


def test_scenario_b_reference_synchronization(page, env: Env) -> None:
    target = env.movies / "Sync Demo (2022)" / "Sync Demo.pt-BR.srt"
    reference = target.with_name("Sync Demo.en.srt")
    original, reference_sha = target.read_bytes(), sha(reference)
    open_auto_sync(page, env, "movies", "Sync Demo", target.name)
    dialog = page.locator("dialog").last
    dialog.locator(".choice").filter(has_text="Sync Demo.en.srt").click()
    analyze(page, "candidate")

    result = dialog.locator("[data-sync-result]")
    assert abs(offset_seconds(result.locator("[data-stat=offset]").inner_text()) + 3.2) <= 0.02
    expect(result.locator("[data-stat=scale]")).to_have_text("×1.042709")
    expect(result).to_contain_text("subtitle timed for 25 fps, video 23.976 fps")
    expect(result.locator("[data-stat=sections]")).to_have_count(0)  # v1.3.0 evidence, unchanged
    expect(result).to_contain_text("Peak margin")
    displacement = result.locator("[data-sync-displacement]")
    for part in ("beginning", "middle", "end"):
        expect(displacement).to_contain_text(part)
    for section in ("Beginning", "Middle", "End"):
        expect(result.locator("[data-sync-samples]")).to_contain_text(section)

    page.click("[data-sync-apply]")
    expect(page.locator("dialog [data-stat=apply]")).to_have_text("1")
    confirm(page)
    applied = target.read_bytes()
    assert_synchronized(applied, REFERENCE_TOLERANCE)
    assert texts(applied) == texts(original)  # text, order and count preserved
    assert b"\r\n" in applied and applied.count(b"\n") == applied.count(b"\r\n")  # CRLF kept
    assert sha(reference) == reference_sha

    page.goto(f"{env.url}/#/library?lib=movies&q=Sync%20Demo")
    page.locator("[data-open]").first.click()
    page.click("dialog [data-detail-tab=history]")
    backups = page.locator("dialog [data-backups]")
    expect(backups).to_contain_text("before Auto Sync")
    expect(backups).to_contain_text("Verified")
    expect(page.locator("dialog")).to_contain_text("Auto Sync −3.")
    page.locator("dialog [data-restore]").first.click()
    confirm(page)
    assert target.read_bytes() == original  # exact restoration


def test_scenario_c_batch_synchronization(page, env: Env) -> None:
    season = env.tv / "Sync Show" / "Season 01"
    files = {n: season / f"Sync.Show.S01E{n:02d}.1080p.WEB.pt-BR.srt" for n in (1, 2, 3)}
    originals = {n: f.read_bytes() for n, f in files.items()}
    page.goto(f"{env.url}/#/library?lib=tv&show=Sync%20Show&season=1")
    expect(page.locator("table.table tbody tr")).to_have_count(3)
    page.check("[data-select-page]")
    page.click("button[aria-label='More batch actions']")
    page.click("[data-bulk-sync]")
    expect(page.locator("[data-scope-text]")).to_contain_text("(3)")
    page.click("[data-sync-batch] button[type=submit]")
    plan = page.locator("dialog").last
    expect(plan.locator("[data-stat=analyze]")).to_have_text("3")
    expect(plan).to_contain_text("Selected items (3)")
    confirm(page)

    review = page.locator("[data-sync-review]")
    expect(review).to_be_visible(timeout=30_000)
    rows = review.locator("[data-sync-results] tbody tr")
    expect(rows).to_have_count(3)
    outcomes = {
        n: rows.filter(has_text=f"S01E{n:02d}").get_attribute("data-analysis") for n in (1, 2, 3)
    }
    assert all(outcomes.values())
    for n in (1, 2):
        expect(rows.filter(has_text=f"S01E{n:02d}")).to_contain_text("candidate available")
    unrelated = rows.filter(has_text="S01E03")
    expect(unrelated).to_contain_text(re.compile("Low-quality|Ambiguous"))
    expect(unrelated.locator("[data-sync-pick]")).to_be_disabled()  # excluded
    review.locator("[data-sync-all]").check()
    expect(review.locator("[data-sync-selected]")).to_have_text("2 selected")
    for n in (1, 2, 3):
        assert files[n].read_bytes() == originals[n]  # nothing replaced before approval

    review.locator("[data-sync-apply-selected]").click()
    final = page.locator("dialog").last
    expect(final.locator("[data-stat=apply]")).to_have_text("2")
    expect(final.locator("tbody tr[data-entry-status=READY]")).to_have_count(2)
    confirm(page)
    for n in (1, 2):
        assert_synchronized(files[n].read_bytes(), AUDIO_TOLERANCE)
        assert texts(files[n].read_bytes()) == texts(originals[n])
    assert files[3].read_bytes() == originals[3]  # never approved, never replaced

    page.goto(f"{env.url}/#/jobs?filter=all")
    jobs = page.locator(".job-row")
    expect(jobs.filter(has_text="Apply Auto Sync (2 subtitle(s))")).to_have_count(1)
    expect(jobs.filter(has_text="Auto Sync analysis (3 subtitle(s), Video audio)")).to_have_count(1)
    page.goto(f"{env.url}/#/jobs?filter=all&category=local_processing")
    expect(page.locator(".job-row").first).to_contain_text("Auto Sync analysis")
    page.goto(f"{env.url}/#/library?lib=tv&show=Sync%20Show&season=1")
    page.get_by_role("button", name=re.compile("S01E01")).click()
    page.click("dialog [data-detail-tab=history]")
    expect(page.locator("dialog [data-restore]").first).to_be_enabled()


def test_scenario_d_failures_and_cancellation(page, env: Env, monkeypatch) -> None:
    dialog = page.locator("dialog").last
    # Missing audio: nothing to align to, analysis cannot start.
    open_auto_sync(page, env, "movies", "Sync Mute", "Sync Mute.pt-BR.srt")
    expect(dialog.locator(".choice").filter(has_text="No audio stream")).to_have_count(1)
    expect(dialog.locator("[data-sync-analyze]")).to_be_disabled()
    page.keyboard.press("Escape")

    # Silent audio: insufficient data, nothing to download or apply.
    open_auto_sync(page, env, "movies", "Sync Silent", "Sync Silent.pt-BR.srt")
    analyze(page, "insufficient")
    expect(dialog.locator("[data-sync-apply]")).to_be_disabled()
    expect(dialog.locator("[data-sync-download]")).to_have_attribute("aria-disabled", "true")
    page.keyboard.press("Escape")

    # Unrelated subtitle: low-quality alignment is never applicable, also via the API.
    open_auto_sync(page, env, "movies", "Sync Wrong", "Sync Wrong.pt-BR.srt")
    analyze(page)
    expect(dialog.locator("[data-sync-result]")).to_have_attribute(
        "data-outcome", re.compile("low_quality|ambiguous")
    )
    expect(dialog.locator("[data-sync-apply]")).to_be_disabled()
    item = call(page, "GET", "/api/library/items?library=movies&q=Sync%20Wrong")["data"]["items"][0]
    latest = call(
        page, "GET", f"/api/sync/sources?item_id={item['id']}&filename=Sync%20Wrong.pt-BR.srt"
    )["data"]["previous"]
    forced = call(page, "POST", "/api/plans/sync-apply", {"analysis_ids": [latest["analysis_id"]]})
    assert forced["status"] == 201 and not forced["data"]["executable"]
    page.keyboard.press("Escape")

    # Invalid references are refused before any job exists.
    jobs_before = analysis_jobs(page)
    for reference, status in (
        ({"type": "external", "filename": "../../../etc/passwd"}, 409),
        ({"type": "external", "filename": "Missing.srt"}, 409),
        ({"type": "url", "filename": "http://example.com/x.srt"}, 422),
        ({"type": "audio", "video": "Sync Wrong.mkv", "stream": 0, "args": ["-i"]}, 422),
    ):
        refused = call(
            page,
            "POST",
            "/api/sync/analyze",
            {
                "item_id": item["id"],
                "filename": "Sync Wrong.pt-BR.srt",
                "reference": reference,
                "idempotency_key": f"invalid-reference-{time.time_ns()}",
            },
        )
        assert refused["status"] in (400, status), (reference, refused)
        assert "etc/passwd" not in str(refused["data"])  # never echoed back
    assert analysis_jobs(page) == jobs_before

    # Changed source subtitle after analysis: the result can no longer be applied.
    edited = env.movies / "Sync Edit (2017)" / "Sync Edit.pt-BR.srt"
    open_auto_sync(page, env, "movies", "Sync Edit", edited.name)
    analyze(page, "candidate")
    edited.write_bytes(edited.read_bytes().replace(b"Where were you", b"Where are you"))
    changed = edited.read_bytes()
    page.click("[data-sync-apply]")
    blocked = page.locator("dialog").last
    expect(blocked).to_contain_text("changed since it was analyzed")
    expect(blocked.locator("[data-confirm]")).to_have_count(0)
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    open_auto_sync(page, env, "movies", "Sync Edit", edited.name)
    page.wait_for_selector("[data-sync-result]")
    expect(dialog).to_contain_text("This result can no longer be applied")
    expect(dialog.locator("[data-sync-apply]")).to_be_disabled()
    assert edited.read_bytes() == changed
    page.keyboard.press("Escape")

    # Expired analysis: the candidate is gone and cannot be applied.
    env.sync_settings(result_ttl_seconds=1.0)
    try:
        open_auto_sync(page, env, "movies", "Sync Old", "Sync Old.pt-BR.srt")
        analyze(page, "candidate")
    finally:
        env.sync_settings(result_ttl_seconds=72 * 3600.0)
    time.sleep(1.5)
    page.keyboard.press("Escape")
    open_auto_sync(page, env, "movies", "Sync Old", "Sync Old.pt-BR.srt")
    page.wait_for_selector("[data-sync-result]")
    expect(dialog).to_contain_text("Expired: analyze again")
    expect(dialog.locator("[data-sync-apply]")).to_be_disabled()
    expect(dialog.locator("[data-sync-download]")).to_have_attribute("aria-disabled", "true")
    page.keyboard.press("Escape")

    # Cancellation of a running analysis.
    fine = env.movies / "Sync Fine (2023)" / "Sync Fine.pt-BR.srt"
    fine_sha = sha(fine)
    slow_engine(monkeypatch, 60)
    open_auto_sync(page, env, "movies", "Sync Fine", fine.name)
    page.click("[data-sync-analyze]")
    page.click("[data-sync-cancel]")
    cancelled = "The analysis was cancelled. Nothing was changed."
    expect(dialog).to_contain_text(cancelled, timeout=30_000)
    monkeypatch.undo()
    page.keyboard.press("Escape")

    # Engine timeout: the worker is killed and the analysis reported as failed.
    env.sync_settings(timeout_seconds=0.3)
    try:
        open_auto_sync(page, env, "movies", "Sync Fine", fine.name)
        analyze(page, "failed")
        expect(dialog.locator("[data-sync-result]")).to_contain_text("did not finish within")
    finally:
        env.sync_settings(timeout_seconds=900.0)
    page.keyboard.press("Escape")
    assert sha(fine) == fine_sha

    # Unavailable NAS: the dialog fails closed with a clear message.
    write_mountinfo(env.config.mountinfo_path, env.base / "media", source="//other.nas/share")
    try:
        close_dialogs(page)
        page.goto(f"{env.url}/#/library?lib=movies&q=Sync%20Fine")
        page.locator("[data-open]").first.click()
        page.click("dialog [data-detail-tab=external]")
        page.click(f"dialog [data-sync-file='{fine.name}']")
        expect(page.locator("dialog").last).to_contain_text("storage is unavailable")
    finally:
        write_mountinfo(env.config.mountinfo_path, env.base / "media")


def test_scenario_e_existing_functionality(page, env: Env) -> None:
    """Manual timing stays reachable and unchanged; jobs and settings integrate Auto Sync.

    The rest of scenario E (OpenSubtitles, translation planning, effective coverage,
    season filtering, authentication) is the unchanged v1.0–v1.2 browser suite in
    ``tests/test_e2e_browser.py``.
    """
    target = env.movies / "Sync Fine (2023)" / "Sync Fine.pt-BR.srt"
    before = target.read_bytes()
    open_auto_sync(page, env, "movies", "Sync Fine", target.name)
    page.click("[data-sync-manual]")
    timing = page.locator("dialog").last
    expect(timing.locator("[data-offset]")).to_be_visible()
    page.click("dialog [data-step='1000']")
    expect(timing.locator("[data-timing-preview] tbody tr").first).to_be_visible()
    page.click("dialog [data-plan-timing]")
    expect(page.locator("dialog [data-stat=offset]")).to_have_text("+1.000 s")
    confirm(page)
    shifted = target.read_bytes()
    assert starts(shifted)[0] == pytest.approx(starts(before)[0] + 1.0, abs=0.0011)

    page.goto(f"{env.url}/#/settings?tab=system")
    card = page.locator("[data-auto-sync-status]")
    expect(card).to_contain_text("Available")
    expect(card).to_contain_text("FFsubsync 0.5.1")
    page.goto(f"{env.url}/#/jobs?filter=all&category=local_write")
    expect(page.locator(".job-row").filter(has_text="Adjust timing")).to_have_count(1)


def focused(page) -> str:
    return page.evaluate(
        "() => { const e = document.activeElement; return e ? e.outerHTML.slice(0, 140) : 'none'; }"
    )


def is_focused(page, selector: str) -> bool:
    return page.evaluate("s => document.activeElement?.matches(s) ?? false", selector)


def tab_to(page, selector: str, *, limit: int = 120) -> int:
    """Press Tab until ``selector`` has focus; the number of presses it took."""
    for count in range(1, limit + 1):
        page.keyboard.press("Tab")
        if is_focused(page, selector):
            return count
    raise AssertionError(f"{selector} is not reachable with Tab (focus: {focused(page)})")


def test_keyboard_only_workflow(page, env: Env) -> None:
    """Auto Sync without a pointer: open it, choose a reference, analyze, read the result and
    preview, open and cancel the confirmation, and close; focus returns to each opener."""
    target = env.movies / "Sync Demo (2022)" / "Sync Demo.pt-BR.srt"
    before = sha(target)
    close_dialogs(page)
    page.goto(f"{env.url}/#/library?lib=movies&q=Sync%20Demo")
    page.wait_for_selector("[data-open]")

    # Open the item and its subtitle tab (arrow keys move between tabs).
    tab_to(page, "[data-open]")
    page.keyboard.press("Enter")
    expect(page.locator("dialog[open]")).to_have_count(1)
    tab_to(page, "dialog[open] [role=tab][aria-selected=true]")
    for _ in range(8):
        if is_focused(page, "[data-detail-tab=external]"):
            break
        page.keyboard.press("ArrowRight")
    assert is_focused(page, "[data-detail-tab=external][aria-selected=true]"), focused(page)

    # Open Auto Sync for the subtitle.
    tab_to(page, f"dialog[open] [data-sync-file='{target.name}']")
    page.keyboard.press("Enter")
    expect(page.locator("dialog[open]")).to_have_count(2)
    sync = page.locator("dialog[open]").last
    expect(sync.locator("[data-sync-refs]")).to_be_visible()

    # Choose the reference subtitle with the arrow keys.
    tab_to(page, "dialog[open] [data-sync-refs] input[name=sync-ref]")
    reference = sync.locator(".choice").filter(has_text="Sync Demo.en.srt").locator("input")
    for _ in range(8):
        if reference.is_checked():
            break
        page.keyboard.press("ArrowDown")
    expect(reference).to_be_checked()

    # Analyze; focus stays on Analyze, so the result follows it in tab order.
    tab_to(page, "dialog[open] [data-sync-analyze]")
    page.keyboard.press("Enter")
    expect(sync.locator("[data-sync-result][data-outcome=candidate]")).to_be_visible(
        timeout=120_000
    )
    expect(sync.locator("[data-sync-analyze]")).to_be_enabled()
    assert is_focused(page, "dialog[open] [data-sync-analyze]"), focused(page)

    # The result: evidence opens with the keyboard, the preview scrolls into view.
    tab_to(page, "dialog[open] [data-sync-evidence] summary")
    page.keyboard.press("Enter")
    expect(sync.locator("[data-sync-evidence]")).to_have_attribute("open", "")
    expect(sync.locator("[data-sync-evidence]")).to_contain_text("not a probability")
    tab_to(page, "dialog[open] [data-sync-preview]")
    preview = sync.locator("[data-sync-preview]")
    expect(preview).to_have_accessible_name("Timing preview")
    last_row = sync.locator("[data-sync-samples] tbody tr").last
    for _ in range(3):  # End scrolls the preview to its last rows
        page.keyboard.press("End")
    expect(last_row).to_be_in_viewport()
    expect(sync.locator("[data-sync-samples] .table-section").last).to_have_text("End")

    # Apply opens the confirmation; Escape and Cancel both return to Apply.
    tab_to(page, "dialog[open] [data-sync-apply]")
    for close in ("Escape", "Cancel"):
        page.keyboard.press("Enter")
        expect(page.locator("dialog[open]")).to_have_count(3)
        confirmation = page.locator("dialog[open]").last
        expect(confirmation.locator("[data-confirm]")).to_be_visible()
        assert page.evaluate("() => document.activeElement.closest('dialog') !== null")
        assert not is_focused(page, "[data-sync-apply]")  # focus moved into the confirmation
        if close == "Escape":
            page.keyboard.press("Escape")
        else:
            tab_to(page, "dialog[open] [data-confirm] [data-close]")
            page.keyboard.press("Enter")
        expect(page.locator("dialog[open]")).to_have_count(2)
        assert is_focused(page, "dialog[open] [data-sync-apply]"), (close, focused(page))

    # Escape closes Auto Sync, then the item; focus returns to what opened each.
    page.keyboard.press("Escape")
    expect(page.locator("dialog[open]")).to_have_count(1)
    assert is_focused(page, f"[data-sync-file='{target.name}']"), focused(page)
    page.keyboard.press("Escape")
    expect(page.locator("dialog[open]")).to_have_count(0)
    assert is_focused(page, "[data-open]"), focused(page)

    assert sha(target) == before  # nothing was applied
    applies = call(page, "GET", "/api/jobs?type=sync_apply&page_size=50")["data"]["jobs"]
    assert not [j for j in applies if j["status"] in ("pending", "running")]
