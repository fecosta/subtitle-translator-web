"""Subtitle Translator Web: a self-hosted UI and job runner around the subtranslate CLI."""

from __future__ import annotations

import json
from importlib import metadata

__version__ = "1.4.1"

#: Exact CLI commit this application was implemented and validated against.
CLI_REFERENCE_COMMIT = "18e61a64f468a139c04a34f884b76705509e5737"


def installed_cli_commit() -> str | None:
    """Return the commit of the installed ``subtranslate`` distribution, if known."""
    try:
        raw = metadata.distribution("subtranslate").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    vcs = data.get("vcs_info") or {}
    commit = vcs.get("commit_id")
    return commit if isinstance(commit, str) else None
