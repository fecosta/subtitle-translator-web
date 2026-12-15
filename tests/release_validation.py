"""Isolated release validation of language verification and deletion on a real mount.

Runs the real application (real worker, HTTP API, storage checks) inside the candidate
image, on fixtures it creates in a scratch folder and removes again. The scratch folder
must be mounted *as* the NAS mount point, so production media is not even visible, and
the container has no network: nothing can reach a paid API. See docs/deployment.md §14h::

    python /validation/release_validation.py detector     # language detector only
    python /validation/release_validation.py storage      # the whole deletion workflow

Nothing here is part of the shipped package.
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import platform
import resource
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from language_corpus import EN, PL, PT_BR  # noqa: E402

PASSWORD = uuid.uuid4().hex
NAME = "Film.pt-BR.srt"
GALICIAN = [
    "Onde estabas onte pola noite? Chameite tres veces por teléfono.",
    "Quedei na oficina ata moi tarde e o teléfono quedou sen batería.",
    "Poderías mandar unha mensaxe. Estabamos preocupados por ti.",
    "Xa o sei, e síntoo moito. Non volverá a pasar nunca máis.",
    "Queres un café antes de saír para a estación?",
    "Non, grazas. Coido que debemos ir agora, o tren sae axiña.",
    "Colliches os documentos que pediu o avogado?",
    "Están no cartafol azul enriba da mesa da cociña.",
    "Daquela imos. Non quero perder esta xuntanza de ningún xeito.",
    "Por que estás tan nervioso con isto? É só unha conversa.",
]
results: list[tuple[str, bool]] = []


def check(name: str, ok: Any, detail: Any = "") -> None:
    results.append((name, bool(ok)))
    print(
        f"{'PASS' if ok else 'FAIL'}  {name}{f'  [{detail}]' if detail != '' else ''}", flush=True
    )


def srt(texts: list[str]) -> bytes:
    cues = []
    for i, text in enumerate(texts):
        start = f"00:{i // 20:02d}:{i % 20 * 3:02d}"
        cues.append(f"{i + 1}\n{start},000 --> {start[:-2]}{i % 20 * 3 + 2:02d},000\n{text}\n")
    return "\n".join(cues).encode()


def memory() -> dict[str, float]:
    peak = Path("/sys/fs/cgroup/memory.peak")
    return {
        "process_peak_mib": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
        "container_peak_mib": (
            round(int(peak.read_text()) / 2**20, 1) if peak.exists() else float("nan")
        ),
    }


# ------------------------------------------------------------------ detector


def detector() -> None:
    from importlib import metadata

    attempts: list[Any] = []

    def refuse(_self: socket.socket, address: Any) -> None:
        attempts.append(address)
        raise OSError("network disabled by the validation")

    socket.socket.connect = refuse  # type: ignore[method-assign]
    print(f"platform {platform.machine()}, python {platform.python_version()}, {memory()}")
    from subtitle_web.engine.language import detect_language

    check("py3langid 0.4.0 installed", metadata.version("py3langid") == "0.4.0")
    import py3langid
    from py3langid.langid import MODEL_FILE

    bundled = Path(py3langid.__file__).parent / MODEL_FILE
    check("bundled model is a local file", bundled.is_file(), bundled)
    started = time.perf_counter()
    first = detect_language(srt(EN), "en")
    print(f"first detection, model load included: {time.perf_counter() - started:.2f} s")
    check("English detected", (first.status, first.detected) == ("match", "en"), first.detected)
    pt = detect_language(srt(PT_BR), "pt-BR")
    check("Portuguese detected", (pt.status, pt.detected) == ("match", "pt"), pt.detected)
    wrong = detect_language(srt(PL), "pt-BR")
    check("Polish named pt-BR is a mismatch", wrong.status == "mismatch", wrong.detected)
    gl = detect_language(srt(GALICIAN), "pt-BR")
    check("confusable Galician stays inconclusive", gl.status == "inconclusive", gl.status)
    short = detect_language(srt(["Ok.", "Yes."]), "en")
    check("insufficient content stays inconclusive", short.status == "inconclusive", short.status)
    mixed = detect_language(srt(EN + PL), "en")
    check("mixed content stays inconclusive", mixed.status == "inconclusive", mixed.status)
    large = srt([f"{text} {n}" for n in range(60) for text in PT_BR])  # 1200 cues, an episode
    times = []
    for _ in range(20):
        started = time.perf_counter()
        detect_language(large, "pt-BR")
        times.append(time.perf_counter() - started)
    times.sort()
    print(f"1200-cue file: median {times[10] * 1000:.0f} ms, max {times[-1] * 1000:.0f} ms")
    check("no network was attempted", not attempts, attempts or "")
    print(f"after detection: {memory()}")


# ------------------------------------------------------------------ the application


class Client:
    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.csrf = ""
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def call(self, method: str, url: str, body: Any = None) -> tuple[int, Any]:
        request = urllib.request.Request(  # noqa: S310 - loopback only
            self.base + url,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Origin": self.base,
                "Content-Type": "application/json",
                **({"X-CSRF-Token": self.csrf} if self.csrf else {}),
            },
        )
        try:
            with self.opener.open(request, timeout=60) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def ok(self, method: str, url: str, body: Any = None) -> Any:
        status, data = self.call(method, url, body)
        if status >= 400:
            raise RuntimeError(f"{method} {url}: {status} {data}")
        return data

    def job(self, job_id: int) -> dict:
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            job = self.ok("GET", f"/api/jobs/{job_id}")
            if job["status"] not in ("pending", "running"):
                return job
            time.sleep(0.1)
        raise RuntimeError(f"job {job_id} did not settle")

    def confirm(self, plan: dict) -> tuple[int, Any]:
        return self.call(
            "POST",
            "/api/jobs",
            {
                "plan_id": plan["id"],
                "plan_hash": plan["plan_hash"],
                "confirm": True,
                "idempotency_key": uuid.uuid4().hex,
            },
        )

    def run(self, plan: dict) -> dict:
        status, data = self.confirm(plan)
        if status >= 400:
            raise RuntimeError(f"not confirmed: {data}")
        return self.job(data["job"]["id"])

    def film(self) -> dict:
        items = self.ok("GET", "/api/library/items?library=movies")["items"]
        return self.ok("GET", f"/api/library/items/{items[0]['id']}")

    def scan(self) -> dict:
        self.job(self.ok("POST", "/api/scans", {"kind": "library", "libraries": None})["job_id"])
        return self.film()


@contextmanager
def application(config: Any, *, start_worker: bool = True) -> Any:
    """The real application served on loopback, as after a container start."""
    import uvicorn

    from subtitle_web.web.app import create_app

    app = create_app(config, start_worker=start_worker)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    started = time.perf_counter()
    thread.start()
    while not server.started:
        if not thread.is_alive() or time.perf_counter() - started > 60:
            raise RuntimeError("the application did not start")
        time.sleep(0.02)
    client = Client(port)
    client.startup = time.perf_counter() - started  # type: ignore[attr-defined]
    client.csrf = client.ok("POST", "/api/login", {"username": "admin", "password": PASSWORD})[
        "csrf_token"
    ]
    try:
        yield client, app.state.services
    finally:
        server.should_exit = True
        thread.join(100)


def interrupt(client: Client, services: Any, film: dict) -> tuple[int, int]:
    """Leave the state of a crash right after ``unlink``: backup verified, nothing recorded."""
    from subtitle_web import subtitles as subs

    plan = client.ok(
        "POST", "/api/plans/delete-subtitle", {"item_id": film["id"], "filename": NAME}
    )
    _status, created = client.confirm(plan)
    claimed = services.store.claim_next()
    assert claimed["id"] == created["job"]["id"]
    params = claimed["params"]["job"]
    path = services.config.root("movies").path / params["subtitle_rel"]
    common = {k: params[k] for k in ("subtitle_rel", "item_key")}
    op_id = services.ops.start(
        kind="subtitle_delete",
        library_key="movies",
        filename=NAME,
        expected_sha256=params["expected_sha256"],
        job_id=claimed["id"],
        plan_id=claimed.get("plan_id"),
        **common,
    )
    backup = services.backups.create(
        path.read_bytes(),
        library_key="movies",
        reason=subs.DELETE_REASON,
        operation_id=op_id,
        **common,
    )
    services.ops.update(op_id, backup_id=backup["backup_id"], status="publishing")
    os.unlink(path)
    return claimed["id"], op_id


def settled(services: Any, op_id: int, seconds: float = 20) -> str:
    """The operation's status once the worker had its chance to reconcile it."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and services.worker.last_heartbeat == 0:
        time.sleep(0.05)
    return services.ops.get(op_id)["status"]


def storage() -> None:
    from subtitle_web.auth import hash_password
    from subtitle_web.config import load_config

    mount = Path(os.environ["ST_NAS_MOUNT_POINT"])
    if list(mount.iterdir()):
        raise SystemExit(f"{mount} is not empty: mount a new, empty scratch folder there")
    base = mount / f"st-validation-{uuid.uuid4().hex[:8]}"
    folder = base / "movies" / "Film (2020)"
    config = load_config(
        {
            **os.environ,
            "ST_MOVIES_ROOT": str(base / "movies"),
            "ST_TV_ROOT": str(base / "tv"),
            "ST_ADMIN_PASSWORD_HASH": hash_password(PASSWORD),
            "ST_ALLOWED_HOSTS": "127.0.0.1",
            "OPENAI_API_KEY": "",
        }
    )
    print(f"platform {platform.machine()}, mount {mount}, scratch {base.name}")
    try:
        folder.mkdir(parents=True)
        (base / "tv").mkdir()
        workflow(config, folder)
    finally:
        # Only what this run created, below its own uniquely named folder.
        shutil.rmtree(base)
        check("only the scratch fixtures were removed", list(mount.iterdir()) == [])


def workflow(config: Any, folder: Path) -> None:
    target, other = folder / NAME, folder / "Film.en.srt"
    subprocess.run(  # noqa: S603 - fixed command, generated media
        [  # noqa: S607
            *("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:d=2"),
            *("-c:v", "mpeg4", str(folder / "Film.mkv")),
        ],
        check=True,
    )
    original = srt(PL)
    target.write_bytes(original)
    other.write_bytes(srt(EN))

    def untouched() -> str:
        files = sorted(p for p in folder.iterdir() if p.name != NAME)
        return json.dumps([(p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in files])

    others = untouched()

    def plan_delete(client: Client, film: dict) -> dict:
        return client.ok(
            "POST", "/api/plans/delete-subtitle", {"item_id": film["id"], "filename": NAME}
        )

    def verification(client: Client) -> Any:
        found = next(s for s in client.film()["external"] if s["filename"] == NAME)
        return (found["verification"] or {"status": "not_checked"})["status"]

    def verify(client: Client, film: dict) -> None:
        body = {
            "library": "movies",
            "item_ids": [film["id"]],
            "item_keys": {str(film["id"]): film["item_key"]},
        }
        client.run(client.ok("POST", "/api/plans/language-verification", body))

    def restore(client: Client, film: dict) -> dict:
        history = client.ok("GET", f"/api/library/items/{film['id']}/subtitle-history")
        body = {
            "item_id": film["id"],
            "filename": NAME,
            "backup_id": history["backups"][0]["backup_id"],
        }
        return client.ok("POST", "/api/plans/restore", body)

    with application(config) as (client, services):
        print(f"application started in {client.startup:.2f} s")
        status = services.storage.check(force=True)
        check("NAS identity verified", status.state == "ok", status.message)
        film = client.scan()
        check("not checked before verification", verification(client) == "not_checked")
        started = time.perf_counter()
        verify(client, film)
        print(f"verification job (2 files): {time.perf_counter() - started:.2f} s, {memory()}")
        check("wrong language found in the external SRT", verification(client) == "mismatch")
        target.write_bytes(srt(PT_BR))
        film = client.scan()
        check("cached result dropped when the content changes", verification(client) != "mismatch")
        target.write_bytes(original)
        film = client.scan()

        plan = plan_delete(client, film)
        status_code, _ = client.call(
            "POST",
            "/api/jobs",
            {"plan_id": plan["id"], "plan_hash": plan["plan_hash"], "confirm": False},
        )
        check("deletion needs explicit confirmation", status_code >= 400 and target.exists())
        status_code, _ = client.confirm({**plan, "plan_hash": "0" * 64})
        check("a modified plan is refused", status_code >= 400 and target.exists())
        target.write_bytes(srt(PT_BR))
        job = client.run(plan)
        check(
            "a subtitle changed after approval is kept",
            job["status"] == "failed" and target.read_bytes() == srt(PT_BR),
        )
        target.write_bytes(original)
        film = client.scan()
        stale = plan_delete(client, film)
        with services.db.transaction() as conn:
            conn.execute("UPDATE plans SET expires_at = 0 WHERE id = ?", (stale["id"],))
        check("an expired plan is refused", client.confirm(stale)[0] >= 400 and target.exists())

        job = client.run(plan_delete(client, film))
        check("the approved subtitle is deleted", job["status"] == "completed", job["status"])
        check("exactly one file was removed", not target.exists() and untouched() == others)
        history = client.ok("GET", f"/api/library/items/{film['id']}/subtitle-history")
        stored = config.backups_dir / f"{history['backups'][0]['backup_id']}.srt"
        check("the backup is verified and identical", stored.read_bytes() == original)
        check(
            "the deletion is in the history",
            history["operations"][0]["kind"] == "subtitle_delete"
            and history["operations"][0]["status"] == "completed",
        )
        target.write_bytes(srt(EN))
        refused = restore(client, film)
        check(
            "restore never overwrites another file",
            not refused["executable"] and target.read_bytes() == srt(EN),
        )
        target.unlink()
        job = client.run(restore(client, film))
        check(
            "restored byte for byte",
            job["status"] == "completed" and target.read_bytes() == original,
            job["items"][0]["reason"],
        )
        check("restored file is not checked", verification(client) == "not_checked")
        film = client.scan()

    with application(config, start_worker=False) as (client, services):
        job_id, op_id = interrupt(client, services, film)
    wrong = replace(config, storage=replace(config.storage, source="//wrong.invalid/share"))
    with application(wrong) as (client, services):
        check("another NAS identity fails closed", not services.storage.check(force=True).ok)
        check(
            "interrupted deletion kept while the storage is wrong",
            settled(services, op_id) == "publishing",
        )
        check("resume refused", client.call("POST", f"/api/jobs/{job_id}/resume", {})[0] == 409)
    with application(config) as (client, services):
        check("recovered on the expected NAS", settled(services, op_id) == "completed")
        client.ok("POST", f"/api/jobs/{job_id}/resume", {})
        job = client.job(job_id)
        check(
            "resuming removes nothing again", job["status"] == "completed" and untouched() == others
        )
        job = client.run(restore(client, client.film()))
        check("restored after recovery", target.read_bytes() == original)
        client.scan()
        with services.db.connect() as conn:
            paid = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
        check("no paid request", paid == 0)
    check("every other file is unchanged", untouched() == others)
    print(f"whole run: {memory()}")


if __name__ == "__main__":
    {"detector": detector, "storage": storage}[sys.argv[1]]()
    failed = [name for name, ok in results if not ok]
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    raise SystemExit(1 if failed else 0)
