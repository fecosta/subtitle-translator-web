"""Upgrade from the v1.0 schema, image-rollback compatibility, recommendation priority."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from subtitle_web.db import SCHEMA_VERSION, Database
from subtitle_web.engine.coverage import Action, Effective
from subtitle_web.recommend import recommend

REPO = Path(__file__).resolve().parents[1]
BASELINE = "298e7801"  # v1.0 with effective coverage (PR #3)
NEW_TABLES = {
    "subtitle_operations",
    "subtitle_backups",
    "provider_searches",
    "provider_downloads",
    "subtitle_verifications",
}


def _baseline_db_module(tmp_path: Path) -> Any:
    try:
        source = subprocess.run(
            ["git", "-C", str(REPO), "show", f"{BASELINE}:src/subtitle_web/db.py"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("baseline revision not available in this checkout")
    path = tmp_path / "baseline_db.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("baseline_db", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_upgrade_from_v1_0_database_preserves_data_and_allows_rollback(tmp_path: Path) -> None:
    old = _baseline_db_module(tmp_path)
    path = tmp_path / "app.db"
    previous = old.Database(path)
    now = time.time()
    with previous.transaction() as conn:
        conn.execute(
            "INSERT INTO jobs(type, status, title, params_json, paid, requires_storage, "
            "created_at, updated_at) "
            "VALUES ('translate', 'completed', 'Old job', '{}', 1, 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO settings(key, value) VALUES ('defaults.model', ?)",
            (json.dumps("gpt-4o-mini"),),
        )
    before = _tables(path)
    assert not (before & NEW_TABLES)

    upgraded = Database(path)  # v1.1 opens and migrates additively
    tables = _tables(path)
    assert tables >= NEW_TABLES and before <= tables
    with upgraded.connect() as conn:
        assert conn.execute("SELECT title FROM jobs").fetchone()[0] == "Old job"
        version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert version == SCHEMA_VERSION == 1
    assert upgraded.get_setting("defaults.model") == "gpt-4o-mini"
    # Idempotent: opening again changes nothing.
    Database(path)
    assert _tables(path) == tables

    # Rolling back the image: the v1.0 code still opens the upgraded database.
    rolled_back = old.Database(path)
    with rolled_back.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1


def test_active_operation_index_allows_new_work_after_recovery(tmp_path: Path) -> None:
    db = Database(tmp_path / "x.db")
    with db.transaction() as conn:
        args = ("timing_adjust", "movies", "k", "a/b.srt", "b.srt", time.time(), time.time())
        sql = (
            "INSERT INTO subtitle_operations(kind, status, library_key, item_key, subtitle_rel, "
            "filename, created_at, updated_at) VALUES (?, '{}', ?, ?, ?, ?, ?, ?)"
        )
        conn.execute(sql.format("recovery_needed"), args)
        conn.execute(sql.format("pending"), args)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql.format("publishing"), args)


# ---------------------------------------------------------------------------
# Recommendation priority (advisory only)
# ---------------------------------------------------------------------------


def _item(status: str, **extra: Any) -> dict[str, Any]:
    return {"coverage_status": status, "coverage_action": None, "coverage_reason": "r", **extra}


SEARCH_MATCH = {"outcome": "match", "expired": False, "note": "Exact file match"}


@pytest.mark.parametrize(
    ("item", "search", "configured", "code", "priority"),
    [
        (_item(Effective.PT_BR, ptbr_external=True), SEARCH_MATCH, True, "none", 1),
        (_item(Effective.PT_BR, ptbr_embedded=True), None, True, "use_embedded", 2),
        (_item(Effective.GENERIC_PT), None, True, "review", 4),
        (_item(Effective.PT_BR_SPECIALIZED), SEARCH_MATCH, True, "review", 4),
        (_item(Effective.AMBIGUOUS), None, False, "review", 4),
        (_item(Effective.NOT_INSPECTED), None, True, "discover", 4),
        (_item(Effective.PROBE_FAILED), SEARCH_MATCH, True, "discover", 4),
        (_item(Effective.NEEDS_TRANSLATION), None, True, "search_provider", 5),
        (_item(Effective.NEEDS_TRANSLATION), SEARCH_MATCH, True, "download", 6),
        (
            _item(Effective.NO_SOURCE),
            {"outcome": "ambiguous", "expired": False},
            True,
            "choose_download",
            6,
        ),
        (
            _item(Effective.NEEDS_TRANSLATION),
            {"outcome": "none", "expired": False},
            True,
            "translate",
            7,
        ),
        (
            _item(Effective.NEEDS_EXTRACTION),
            {"outcome": "none", "expired": False},
            True,
            "extract_en",
            8,
        ),
        (_item(Effective.NO_SOURCE), {"outcome": "none", "expired": False}, True, "manual", 9),
        (_item(Effective.NEEDS_TRANSLATION), None, False, "translate", 7),
        (_item(Effective.NO_SOURCE), None, False, "manual", 9),
    ],
)
def test_recommendation_priority(
    item: dict[str, Any], search: Any, configured: bool, code: str, priority: int
) -> None:
    rec = recommend(item, search, provider_configured=configured)
    assert (rec["code"], rec["priority"]) == (code, priority)


def test_unknowns_are_not_absence() -> None:
    failed = recommend(
        _item(Effective.NEEDS_TRANSLATION),
        {"outcome": "error", "expired": False},
        provider_configured=True,
    )
    # A provider outage is not "no subtitles": search again, translation stays an option.
    assert failed["code"] == "search_provider" and failed["provider"] == "search_failed"
    assert "translate" in failed["options"]
    expired = recommend(
        _item(Effective.NEEDS_TRANSLATION),
        {"outcome": "match", "expired": True},
        provider_configured=True,
    )
    assert expired["code"] == "search_provider" and expired["provider"] == "expired"
    searching = recommend(
        _item(Effective.NEEDS_TRANSLATION), None, provider_configured=True, searching=True
    )
    assert searching["code"] == "wait_search"
    embedded = recommend(
        _item(Effective.PT_BR, ptbr_embedded=True, coverage_action=Action.EXTRACT_PT_BR),
        None,
        provider_configured=True,
    )
    assert embedded["options"] == ["extract_pt_br"]
