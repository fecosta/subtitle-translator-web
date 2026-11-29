"""Filesystem and NAS safety: paths, symlinks, uploads, no-clobber publication,
storage identity, NAS loss during jobs, and preservation of existing media."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
import subtranslate.coverage as cli_coverage

from subtitle_web.engine import library as web_library
from subtitle_web.engine.extraction import ffmpeg_extract_args
from subtitle_web.paths import PathRejected, safe_join
from subtitle_web.storage import OutputExists, publish_no_clobber

from .conftest import Api
from .helpers import (
    REAL_WEB_PROBE,
    FakeOpenAI,
    fake_video,
    have_ffmpeg,
    make_real_video,
    srt_text,
    tree_hashes,
    write_mountinfo,
    write_srt,
)

REAL_PROBE = cli_coverage.probe_video_subtitles


def _movie(media: Path, name: str, subs: tuple[str, ...] = ("en",)) -> Path:
    folder = media / "movies" / f"{name} (2020)"
    fake_video(folder / f"{name}.mkv")
    for tag in subs:
        write_srt(folder / f"{name}.{tag}.srt")
    return folder


def _plan(api: Api, item_id: int, filename: str, **extra: Any) -> Any:
    return api.post(
        "/api/plans/translation",
        json={
            "source_type": "library",
            "item_id": item_id,
            "filename": filename,
            "model": "gpt-4.1-mini",
            "source_lang": "en",
            "target_lang": "pt-BR",
            "batch_size": 10,
            **extra,
        },
    )


def _subtitle(api: Api, query: str) -> dict:
    return api.get("/api/library/subtitles", params={"library": "movies", "q": query}).json()[0]


def _upload(api: Api, name: str, data: bytes) -> Any:
    return api.client.post(
        "/api/uploads", files={"file": (name, data, "text/plain")}, headers=api._headers(None)
    )


# ---------------------------------------------------------------- paths


def test_safe_join_rejects_traversal_absolute_and_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    (root / "a" / "f.srt").write_text("x")
    outside = tmp_path / "outside.srt"
    outside.write_text("secret")
    (root / "link.srt").symlink_to(outside)
    (root / "dirlink").symlink_to(tmp_path)
    assert safe_join(root, "a/f.srt") == root / "a" / "f.srt"
    assert safe_join(root, "") == root  # "" means the root itself (library prefs)
    for bad in ("../outside.srt", "a/../../outside.srt", "/etc/passwd", "a/\x00.srt", "a\\b"):
        with pytest.raises(PathRejected):
            safe_join(root, bad)
    for link in ("link.srt", "dirlink/outside.srt"):
        with pytest.raises(PathRejected):
            safe_join(root, link)
    assert safe_join(root, "a/new.srt", must_exist=False) == root / "a" / "new.srt"
    root_link = tmp_path / "root-link"
    root_link.symlink_to(root)
    with pytest.raises(PathRejected):
        safe_join(root_link, "a/f.srt")


def test_plan_rejects_files_outside_the_item(media: Path, api: Api) -> None:
    _movie(media, "Film")
    _movie(media, "Other")
    api.scan("library", ["movies"])
    film = _subtitle(api, "Film")
    for name in ("../Other (2020)/Other.en.srt", "/etc/passwd", "Other.en.srt", "../../x.srt"):
        response = _plan(api, film["item_id"], name)
        assert response.status_code == 400, (name, response.text)
    assert _plan(api, 999_999, film["filename"]).status_code == 400


def test_symlinked_subtitles_and_folders_are_never_used(
    media: Path, api: Api, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.en.srt"
    write_srt(secret, ["Top secret."])
    folder = _movie(media, "Linked", subs=())
    (folder / "Linked.en.srt").symlink_to(secret)
    outside_dir = tmp_path / "elsewhere" / "Escape (2020)"
    fake_video(outside_dir / "Escape.mkv")
    write_srt(outside_dir / "Escape.en.srt")
    (media / "movies" / "Escape (2020)").symlink_to(outside_dir)
    api.scan("library", ["movies"])
    listed = {
        i["rel_path"]
        for i in api.get("/api/library/items", params={"library": "movies"}).json()["items"]
    }
    assert "Escape (2020)/Escape" not in listed
    subs = api.get("/api/library/subtitles", params={"library": "movies"}).json()
    assert all(s["filename"] != "Linked.en.srt" for s in subs)
    item_id = next(
        i
        for i in api.get("/api/library/items", params={"library": "movies"}).json()["items"]
        if i["display_name"] == "Linked"
    )["id"]
    assert _plan(api, item_id, "Linked.en.srt").status_code == 400


def test_download_refuses_paths_outside_authorized_locations(
    media: Path, api: Api, config: Any
) -> None:
    _movie(media, "Film")
    api.scan("library", ["movies"])
    sub = _subtitle(api, "Film")
    job_id = api.confirm(_plan(api, sub["item_id"], sub["filename"]).json()).json()["job"]["id"]
    api.run_jobs()
    item = api.get(f"/api/jobs/{job_id}").json()["items"][0]
    assert api.get(f"/api/jobs/{job_id}/items/{item['id']}/download").status_code == 200
    with sqlite3.connect(config.db_path) as conn:
        conn.execute("UPDATE job_items SET output_path = '/etc/passwd' WHERE id = ?", (item["id"],))
    assert api.get(f"/api/jobs/{job_id}/items/{item['id']}/download").status_code == 403


# ---------------------------------------------------------------- uploads


def test_invalid_uploads_are_rejected(api: Api, config: Any) -> None:
    assert _upload(api, "movie.mkv", b"\x1a\x45\xdf\xa3").status_code == 415
    assert _upload(api, "empty.srt", b"").status_code == 400
    assert _upload(api, "binary.srt", os.urandom(2048)).status_code == 422
    ass = b"[Script Info]\nScriptType: v4.00+\n\n[Events]\nFormat: Layer, Start, End, Text\n"
    assert _upload(api, "styled.srt", ass).status_code == 422
    too_big = srt_text(["x" * 1000] * 6000).encode()
    assert len(too_big) > config.max_upload_bytes
    assert _upload(api, "big.srt", too_big).status_code == 413
    assert not any(config.uploads_dir.glob("*/*")), "rejected uploads leave nothing behind"


def test_upload_names_cannot_escape_the_upload_directory(api: Api, config: Any) -> None:
    response = _upload(api, "../../../etc/cron.d/evil.srt", srt_text(["Hi."]).encode())
    assert response.status_code == 201
    stored = list(config.uploads_dir.glob("*/*"))
    assert len(stored) == 1 and stored[0].name == "evil.srt"
    assert stored[0].parent.parent == config.uploads_dir


# ---------------------------------------------------------------- publication


def test_publish_never_replaces_an_existing_file(tmp_path: Path) -> None:
    dest = tmp_path / "Movie.pt-BR.srt"
    dest.write_text("original")
    tmp = tmp_path / ".tmp"
    tmp.write_text("new")
    with pytest.raises(OutputExists):
        publish_no_clobber(tmp, dest)
    assert dest.read_text() == "original"


def test_concurrent_publishers_exactly_one_wins(tmp_path: Path) -> None:
    dest = tmp_path / "Movie.pt-BR.srt"
    results: list[str] = []
    barrier = threading.Barrier(8)

    def publish(n: int) -> None:
        tmp = tmp_path / f".tmp-{n}"
        tmp.write_text(f"writer {n}")
        barrier.wait()
        try:
            publish_no_clobber(tmp, dest)
            results.append("won")
        except OutputExists:
            results.append("lost")

    threads = [threading.Thread(target=publish, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("won") == 1 and results.count("lost") == 7
    assert dest.read_text().startswith("writer ")


def test_output_created_after_planning_is_left_alone(
    media: Path, api: Api, fake_openai: FakeOpenAI
) -> None:
    folder = _movie(media, "Film")
    api.scan("library", ["movies"])
    sub = _subtitle(api, "Film")
    plan = _plan(api, sub["item_id"], sub["filename"]).json()
    (folder / "Film.pt-BR.srt").write_text("hand-made translation")
    job_id = api.confirm(plan).json()["job"]["id"]
    api.run_jobs()
    (item,) = api.get(f"/api/jobs/{job_id}").json()["items"]
    assert item["status"] == "skipped" and "appeared" in item["reason"]
    assert (folder / "Film.pt-BR.srt").read_text() == "hand-made translation"
    assert fake_openai.calls == []


def test_extraction_preserves_videos_and_existing_subtitles(
    media: Path, api: Api, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not have_ffmpeg():
        pytest.skip("ffmpeg/ffprobe not installed")
    monkeypatch.setattr(cli_coverage, "probe_video_subtitles", REAL_PROBE)
    monkeypatch.setattr(web_library, "probe_subtitle_streams", REAL_WEB_PROBE)
    # A leading dash must never be parsed as an ffmpeg option.
    video = media / "movies" / "-y (2019)" / "-y.mkv"
    make_real_video(
        video, [{"texts": ["Line one.", "Line two."], "lang": "eng"}], tmp_path / "work"
    )
    write_srt(video.parent / "-y.pt-BR.srt", ["Existing."])
    before = tree_hashes(media)
    api.scan("library", ["movies"])
    api.scan("coverage", ["movies"])
    item = api.get("/api/library/items", params={"library": "movies"}).json()["items"][0]
    plan = api.post("/api/plans/extraction", json={"library": "movies", "item_ids": [item["id"]]})
    job_id = api.confirm(plan.json()).json()["job"]["id"]
    api.run_jobs()
    assert api.get(f"/api/jobs/{job_id}").json()["status"] == "completed"
    after = tree_hashes(media)
    assert {k: after[k] for k in before} == before
    assert set(after) - set(before) == {"movies/-y (2019)/-y.en.srt"}
    assert "Line one." in (video.parent / "-y.en.srt").read_text()
    args = ffmpeg_extract_args(video, 0, tmp_path / "out.srt")
    assert args[args.index("-i") + 1].startswith("/") and "-n" in args
    with pytest.raises(ValueError):
        ffmpeg_extract_args(Path("-y.mkv"), 0, tmp_path / "out.srt")


# ---------------------------------------------------------------- storage identity


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"source": "//other.nas/share"}, "expected //nas.test/data"),
        ({"fstype": "ext4"}, "expected cifs"),
        ({"device": "0:9999"}, "stale bind mount"),
    ],
)
def test_wrong_storage_identity_fails_closed(
    media: Path, api: Api, config: Any, change: dict, message: str
) -> None:
    _movie(media, "Film")
    before = tree_hashes(media)
    write_mountinfo(config.mountinfo_path, media, **change)
    status = api.post("/api/storage/verify").json()
    assert status["ok"] is False and message in status["message"]
    refused = api.post("/api/scans", json={"kind": "library"})
    assert refused.status_code == 409
    assert api.get("/api/settings").status_code == 200  # the UI keeps working
    assert tree_hashes(media) == before


def test_unmounted_share_fails_closed(media: Path, api: Api, config: Any) -> None:
    config.mountinfo_path.write_text("21 1 0:1 / / rw - btrfs /dev/root rw\n", encoding="utf-8")
    status = api.post("/api/storage/verify").json()
    assert status["state"] == "mismatch" and "not a mount point" in status["message"]
    config.mountinfo_path.unlink()
    assert api.post("/api/storage/verify").json()["ok"] is False


def test_nas_loss_keeps_last_inventory_as_stale(media: Path, api: Api, config: Any) -> None:
    _movie(media, "Film")
    api.scan("library", ["movies"])
    write_mountinfo(config.mountinfo_path, media, source="//other.nas/share")
    assert api.post("/api/scans", json={"kind": "library"}).status_code == 409
    listing = api.get("/api/library/items", params={"library": "movies"}).json()
    assert [i["display_name"] for i in listing["items"]] == ["Film"]
    plan = _plan(api, listing["items"][0]["id"], "Film.en.srt")
    assert plan.status_code == 400 and "unavailable" in plan.json()["detail"]


def test_nas_lost_mid_batch_stops_writes_then_resumes(
    media: Path, api: Api, config: Any, fake_openai: FakeOpenAI
) -> None:
    for name in ("Alpha", "Beta", "Gamma"):
        _movie(media, name)
    api.scan("library", ["movies"])
    plan = api.post(
        "/api/plans/batch-translation",
        json={"library": "movies", "all_matching": {}, "model": "gpt-4.1-mini", "batch_size": 10},
    ).json()
    job_id = api.confirm(plan).json()["job"]["id"]

    def lose_nas(n: int, _kw: dict) -> None:
        if n == 1:
            write_mountinfo(config.mountinfo_path, media, source="//other.nas/share")

    fake_openai.hook = lose_nas
    api.run_jobs()
    stopped = api.get(f"/api/jobs/{job_id}").json()
    assert stopped["status"] in ("interrupted", "failed", "paused"), stopped["status"]
    written = sorted(p.name for p in (media / "movies").rglob("*.pt-BR.srt"))
    assert written == []  # the first file's output was not published to an unverified mount
    assert len(fake_openai.calls) == 1

    write_mountinfo(config.mountinfo_path, media)
    fake_openai.hook = None
    action = "resume" if "resume" in stopped["actions"] else "retry"
    assert api.post(f"/api/jobs/{job_id}/{action}", json={}).status_code == 200
    api.run_jobs()
    assert api.get(f"/api/jobs/{job_id}").json()["status"] == "completed"
    written = sorted(p.name for p in (media / "movies").rglob("*.pt-BR.srt"))
    assert written == ["Alpha.pt-BR.srt", "Beta.pt-BR.srt", "Gamma.pt-BR.srt"]
    assert len(fake_openai.calls) == 3  # Alpha came from its checkpoint
