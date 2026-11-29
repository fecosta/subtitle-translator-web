"""Browser end-to-end test: the real frontend against the real app on fixtures.

Run with ``uv run pytest -m e2e`` (needs ``uv run playwright install chromium``).
Uses a fake OpenAI client and disposable media; never touches the NAS.
"""

from __future__ import annotations

import re
import socket
from pathlib import Path

import pytest

from .devserver import PASSWORD, ServerThread, build_environment, slow_fake
from .helpers import have_ffmpeg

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
