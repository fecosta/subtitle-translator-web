"""Screenshot harness for visual review (not a pytest module).

Starts the real application on disposable fixtures with a fake OpenAI client and
a fake OpenSubtitles API, seeds representative jobs through the public API
(scans, a provider search, a download, a mocked translation, a timing
adjustment, real local Auto Sync analyses and an applied synchronization) and
captures every page in light and dark themes at desktop, tablet and phone
widths::

    uv run python -m tests.screenshots /tmp/st-shots            # everything
    uv run python -m tests.screenshots /tmp/st-shots --quick    # desktop light only

Nothing touches real media, OpenAI or OpenSubtitles. Screenshots are review
evidence: keep them out of the repository.
"""

from __future__ import annotations

import argparse
import contextlib
import socket
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

from subtitle_web.engine import autosync

from .devserver import (
    PASSWORD,
    ServerThread,
    build_environment,
    parks_results,
    slow_fake,
    with_fake_provider,
)
from .provider_fakes import FakeOpenSubtitles, result

TERMINAL = {"completed", "partially_completed", "failed", "cancelled", "interrupted"}

VIEWPORTS = {
    "desktop": {"width": 1440, "height": 900},
    "laptop": {"width": 1280, "height": 800},
    "tablet": {"width": 768, "height": 1024},
    "mobile": {"width": 390, "height": 844},
}

_API = """async ([method, path, body]) => {
  const s = await (await fetch('/api/session')).json();
  const r = await fetch(path, {method, headers: {'Content-Type': 'application/json',
    'X-CSRF-Token': s.csrf_token}, body: body ? JSON.stringify(body) : undefined});
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new Error(path + ' ' + r.status + ' ' + JSON.stringify(data));
  return data;
}"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def call(page: Page, method: str, path: str, body: dict | None = None):
    return page.evaluate(_API, [method, path, body])


def wait_job(page: Page, job_id: int, timeout: float = 60) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = call(page, "GET", f"/api/jobs/{job_id}")
        if job["status"] in TERMINAL:
            return job
        time.sleep(0.3)
    raise RuntimeError(f"job {job_id} did not finish")


def confirm(page: Page, plan: dict, wait: bool = True) -> int:
    created = call(
        page,
        "POST",
        "/api/jobs",
        {
            "plan_id": plan["id"],
            "plan_hash": plan["plan_hash"],
            "confirm": True,
            "idempotency_key": f"shots-{plan['id']}-{time.time_ns()}",
        },
    )
    job_id = created["job"]["id"]
    if wait:
        wait_job(page, job_id)
    return job_id


def item_id(page: Page, library: str, query: str) -> dict:
    items = call(page, "GET", f"/api/library/items?library={library}&q={query}")["items"]
    return items[0]


# Analyses started by the "analysis in progress" shot wait here (stoppable) so the
# progress state can be captured; every other analysis runs at full speed.
ENGINE_DELAY = {"seconds": 0.0}


def _install_engine_delay() -> None:
    real = autosync.run_engine

    def delayed(request: dict, **kwargs):
        deadline = time.time() + ENGINE_DELAY["seconds"]
        while time.time() < deadline:
            if kwargs["should_stop"]():
                raise autosync.EngineStopped("cancelled", "The analysis was stopped")
            time.sleep(0.05)
        return real(request, **kwargs)

    autosync.run_engine = delayed


def _sync_analysis(page: Page, library: str, query: str, filename: str) -> str:
    item = item_id(page, library, query)
    sources = call(page, "GET", f"/api/sync/sources?item_id={item['id']}&filename={filename}")
    started = call(
        page,
        "POST",
        "/api/sync/analyze",
        {
            "item_id": item["id"],
            "filename": filename,
            "reference": sources["default"],
            "idempotency_key": f"shots-{time.time_ns()}",
        },
    )
    job = wait_job(page, started["job"]["id"], timeout=180)
    return job["items"][0]["validation"]["analysis_id"]


def _cancel_analyses(page: Page) -> None:
    """Stop the deliberately slowed analysis of the progress shot (keeps later shots idle)."""
    running = call(page, "GET", "/api/jobs?type=sync_analyze&status=running&status=pending")
    for job in running["jobs"]:
        call(page, "POST", f"/api/jobs/{job['id']}/cancel")
        wait_job(page, job["id"])


def seed_sync(page: Page) -> dict:
    """Auto Sync history: individual analyses, an applied result and a batch analysis."""
    _sync_analysis(page, "movies", "Sync Late", "Sync Late.pt-BR.srt")
    _sync_analysis(page, "movies", "Sync Wrong", "Sync Wrong.pt-BR.srt")
    edit = _sync_analysis(page, "movies", "Sync Edit", "Sync Edit.pt-BR.srt")
    plan = call(page, "POST", "/api/plans/sync-apply", {"analysis_ids": [edit]})
    apply_job = confirm(page, plan)
    episodes = call(page, "GET", "/api/library/items?library=tv&q=Sync.Show")["items"]
    plan = call(
        page,
        "POST",
        "/api/plans/sync-analysis",
        {
            "library": "tv",
            "item_ids": [e["id"] for e in episodes],
            "item_keys": {str(e["id"]): e["item_key"] for e in episodes},
            "scope": {"kind": "selection", "count": len(episodes)},
            "language": "pt-BR",
            "variant": "standard",
            "method": "audio",
        },
    )
    batch_job = confirm(page, plan)
    return {"sync_apply_job": apply_job, "sync_batch_job": batch_job}


def seed(page: Page) -> dict:
    """Representative history: scans, provider search/download, translation, timing."""
    for library in ("movies", "tv"):
        for kind in ("library", "coverage"):
            job = call(page, "POST", "/api/scans", {"libraries": [library], "kind": kind})
            wait_job(page, job["job_id"])
    season = {"kind": "season", "show": "Parks and Recreation", "season": "5", "count": 4}
    plan = call(
        page,
        "POST",
        "/api/plans/provider-search",
        {"library": "tv", "scope": season, "language": "pt-BR"},
    )
    confirm(page, plan)
    e02 = item_id(page, "tv", "S05E02")
    plan = call(
        page,
        "POST",
        "/api/plans/provider-download",
        {
            "library": "tv",
            "item_ids": [e02["id"]],
            "item_keys": {str(e02["id"]): e02["item_key"]},
            "choices": {str(e02["id"]): 7020},
            "language": "pt-BR",
            "mode": "alongside",
        },
    )
    confirm(page, plan)
    settings = call(page, "GET", "/api/settings")
    english = item_id(page, "movies", "English Only")
    plan = call(
        page,
        "POST",
        "/api/plans/translation",
        {
            "source_type": "library",
            "item_id": english["id"],
            "filename": "English Only.en.srt",
            "model": settings["defaults"]["model"],
            "source_lang": "en",
            "target_lang": "pt-BR",
            "batch_size": 2,
            "destination": "download_only",
            "budget_usd": None,
        },
    )
    translate_job = confirm(page, plan)
    plan = call(
        page,
        "POST",
        "/api/plans/timing",
        {
            "item_id": e02["id"],
            "filename": "Parks.and.Recreation.S05E02.720p.pt-BR.srt",
            "offset_ms": 1500,
        },
    )
    confirm(page, plan)
    return {"translate_job": translate_job, "e02": e02["id"], **seed_sync(page)}


Shot = Callable[[Page, str], None]


def _goto(page: Page, url: str, ready: str = ".shell") -> None:
    page.goto(url)
    page.wait_for_selector(ready)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(250)


def _open_item(page: Page, url: str, query: str, lib: str = "tv") -> None:
    _goto(page, f"{url}/#/library?lib={lib}&q={query.replace(' ', '%20')}")
    page.locator("[data-open]").first.click()
    page.wait_for_selector("dialog[open]")
    page.wait_for_timeout(250)


def _tab(page: Page, name: str) -> None:
    tab = page.locator(f"dialog [data-detail-tab={name}]")
    if tab.count():
        tab.first.click()
        page.wait_for_timeout(200)


def shots(state: dict) -> dict[str, Shot]:
    def dashboard(page, url):
        _goto(page, f"{url}/#/dashboard")

    def library_movies(page, url):
        _goto(page, f"{url}/#/library?lib=movies")

    def library_tv_season(page, url):
        _goto(page, f"{url}/#/library?lib=tv&show=Parks%20and%20Recreation&season=5")

    def library_selection(page, url):
        library_tv_season(page, url)
        boxes = page.locator("[data-select]")
        for index in range(min(2, boxes.count())):
            boxes.nth(index).check()
        page.wait_for_timeout(200)

    def detail_overview(page, url):
        _open_item(page, url, "S01E02")

    def detail_external(page, url):
        _open_item(page, url, "S05E02")
        _tab(page, "external")

    def detail_embedded(page, url):
        _open_item(page, url, "S01E02")
        _tab(page, "embedded")

    def find_results(page, url):
        _open_item(page, url, "S05E03")
        page.locator("dialog [data-find-subtitles], dialog [data-detail-tab=find]").first.click()
        page.wait_for_selector("dialog [data-search-state], dialog [data-results]")
        page.wait_for_timeout(300)

    def download_plan(page, url):
        find_results(page, url)
        page.locator("dialog [data-download-file]").first.click()
        page.wait_for_selector("dialog [data-confirm]")
        page.wait_for_timeout(300)

    def timing(page, url):
        _open_item(page, url, "S05E02")
        _tab(page, "external")
        page.locator("dialog [data-timing-file]").first.click()
        page.wait_for_selector("dialog [data-offset]")
        page.locator("dialog [data-step='1000']").click()
        page.wait_for_selector("dialog [data-timing-preview]")
        page.wait_for_timeout(500)

    def backups(page, url):
        _open_item(page, url, "S05E02")
        page.locator("dialog [data-history], dialog [data-detail-tab=history]").first.click()
        page.wait_for_selector("dialog [data-backups]")
        page.wait_for_timeout(300)

    def translate(page, url):
        _goto(page, f"{url}/#/translate")
        page.fill("[data-pick-q]", "English Only")
        page.wait_for_timeout(500)
        page.locator("[data-pick]").first.click()
        page.click("[data-preview]")
        page.wait_for_selector("[data-right] [data-go], [data-right] .callout")
        page.wait_for_timeout(300)

    def jobs(page, url):
        _goto(page, f"{url}/#/jobs")

    def job_detail(page, url):
        _goto(page, f"{url}/#/jobs/{state['translate_job']}")

    def settings(page, url):
        _goto(page, f"{url}/#/settings")

    def sync_open(page, url, query: str, filename: str, lib: str = "movies") -> None:
        _open_item(page, url, query, lib)
        _tab(page, "external")
        page.locator(f"dialog [data-sync-file='{filename}']").click()
        page.wait_for_selector("dialog [data-sync-refs]")
        page.wait_for_timeout(300)

    def sync_scroll(page, selector: str) -> None:
        page.locator(selector).first.scroll_into_view_if_needed()
        page.evaluate("(s) => document.querySelector(s).scrollIntoView({block: 'start'})", selector)
        page.wait_for_timeout(200)

    def sync_detail(page, url):
        _open_item(page, url, "Sync Fine", "movies")
        _tab(page, "external")

    def sync_audio(page, url):
        sync_open(page, url, "Sync Fine", "Sync Fine.pt-BR.srt")

    def sync_reference(page, url):
        sync_open(page, url, "Sync Demo", "Sync Demo.pt-BR.srt")
        page.locator("dialog .choice").filter(has_text="Sync Demo.en.srt").click()
        page.wait_for_timeout(150)

    def sync_progress(page, url):
        _cancel_analyses(page)
        ENGINE_DELAY["seconds"] = 120.0
        try:
            sync_open(page, url, "Sync Old", "Sync Old.pt-BR.srt")
            page.click("dialog [data-sync-analyze]")
            page.wait_for_selector("dialog [data-sync-progress]")
            page.wait_for_timeout(1500)
        finally:
            ENGINE_DELAY["seconds"] = 0.0

    def sync_result(page, url):
        sync_open(page, url, "Sync Late", "Sync Late.pt-BR.srt")
        sync_scroll(page, "dialog [data-sync-result]")

    def sync_preview(page, url):
        sync_open(page, url, "Sync Late", "Sync Late.pt-BR.srt")
        sync_scroll(page, "dialog [data-sync-samples]")

    def sync_evidence(page, url):
        sync_open(page, url, "Sync Late", "Sync Late.pt-BR.srt")
        page.click("dialog [data-sync-evidence] summary")
        sync_scroll(page, "dialog [data-sync-sections]")

    def sync_low_quality(page, url):
        sync_open(page, url, "Sync Wrong", "Sync Wrong.pt-BR.srt")
        sync_scroll(page, "dialog [data-sync-result]")

    def sync_apply_plan(page, url):
        sync_open(page, url, "Sync Late", "Sync Late.pt-BR.srt")
        page.click("dialog [data-sync-apply]")
        page.wait_for_selector("dialog [data-confirm]")
        page.wait_for_timeout(300)

    def sync_history(page, url):
        _open_item(page, url, "Sync Edit", "movies")
        page.locator("dialog [data-detail-tab=history]").click()
        page.wait_for_selector("dialog [data-backups]")
        page.wait_for_timeout(300)

    def sync_batch_dialog(page, url):
        _goto(page, f"{url}/#/library?lib=tv&show=Sync%20Show&season=1")
        boxes = page.locator("[data-select]")
        for index in range(boxes.count()):  # row boxes: the header is hidden on phones
            boxes.nth(index).check()
        page.click("button[aria-label='More batch actions']")
        page.click("[data-bulk-sync]")
        page.wait_for_selector("dialog [data-sync-batch]")
        page.wait_for_timeout(250)

    def sync_batch_review(page, url):
        _goto(page, f"{url}/#/jobs/{state['sync_batch_job']}")
        page.wait_for_selector("[data-sync-review]:visible")
        page.wait_for_timeout(250)

    def sync_batch_plan(page, url):
        sync_batch_review(page, url)
        page.click("[data-sync-select-applicable]")
        page.click("[data-sync-apply-selected]")
        page.wait_for_selector("dialog [data-confirm]")
        page.wait_for_timeout(300)

    def sync_job(page, url):
        _goto(page, f"{url}/#/jobs/{state['sync_apply_job']}")

    def sync_settings(page, url):
        _goto(page, f"{url}/#/settings?tab=system")
        page.wait_for_selector("[data-auto-sync-status]")

    return {
        "dashboard": dashboard,
        "library-movies": library_movies,
        "library-tv-season": library_tv_season,
        "library-selection": library_selection,
        "detail-overview": detail_overview,
        "detail-external": detail_external,
        "detail-embedded": detail_embedded,
        "find-results": find_results,
        "download-plan": download_plan,
        "timing": timing,
        "backups": backups,
        "translate": translate,
        "jobs": jobs,
        "job-detail": job_detail,
        "settings": settings,
        "sync-detail": sync_detail,
        "sync-audio": sync_audio,
        "sync-reference": sync_reference,
        "sync-progress": sync_progress,
        "sync-result": sync_result,
        "sync-preview": sync_preview,
        "sync-evidence": sync_evidence,
        "sync-low-quality": sync_low_quality,
        "sync-apply-plan": sync_apply_plan,
        "sync-history": sync_history,
        "sync-batch-dialog": sync_batch_dialog,
        "sync-batch-review": sync_batch_review,
        "sync-batch-plan": sync_batch_plan,
        "sync-job": sync_job,
        "sync-settings": sync_settings,
    }


RESPONSIVE = {
    "dashboard",
    "library-tv-season",
    "library-selection",
    "detail-overview",
    "detail-embedded",
    "find-results",
    "download-plan",
    "timing",
    "backups",
    "translate",
    "jobs",
    "job-detail",
    "settings",
    "sync-detail",
    "sync-audio",
    "sync-reference",
    "sync-progress",
    "sync-result",
    "sync-preview",
    "sync-low-quality",
    "sync-apply-plan",
    "sync-history",
    "sync-batch-dialog",
    "sync-batch-review",
    "sync-batch-plan",
    "sync-job",
    "sync-settings",
}


def _capture(page: Page, target: Path) -> None:
    """Dialogs cover the viewport: capture just that. Pages: the whole page from the top."""
    if page.locator("dialog[open]").count():
        page.screenshot(path=target)
        return
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(100)
    page.screenshot(path=target, full_page=True)


def _context(browser, viewport: str, theme: str):
    context = browser.new_context(viewport=VIEWPORTS[viewport], color_scheme=theme)
    script = f"try {{ localStorage.setItem('st-theme', '{theme}'); }} catch (e) {{}}"
    context.add_init_script(script)
    return context


def _login(page: Page, url: str) -> None:
    page.goto(url)
    page.fill("#password", PASSWORD)
    page.keyboard.press("Enter")
    page.wait_for_selector(".shell")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--quick", action="store_true", help="desktop light theme only")
    parser.add_argument("--only", nargs="*", help="shot names to capture")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    results = [
        *parks_results(),
        result(
            7031,
            season=5,
            episode=3,
            title="Parks and Recreation",
            year=2012,
            release="Parks.and.Recreation.S05E03.1080p.WEB-DL",
            hi=True,
            trusted=True,
            downloads=2400,
        ),
    ]
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="st-shots-") as tmp:
        config = with_fake_provider(build_environment(Path(tmp), sync_fixtures=True))
        _install_engine_delay()
        provider = FakeOpenSubtitles(results=results)
        server = ServerThread(config, slow_fake(0.02), _free_port(), provider).start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                context = _context(browser, "desktop", "light")
                page = context.new_page()
                _login(page, server.url)
                state = seed(page)
                context.close()
                plan = []
                for theme in ("light",) if args.quick else ("light", "dark"):
                    for name in shots(state):
                        plan.append(("desktop", theme, name))
                if not args.quick:
                    for viewport in ("tablet", "mobile"):
                        for theme in ("light", "dark"):
                            for name in sorted(RESPONSIVE):
                                plan.append((viewport, theme, name))
                    for theme in ("light", "dark"):
                        for name in ("dashboard", "library-movies", "library-tv-season"):
                            plan.append(("laptop", theme, name))
                if args.only:
                    plan = [entry for entry in plan if entry[2] in args.only]
                login_done = set()
                for viewport, theme, name in plan:
                    key = (viewport, theme)
                    target = args.out / viewport / theme / f"{name}.png"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    context = _context(browser, viewport, theme)
                    page = context.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
                    try:
                        if key not in login_done:
                            login_page = context.new_page()
                            login_page.goto(server.url)
                            login_page.wait_for_selector("#password")
                            login_page.wait_for_timeout(300)
                            shot_dir = args.out / viewport / theme
                            login_page.screenshot(path=shot_dir / "login.png", full_page=True)
                            login_page.close()
                            login_done.add(key)
                        _login(page, server.url)
                        shots(state)[name](page, server.url)
                        _capture(page, target)
                        if name == "sync-progress":
                            _cancel_analyses(page)
                        if errors:
                            failures.append(f"{viewport}/{theme}/{name}: page errors {errors}")
                    except Exception as exc:  # noqa: BLE001 - keep capturing the rest
                        failures.append(f"{viewport}/{theme}/{name}: {exc}")
                        with contextlib.suppress(Exception):
                            page.screenshot(path=target.with_suffix(".failed.png"), full_page=True)
                    finally:
                        context.close()
                browser.close()
        finally:
            server.stop()
    for line in failures:
        print("FAILED", line, file=sys.stderr)
    print(f"Screenshots in {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
