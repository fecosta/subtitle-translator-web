"""Browser end-to-end test: the real frontend against the real app on fixtures.

Run with ``uv run pytest -m e2e`` (needs ``uv run playwright install chromium``).
Uses a fake OpenAI client and disposable media; never touches the NAS.
"""

from __future__ import annotations

import re
import socket
from pathlib import Path

import pytest

from .devserver import (
    PASSWORD,
    ServerThread,
    build_environment,
    parks_results,
    slow_fake,
    with_fake_provider,
)
from .helpers import have_ffmpeg
from .provider_fakes import FAKE_KEY, FAKE_PASSWORD, FAKE_TOKEN, FakeOpenSubtitles

playwright_api = pytest.importorskip("playwright.sync_api")
expect = playwright_api.expect

pytestmark = pytest.mark.e2e


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def browser():
    with playwright_api.sync_playwright() as p:
        try:
            instance = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - browsers not installed
            pytest.skip(f"Chromium is not available: {exc}")
        yield instance
        instance.close()


def _job_status(page, label: str, timeout: int = 30_000) -> None:
    expect(page.locator(".header-side .badge").first).to_have_text(label, timeout=timeout)


def _open_new_job(page) -> None:
    page.wait_for_url(re.compile(r"#/jobs/\d+"))


@pytest.mark.skipif(not have_ffmpeg(), reason="ffmpeg/ffprobe needed for the embedded fixture")
def test_full_workflow_in_the_browser(browser, tmp_path: Path) -> None:
    config = build_environment(tmp_path)
    media = tmp_path / "media" / "movies"
    port = _free_port()
    server = ServerThread(config, slow_fake(0.15), port).start()
    errors: list[str] = []
    try:
        context = browser.new_context(
            viewport={"width": 1280, "height": 900}, accept_downloads=True
        )
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        url = server.url

        # Sign in (a wrong password first).
        page.goto(url)
        page.fill("#username", "admin")
        page.fill("#password", "not the password")
        page.keyboard.press("Enter")
        expect(page.locator(".callout-danger, .error").first).to_be_visible()
        page.fill("#password", PASSWORD)
        page.keyboard.press("Enter")
        page.wait_for_selector(".shell")

        # Discover the library and embedded tracks.
        for kind in ("library", "coverage"):
            page.goto(f"{url}/#/library?lib=movies")
            page.click(f"[data-scan={kind}]")
            _open_new_job(page)
            _job_status(page, "Completed")

        # Inspect coverage with a filter.
        page.goto(f"{url}/#/library?lib=movies")
        # External-file categories live in the advanced Filters panel (v1.2).
        page.click("[data-filters-toggle]")
        page.click("[data-cat=HAS_EN_ONLY]")
        expect(page.locator("table.table tbody tr")).to_have_count(4)
        page.click("[data-cat=HAS_EN_ONLY]")

        # Effective coverage: the production regression (embedded PT-BR tagged "por").
        for kind in ("library", "coverage"):
            page.goto(f"{url}/#/library?lib=tv")
            page.click(f"[data-scan={kind}]")
            _open_new_job(page)
            _job_status(page, "Completed")
        tv_summary = next(
            lib["summary"]
            for lib in page.request.get(f"{url}/api/status").json()["libraries"]
            if lib["key"] == "tv"
        )
        page.goto(f"{url}/#/")
        tv_card = page.locator(".library-card").filter(has_text="TV Shows")
        expect(tv_card.locator("[data-stat=ptbr_effective]")).to_have_text(
            str(tv_summary["ptbr_effective"])
        )
        expect(tv_card.locator("[data-stat=extract_ptbr]")).to_have_text("1")
        page.goto(f"{url}/#/library?lib=tv")
        page.click("[data-quick=ptbr_embedded]")
        rows = page.locator("table.table tbody tr")
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("PT-BR available")
        expect(rows.first).to_contain_text("Extract PT-BR (optional)")
        page.get_by_role("button", name=re.compile("S01E02")).click()
        dialog = page.locator("dialog")
        expect(dialog.locator("[data-item-coverage]")).to_contain_text("Português (Brasil)")
        expect(dialog.locator("[data-normalized]").filter(has_text="PT-BR")).to_have_count(1)
        expect(dialog.locator("[data-plan-translate]")).to_be_disabled()
        expect(dialog).to_contain_text("Translation is not offered")
        dialog.locator("[data-close]").first.click()

        # Single translation shows the existing coverage; retranslation needs an override.
        page.goto(f"{url}/#/translate")
        page.select_option("[data-pick-lib]", "tv")
        page.fill("[data-pick-q]", "S01E02")
        page.locator("[data-pick]").first.click()
        page.click("[data-preview]")
        expect(page.locator("[data-plan-coverage]")).to_contain_text("PT-BR available")
        # The evidence lists the existing tracks and files (never blank lines).
        evidence = page.locator("[data-plan-coverage] .evidence-list li")
        expect(evidence.filter(has_text="Português (Brasil)")).to_contain_text("stream #")
        assert all(text.strip() for text in evidence.all_inner_texts())
        expect(page.locator("[data-go]")).to_have_count(0)
        page.click("[data-override]")
        expect(page.locator("[data-go] input[name=override_ack]")).to_be_visible()
        expect(page.locator("[data-right]")).to_contain_text("retranslates anyway")

        # No-cost extraction of the embedded PT-BR track.
        page.goto(f"{url}/#/library?lib=tv&ptbr_embedded=1")
        page.get_by_role("button", name=re.compile("S01E02")).click()
        page.click("dialog [data-plan-extract-ptbr]")
        confirm = page.locator("dialog [data-confirm]")
        expect(confirm).to_contain_text(".pt-BR.srt")
        expect(confirm).to_contain_text("No OpenAI requests")
        page.check("dialog [data-confirm] input[name=ack]")
        page.click("dialog [data-confirm] button[type=submit]")
        _open_new_job(page)
        _job_status(page, "Completed")
        expect(page.get_by_text("No cost", exact=True)).to_be_visible()
        season = tmp_path / "media" / "tv" / "Sample Show" / "Season 01"
        extracted = season / "Sample.Show.S01E02.720p.WEB.x264-GROUP.pt-BR.srt"
        assert "Olá, turma." in extracted.read_text(encoding="utf-8")

        # Inspect embedded tracks, preview and run an extraction.
        page.goto(f"{url}/#/library?lib=movies")
        page.get_by_role("button", name=re.compile("Real Embedded")).click()
        page.click("dialog [data-detail-tab=embedded]")
        expect(page.locator("dialog").get_by_text("selected", exact=True)).to_be_visible()
        page.click("dialog [data-plan-extract]")
        page.check("dialog [data-confirm] input[name=ack]")
        page.click("dialog [data-confirm] button[type=submit]")
        _open_new_job(page)
        _job_status(page, "Completed")
        assert (media / "Real Embedded (2019)" / "Real Embedded.en.srt").exists()

        # Preview and confirm a (mocked) translation; observe progress; reconnect.
        page.goto(f"{url}/#/translate")
        page.fill("[data-pick-q]", "English Only")
        page.locator("[data-pick]").first.click()
        page.fill("#t-batch", "1")
        page.click("[data-preview]")
        expect(page.locator("[data-right]")).to_contain_text("English Only.pt-BR.srt")
        page.check("[data-go] input[name=ack]")
        page.click("[data-go] button[type=submit]")
        expect(page.locator("[data-right] .badge").first).to_have_text("Running")
        page.reload()  # closing/refreshing the browser must not affect the job
        assert "job=" in page.url
        expect(page.locator("[data-right] .badge").first).to_have_text("Completed", timeout=30_000)
        with page.expect_download() as download:
            page.locator("[data-right] a.btn-primary").click()
        text = Path(download.value.path()).read_text(encoding="utf-8")
        assert "[pt-BR] Hello there." in text
        jobs_text = page.request.get(f"{url}/api/jobs", params={"type": "translate"}).json()
        assert jobs_text["total"] == 1  # the reload created no duplicate

        # Create a batch job and interrupt it with a server restart.
        page.goto(f"{url}/#/library?lib=movies")
        page.wait_for_selector("[data-select-all]")
        page.click("[data-select-all]")
        page.click("[data-bulk-translate]")
        page.fill("#b-size", "1")
        page.click("dialog [data-batch] button[type=submit]")
        # Items already covered by PT-BR are excluded from the paid plan, with reasons.
        expect(page.locator("dialog [data-stat=covered]")).not_to_have_text("0")
        expect(page.locator("dialog [data-entry-status=SKIP]").first).to_be_visible()
        page.check("dialog [data-confirm] input[name=ack]")
        page.click("dialog [data-confirm] button[type=submit]")
        _open_new_job(page)
        _job_status(page, "Running")
        job_url = page.url
        server.stop()
        server = ServerThread(config, slow_fake(0.05), port).start()

        page.goto(job_url)
        _job_status(page, "Interrupted")
        page.click("[data-control=resume]")
        _job_status(page, "Completed", timeout=60_000)
        outputs = sorted(p.name for p in media.rglob("*.pt-BR.srt"))
        assert "Mp4.pt-BR.srt" in outputs and "Variant PT.pt-BR.srt" in outputs
        assert errors == []
    finally:
        server.stop()


def _sign_in(page, url: str) -> None:
    page.goto(url)
    page.fill("#username", "admin")
    page.fill("#password", PASSWORD)
    page.keyboard.press("Enter")
    page.wait_for_selector(".shell")


def _confirm(page) -> None:
    page.check("dialog [data-confirm] input[name=ack]")
    page.click("dialog [data-confirm] button[type=submit]")
    _open_new_job(page)
    _job_status(page, "Completed")


def test_v1_1_season_scope_provider_and_timing(browser, tmp_path: Path) -> None:
    """Season scope, OpenSubtitles search/download (fake API) and timing adjust/restore."""
    config = with_fake_provider(build_environment(tmp_path, real_video=False))
    season_dir = tmp_path / "media" / "tv" / "Parks and Recreation" / "Season 05"
    provider = FakeOpenSubtitles(results=parks_results())
    server = ServerThread(config, slow_fake(0.0), _free_port(), provider).start()
    errors: list[str] = []
    try:
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        url = server.url
        _sign_in(page, url)
        for kind in ("library", "coverage"):
            page.goto(f"{url}/#/library?lib=tv")
            page.click(f"[data-scan={kind}]")
            _open_new_job(page)
            _job_status(page, "Completed")

        # Season filter: options follow the show; the scope lives in the URL.
        page.goto(f"{url}/#/library?lib=tv")
        page.select_option("[data-show]", "Toast of London")
        expect(page.locator("[data-season] option")).to_have_text(
            ["All seasons", re.compile("Specials"), re.compile("Season 1")]
        )
        page.select_option("[data-season]", "0")
        expect(page.locator("table.table tbody tr")).to_have_count(1)
        page.select_option("[data-show]", "Parks and Recreation")
        # Season 0 does not exist for this show: reset to all seasons.
        expect(page.locator("[data-season]")).to_have_value("")
        page.select_option("[data-season]", "5")
        expect(page.locator("table.table tbody tr")).to_have_count(4)
        assert "season=5" in page.url and "Parks" in page.url

        # Filters survive navigating away and back.
        page.goto(f"{url}/#/")
        page.goto(f"{url}/#/library")
        expect(page.locator("[data-season]")).to_have_value("5")
        expect(page.locator("table.table tbody tr")).to_have_count(4)

        # A selection is cleared when the filters change.
        page.locator("[data-select]").first.check()
        expect(page.locator("[data-scope-summary]")).to_contain_text("1 item selected")
        page.click("[data-quick=translatable]")
        expect(page.locator("[data-scope-summary]")).to_contain_text("0")
        page.click("[data-quick=translatable]")

        # Batch search for the whole season (no downloads, no allowance used).
        page.click("[data-whole-season]")
        expect(page.locator("[data-scope-summary]")).to_contain_text("4 items in the entire season")
        page.click("[data-bulk-find]")
        expect(page.locator("dialog [data-scope-text]")).to_contain_text("Season 5")
        page.click("dialog [data-provider-batch] button[type=submit]")
        expect(page.locator("dialog [data-plan-scope]")).to_contain_text("Entire season (4)")
        expect(page.locator("dialog [data-stat=covered]")).to_have_text("1")  # E01 has PT-BR
        _confirm(page)
        assert provider.count("/api/v1/download") == 0

        # Recommendations and the provider filter reflect the stored results.
        page.goto(f"{url}/#/library?lib=tv&show=Parks%20and%20Recreation&season=5&provider_match=1")
        rows = page.locator("table.table tbody tr")
        expect(rows).to_have_count(3)
        expect(rows.first.locator("[data-recommendation]")).to_have_attribute(
            "data-recommendation", "download"
        )

        # Download only one episode, chosen individually.
        page.get_by_role("button", name=re.compile("S05E02")).click()
        page.click("dialog [data-find-subtitles]")
        expect(page.locator("dialog [data-results] tbody tr")).to_have_count(1)
        # Results for the other episodes are listed as not eligible, never offered.
        expect(page.locator("dialog details").filter(has_text="not eligible")).to_contain_text("3")
        page.click("dialog [data-download-file]")
        expect(page.locator("dialog [data-stat=download]")).to_have_text("1")
        expect(page.locator("dialog [data-stat=allowance]")).to_contain_text("20")
        _confirm(page)
        downloaded = season_dir / "Parks.and.Recreation.S05E02.720p.pt-BR.srt"
        assert downloaded.read_bytes().decode("utf-8").startswith("1\r\n00:00:01,000")
        assert provider.count("/api/v1/download") == 1

        # The inventory refresh changes the recommendation of the downloaded episode.
        page.goto(f"{url}/#/library?lib=tv&show=Parks%20and%20Recreation&season=5")
        row = page.locator("table.table tbody tr").filter(has_text="S05E02")
        expect(row.locator("[data-recommendation]")).to_have_attribute(
            "data-recommendation", "none"
        )

        # Season batch download: covered episodes are skipped with a reason.
        page.click("[data-whole-season]")
        page.click("[data-bulk-download]")
        page.click("dialog [data-provider-batch] button[type=submit]")
        expect(page.locator("dialog [data-stat=download]")).to_have_text("2")
        expect(page.locator("dialog [data-entry-status=SKIP]")).to_have_count(2)
        expect(page.locator("dialog [data-entry-status=SKIP]").first).to_contain_text(
            "already exist"
        )
        _confirm(page)
        for number in (3, 4):
            assert (season_dir / f"Parks.and.Recreation.S05E0{number}.720p.pt-BR.srt").exists()
        assert provider.count("/api/v1/download") == 3
        expect(page.locator("[data-job-scope]")).to_contain_text("Entire season (4)")

        # Timing adjustment with preview, backup and restore.
        original = downloaded.read_bytes()
        page.goto(f"{url}/#/library?lib=tv&show=Parks%20and%20Recreation&season=5")
        page.get_by_role("button", name=re.compile("S05E02")).click()
        page.click("dialog [data-detail-tab=external]")
        page.click(f"dialog [data-timing-file='{downloaded.name}']")
        page.click("dialog [data-step='1000']")
        page.click("dialog [data-step='500']")
        expect(page.locator("dialog [data-offset]")).to_have_value("1500")
        expect(page.locator("dialog [data-timing-preview] tbody tr").first).to_contain_text(
            "00:00:02,500"
        )
        assert downloaded.read_bytes() == original  # the preview is read-only
        page.click("dialog [data-plan-timing]")
        expect(page.locator("dialog [data-stat=offset]")).to_have_text("+1.500 s")
        _confirm(page)
        assert b"00:00:02,500 --> 00:00:04,000" in downloaded.read_bytes()

        page.goto(f"{url}/#/library?lib=tv&show=Parks%20and%20Recreation&season=5")
        page.get_by_role("button", name=re.compile("S05E02")).click()
        page.click("dialog [data-detail-tab=history]")
        page.locator("dialog [data-restore]").first.click()
        _confirm(page)
        assert downloaded.read_bytes() == original

        # Jobs can be filtered by category; settings never expose credentials.
        page.goto(f"{url}/#/jobs?filter=all&category=local_write")
        expect(page.locator(".job-row")).to_have_count(2)
        page.goto(f"{url}/#/settings?tab=opensubtitles")
        page.click("[data-provider-test]")
        expect(page.locator("[data-allowance]")).to_contain_text("17")
        content = page.content()
        for secret in (FAKE_KEY, FAKE_PASSWORD, FAKE_TOKEN):
            assert secret not in content
        assert errors == []
    finally:
        server.stop()


def test_v1_2_shell_themes_settings_and_mobile_navigation(browser, tmp_path: Path) -> None:
    """Grouped navigation, sidebar rail, theme preference, settings tabs and the mobile drawer."""
    config = with_fake_provider(build_environment(tmp_path, real_video=False))
    provider = FakeOpenSubtitles(results=parks_results())
    server = ServerThread(config, slow_fake(0.0), _free_port(), provider).start()
    errors: list[str] = []
    try:
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        url = server.url
        _sign_in(page, url)

        # Every primary page is reachable from the grouped sidebar.
        for label, route in (
            ("Library", "library"),
            ("Translate", "translate"),
            ("Jobs", "jobs"),
            ("Settings", "settings"),
            ("Dashboard", ""),
        ):
            page.click(f".sidebar .nav-link:has-text('{label}')")
            page.wait_for_url(re.compile(rf"#/{route}"))
            expect(page.locator(f".nav-link[data-route={route or 'dashboard'}]")).to_have_attribute(
                "aria-current", "page"
            )
            expect(page.locator("main h1")).to_have_text(label)

        # Collapsing the sidebar is remembered across reloads. Only the control for the
        # current state shows; the drawer's close button never shows on desktop.
        expect(page.locator(".sidebar-expand")).to_be_hidden()
        expect(page.locator("button.sidebar-close")).to_be_hidden()
        page.click(".sidebar-collapse")
        expect(page.locator(".shell")).to_have_class(re.compile("is-collapsed"))
        page.reload()
        expect(page.locator(".shell")).to_have_class(re.compile("is-collapsed"))
        expect(page.locator(".sidebar-collapse")).to_be_hidden()
        expect(page.locator("button.sidebar-close")).to_be_hidden()
        page.click(".sidebar-expand")
        expect(page.locator(".shell")).not_to_have_class(re.compile("is-collapsed"))

        # Theme: Dark and Light are explicit and remembered; System follows the OS.
        html_root = page.locator("html")
        for choice in ("dark", "light", "system"):
            page.click("[data-theme-menu]")
            page.click(f"[data-theme-choice={choice}]")
            if choice == "system":
                expect(html_root).not_to_have_attribute("data-theme", re.compile("."))
            else:
                expect(html_root).to_have_attribute("data-theme", choice)
        page.click("[data-theme-menu]")
        page.click("[data-theme-choice=dark]")
        page.reload()
        expect(html_root).to_have_attribute("data-theme", "dark")

        # Settings: tabs deep-link, unsaved changes are flagged and saves persist.
        page.goto(f"{url}/#/settings")
        expect(page.locator("[role=tab]")).to_have_count(5)
        page.click("#settings-tab-translation")
        page.wait_for_url(re.compile(r"tab=translation"))
        page.fill("#s-batch", "25")
        expect(page.locator("[data-defaults] [data-unsaved]")).to_be_visible()
        expect(page.locator("#settings-tab-translation")).to_have_class(re.compile("has-unsaved"))
        page.click("[data-defaults] button[type=reset]")
        expect(page.locator("[data-defaults] [data-unsaved]")).to_be_hidden()
        page.click("#settings-tab-general")
        page.fill("#s-page", "25")
        page.click("[data-general] button[type=submit]")
        expect(page.locator(".toast").first).to_be_visible()
        page.reload()
        expect(page.locator("#s-page")).to_have_value("25")
        page.goto(f"{url}/#/settings?tab=opensubtitles")
        expect(page.locator("#settings-panel-opensubtitles")).to_be_visible()

        # Jobs: summary tiles and category filters are URL state.
        page.goto(f"{url}/#/jobs")
        expect(page.locator("[data-count=all]")).to_have_text(re.compile(r"\d+"))
        page.select_option("[data-job-category]", "read_only")
        page.wait_for_url(re.compile(r"category=read_only"))

        # Opening the dashboard, settings and jobs never contacts OpenSubtitles.
        assert provider.calls == []

        # Mobile: the drawer opens, closes with Escape and on navigation.
        mobile = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        mobile.on("pageerror", lambda e: errors.append(str(e)))
        _sign_in(mobile, url)
        expect(mobile.locator(".sidebar")).not_to_be_in_viewport()
        mobile.click("[data-nav-open]")
        expect(mobile.locator(".sidebar")).to_be_in_viewport()
        expect(mobile.locator("[data-nav-open]")).to_have_attribute("aria-expanded", "true")
        mobile.keyboard.press("Escape")
        expect(mobile.locator(".sidebar")).not_to_be_in_viewport()
        expect(mobile.locator("[data-nav-open]")).to_be_focused()
        mobile.click("[data-nav-open]")
        mobile.click(".sidebar .nav-link:has-text('Jobs')")
        mobile.wait_for_url(re.compile(r"#/jobs"))
        expect(mobile.locator(".sidebar")).not_to_be_in_viewport()
        expect(mobile.locator("[data-nav-open]")).to_have_attribute("aria-expanded", "false")
        assert errors == []
    finally:
        server.stop()


def test_delete_subtitle_dialog_backup_and_restore(browser, tmp_path: Path) -> None:
    """Delete subtitle…: read-only dialog, exact wording, backup, removal and History restore."""
    config = build_environment(tmp_path, real_video=False)
    season = tmp_path / "media" / "tv" / "Parks and Recreation" / "Season 05"
    target = season / "Parks.and.Recreation.S05E01.720p.pt-BR.srt"
    original = target.read_bytes()
    server = ServerThread(config, slow_fake(0.0), _free_port()).start()
    errors: list[str] = []
    try:
        page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        url = server.url
        _sign_in(page, url)
        for kind in ("library", "coverage"):
            page.goto(f"{url}/#/library?lib=tv")
            page.click(f"[data-scan={kind}]")
            _open_new_job(page)
            _job_status(page, "Completed")

        page.goto(f"{url}/#/library?lib=tv&show=Parks%20and%20Recreation&season=5")
        page.get_by_role("button", name=re.compile("S05E01")).click()
        page.click("dialog [data-detail-tab=external]")
        page.click(f"dialog [data-delete-file='{target.name}']")
        # Opening the confirmation only creates a read-only plan.
        facts = page.locator("dialog [data-delete-facts]")
        expect(facts).to_contain_text(target.name)
        top = page.locator("dialog").last  # the confirmation sits above the item dialog
        expect(top).to_contain_text("Delete subtitle?")
        text = page.locator("dialog [data-delete-text]")
        expect(text).to_contain_text(
            "The selected subtitle will be removed from your media library."
        )
        expect(text).to_contain_text("A verified backup will be created before deletion.")
        expect(text).to_contain_text("You can restore the subtitle from History.")
        expect(text).to_contain_text("No video files will be modified.")
        expect(top).to_contain_text("This is the only available Brazilian Portuguese subtitle.")
        assert target.read_bytes() == original
        confirm = page.locator("dialog [data-confirm] button[type=submit]")
        confirm.focus()
        page.keyboard.press("Escape")  # dismissing the dialog deletes nothing
        assert target.exists()

        page.click(f"dialog [data-delete-file='{target.name}']")
        _confirm(page)
        assert not target.exists()
        assert (season / "Parks.and.Recreation.S05E01.720p.en.srt").exists()

        page.goto(f"{url}/#/library?lib=tv&show=Parks%20and%20Recreation&season=5")
        page.get_by_role("button", name=re.compile("S05E01")).click()
        page.click("dialog [data-detail-tab=history]")
        expect(page.locator("dialog").last).to_contain_text("Delete subtitle")
        expect(page.locator("dialog").last).to_contain_text("Verified backup")
        page.locator("dialog [data-restore]").first.click()
        _confirm(page)
        assert target.read_bytes() == original
        assert errors == []
    finally:
        server.stop()
