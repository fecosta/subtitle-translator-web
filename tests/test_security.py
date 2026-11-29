"""Authentication, CSRF/origin, network and host restrictions, limits and secrets."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from subtitle_web.auth import SESSION_COOKIE, hash_password, verify_password
from subtitle_web.web.app import create_app
from subtitle_web.web.routes import api as protected_router

from .conftest import PASSWORD, TEST_KEY, Api, make_client, with_config
from .helpers import FakeOpenAI, auth_error, srt_text, write_srt

EVIL = "http://evil.example"


def _protected_routes() -> list[tuple[str, str]]:
    routes = []
    for route in protected_router.routes:
        path = route.path
        assert path.startswith("/api/")
        for method in sorted(getattr(route, "methods", set()) - {"HEAD", "OPTIONS"}):
            concrete = path.replace("{job_id}", "1").replace("{item_id}", "1")
            routes.append((method, concrete.replace("{plan_id}", "1")))
    return routes


def test_every_api_route_requires_a_session(anon: Api) -> None:
    routes = _protected_routes()
    assert len(routes) > 20
    for method, path in routes:
        response = anon.client.request(method, path, headers={"Origin": "http://localhost"})
        assert response.status_code == 401, (method, path, response.status_code)


def test_health_is_public_and_minimal(anon: Api) -> None:
    response = anon.get("/healthz", headers={"Host": "anything.example"})
    assert response.status_code == 200 and response.json() == {"status": "ok"}


def test_login_logout_and_cookie_flags(anon: Api) -> None:
    assert anon.login("wrong password").status_code == 401
    response = anon.login()
    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert f"{SESSION_COOKIE}=" in cookie and "httponly" in cookie and "samesite=strict" in cookie
    assert anon.get("/api/status").status_code == 200
    assert anon.post("/api/logout").status_code == 200
    assert anon.get("/api/status").status_code == 401


def test_failed_logins_are_rate_limited(anon: Api) -> None:
    for _ in range(5):
        assert anon.login("wrong password").status_code == 401
    blocked = anon.login()  # even the right password is refused for now
    assert blocked.status_code == 429 and "retry-after" in blocked.headers


def test_login_requires_same_origin(anon: Api) -> None:
    response = anon.client.post(
        "/api/login", json={"username": "admin", "password": PASSWORD}, headers={"Origin": EVIL}
    )
    assert response.status_code == 403


def test_state_changes_require_csrf_and_same_origin(api: Api) -> None:
    body = {"kind": "library"}
    no_token = api.client.post("/api/scans", json=body, headers={"Origin": "http://localhost"})
    assert no_token.status_code == 403
    wrong = api.post("/api/scans", json=body, headers={"X-CSRF-Token": "x" * 43})
    assert wrong.status_code == 403
    cross_origin = api.post("/api/scans", json=body, headers={"Origin": EVIL})
    assert cross_origin.status_code == 403
    cross_site = api.client.post(
        "/api/scans",
        json=body,
        headers={"X-CSRF-Token": api.csrf or "", "Sec-Fetch-Site": "cross-site"},
    )
    assert cross_site.status_code == 403
    assert api.post("/api/scans", json=body).status_code == 202


def test_no_cors_headers_for_foreign_origins(api: Api) -> None:
    response = api.client.options(
        "/api/jobs", headers={"Origin": EVIL, "Access-Control-Request-Method": "POST"}
    )
    assert "access-control-allow-origin" not in response.headers


def test_untrusted_networks_and_unknown_hosts_are_refused(config: Any) -> None:
    app = create_app(config, openai_factory=lambda _k, _t: FakeOpenAI(), start_worker=False)
    with TestClient(app, base_url="http://localhost", client=("203.0.113.9", 4000)) as outside:
        assert outside.get("/healthz").status_code == 403
        assert outside.get("/").status_code == 403
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 4000)) as inside:
        assert inside.get("/", headers={"Host": "evil.example"}).status_code == 400
        assert inside.get("/").status_code == 200


def test_unauthorized_paid_requests_never_reach_openai(
    api: Api, fake_openai: FakeOpenAI, media: Any
) -> None:
    write_srt(media / "movies" / "Film (2020)" / "Film.en.srt")
    (media / "movies" / "Film (2020)" / "Film.mkv").write_text('{"streams": []}')
    api.scan("library", ["movies"])
    sub = api.get("/api/library/subtitles", params={"library": "movies"}).json()[0]
    plan = api.post(
        "/api/plans/translation",
        json={
            "source_type": "library",
            "item_id": sub["item_id"],
            "filename": sub["filename"],
            "model": "gpt-4.1-mini",
            "source_lang": "en",
            "target_lang": "pt-BR",
            "batch_size": 10,
        },
    ).json()
    body = {"plan_id": plan["id"], "plan_hash": plan["plan_hash"], "idempotency_key": "k" * 16}
    session = dict(api.client.cookies)
    api.client.cookies.clear()
    anonymous = api.client.post(
        "/api/jobs", json={**body, "confirm": True}, headers={"Origin": "http://localhost"}
    )
    assert anonymous.status_code == 401
    api.client.cookies.update(session)
    assert api.post("/api/jobs", json=body).status_code == 422  # explicit confirm missing
    assert api.post("/api/jobs", json={**body, "confirm": False}).status_code == 422
    unsigned = api.client.post(
        "/api/jobs", json={**body, "confirm": True}, headers={"Origin": "http://localhost"}
    )
    assert unsigned.status_code == 403
    api.run_jobs()
    assert fake_openai.calls == []
    assert api.get("/api/jobs", params={"type": "translate"}).json()["total"] == 0


def test_paid_jobs_need_a_configured_key(config: Any, fake_probe: None, media: Any) -> None:
    write_srt(media / "movies" / "Film (2020)" / "Film.en.srt")
    (media / "movies" / "Film (2020)" / "Film.mkv").write_text('{"streams": []}')
    with make_client(with_config(config, openai_api_key=None), FakeOpenAI()) as client:
        api = Api(client)
        api.login()
        assert api.get("/api/settings").json()["openai"]["configured"] is False
        api.scan("library", ["movies"])
        sub = api.get("/api/library/subtitles", params={"library": "movies"}).json()[0]
        plan = api.post(
            "/api/plans/translation",
            json={
                "source_type": "library",
                "item_id": sub["item_id"],
                "filename": sub["filename"],
                "model": "gpt-4.1-mini",
                "source_lang": "en",
                "target_lang": "pt-BR",
                "batch_size": 10,
            },
        ).json()
        refused = api.confirm(plan)
        assert refused.status_code == 409 and "not configured" in refused.json()["detail"]


def test_request_body_limits(api: Api) -> None:
    big = api.client.post(
        "/api/scans",
        content=b"{" + b" " * (1024 * 1024 + 10) + b"}",
        headers={**api._headers(None), "Content-Type": "application/json"},
    )
    assert big.status_code == 413


def test_security_headers_on_pages_and_api(api: Api) -> None:
    for path in ("/", "/api/status", "/static/js/app.js"):
        headers = api.get(path).headers
        assert "default-src 'self'" in headers["content-security-policy"]
        assert "frame-ancestors 'none'" in headers["content-security-policy"]
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["x-frame-options"] == "DENY"
    assert api.get("/api/status").headers["cache-control"] == "no-store"


def test_settings_cannot_widen_server_side_configuration(api: Api, config: Any) -> None:
    response = api.put("/api/settings", json={"libraries": {"movies": {"subdir": "../../etc"}}})
    assert response.status_code in (400, 422)
    response = api.put("/api/settings", json={"openai_base_url": "http://evil.example"})
    assert response.status_code in (200, 422)  # unknown fields are ignored, never stored
    settings = api.get("/api/settings").json()
    assert "evil.example" not in json.dumps(settings)
    assert TEST_KEY not in json.dumps(settings)
    assert [lib["path"] for lib in settings["libraries"]] == [str(r.path) for r in config.roots]


def test_secrets_never_leave_the_server(
    api: Api, fake_openai: FakeOpenAI, media: Any, caplog: pytest.LogCaptureFixture
) -> None:
    write_srt(media / "movies" / "Film (2020)" / "Film.en.srt")
    (media / "movies" / "Film (2020)" / "Film.mkv").write_text('{"streams": []}')
    api.scan("library", ["movies"])
    leaked_in_error = auth_error()  # message embeds a key-shaped string
    leaked_in_error.args = (f"Incorrect API key provided: {TEST_KEY}",)
    fake_openai.script = [leaked_in_error]
    sub = api.get("/api/library/subtitles", params={"library": "movies"}).json()[0]
    plan = api.post(
        "/api/plans/translation",
        json={
            "source_type": "library",
            "item_id": sub["item_id"],
            "filename": sub["filename"],
            "model": "gpt-4.1-mini",
            "source_lang": "en",
            "target_lang": "pt-BR",
            "batch_size": 10,
        },
    ).json()
    job_id = api.confirm(plan).json()["job"]["id"]
    with caplog.at_level(logging.DEBUG):
        api.run_jobs()
    job = api.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "failed"
    bodies = [
        api.get(path).text
        for path in (
            "/api/session",
            "/api/status",
            "/api/settings",
            f"/api/jobs/{job_id}",
            "/api/jobs",
            "/",
        )
    ]
    for text in [*bodies, json.dumps(job)]:
        assert TEST_KEY not in text
    assert "sk-abc123456789xyz" not in json.dumps(job)
    assert fake_openai.calls[0]["model"] == "gpt-4.1-mini"  # key went to OpenAI only


def test_password_hashing() -> None:
    stored = hash_password("correct horse battery")
    assert stored.startswith("scrypt:") and "correct" not in stored
    assert verify_password("correct horse battery", stored)
    assert not verify_password("correct horse batterY", stored)
    assert not verify_password("anything", "not-a-hash")
    with pytest.raises(ValueError):
        hash_password("short")


def test_upload_content_is_not_trusted(api: Api) -> None:
    hostile = srt_text(["<script>alert(1)</script>", '{"subtitles": []}'])
    response = api.client.post(
        "/api/uploads",
        files={"file": ("x.srt", hostile.encode(), "text/plain")},
        headers=api._headers(None),
    )
    assert response.status_code == 201
    # Served only as JSON metadata, never rendered by the server.
    assert response.headers["content-type"].startswith("application/json")
