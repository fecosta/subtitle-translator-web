#!/usr/bin/env python3
"""CLI wrapper around the shared batch translation flow."""

import argparse
import subprocess
import sys
from pathlib import Path

from subtitle_translator.library import LibraryService
from subtitle_translator.subtitles import VIDEO_EXTENSIONS


def project_python() -> Path:
    python = Path(__file__).parent / ".venv" / "bin" / "python"
    if not python.exists():
        raise RuntimeError(f"Project Python not found: {python}")
    return python


def main():
    parser = argparse.ArgumentParser(description="Controlled batch subtitle translation.")
    parser.add_argument("root", type=Path, help="TV library root")
    parser.add_argument("--limit", type=int, default=3, help="Maximum number of episodes to translate (default: 3)")
    parser.add_argument("--show", help="Only process paths containing this show name")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be attempted without translating")
    args = parser.parse_args()

    root = args.root.expanduser().resolve()

    translator = Path(__file__).with_name("translate_episode.py")
    if not translator.exists():
        sys.exit(f"translate_episode.py not found: {translator}")

    service = LibraryService(movie_path=root, tv_path=root, state_path=root / ".subtitle-translator")
    service.load()

    # Use scan results if available; otherwise do a quick scan.
    if not service.episodes:
        try:
            service.scan()
        except Exception as exc:
            sys.exit(f"Scan failed: {exc}")

    candidates = [
        episode
        for episode in service.episodes
        if episode.classification.status == "TRANSLATE"
    ]

    if args.show:
        needle = args.show.lower()
        candidates = [c for c in candidates if needle in str(c.path.relative_to(root)).lower()]

    candidates = candidates[: args.limit]

    if not candidates:
        print("No candidates found.")
        return

    print(f"Candidates selected: {len(candidates)}")
    print()

    for index, episode in enumerate(candidates, start=1):
        print("=" * 80)
        print(f"[{index}/{len(candidates)}] {episode.path}")
        print("=" * 80)

        if args.dry_run:
            print("DRY RUN - no translation performed.")
            continue

        result = subprocess.run(
            [str(project_python()), str(translator), str(episode.path)],
            text=True,
        )

        if result.returncode != 0:
            print()
            print(f"FAILED: {episode.path.name}")
            print("Stopping batch to avoid continuing after an unexpected error.")
            sys.exit(result.returncode)

        print()

    if args.dry_run:
        print()
        print("Dry run completed. No files were modified.")
    else:
        print()
        print("Batch completed successfully.")


if __name__ == "__main__":
    main()
