"""Path validation and security helpers for the web layer."""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException


class PathSecurityError(Exception):
    pass


def _resolve_within(path: Path, root: Path) -> Path:
    """Resolve a path and ensure it does not escape root via .. or symlinks."""
    path = path.expanduser()
    if not path.is_absolute():
        path = root / path

    # Resolve to absolute path without following symlinks for the base check.
    abs_path = path.resolve(strict=False)

    # Resolve root similarly.
    abs_root = root.expanduser().resolve(strict=False)

    try:
        abs_path.relative_to(abs_root)
    except ValueError as exc:
        raise PathSecurityError(f"Path escapes allowed root: {path}") from exc

    # Reject if any component is a symlink that escapes root.
    for parent in [abs_path] + list(abs_path.parents):
        if parent.is_symlink():
            real_parent = parent.resolve(strict=False)
            try:
                real_parent.relative_to(abs_root)
            except ValueError as exc:
                raise PathSecurityError(f"Symlink escapes allowed root: {parent}") from exc

    return abs_path


def validate_media_path(media_path: Path, movie_root: Path, tv_root: Path) -> tuple[Path, str]:
    """Validate that media_path is under a configured media root.

    Returns (resolved_path, library_type).
    """
    for root, library_type in ((movie_root, "movie"), (tv_root, "tv")):
        try:
            resolved = _resolve_within(media_path, root)
            if resolved.is_file():
                return resolved, library_type
        except PathSecurityError:
            continue
    raise HTTPException(status_code=400, detail="Invalid or disallowed media path")


def output_path_for_video(video: Path) -> Path:
    return video.with_name(f"{video.stem}.pt-BR.srt")
