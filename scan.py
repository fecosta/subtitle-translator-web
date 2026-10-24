#!/usr/bin/env python3
"""CLI wrapper around the shared subtitle scanner."""

import argparse
import sys
from collections import Counter
from pathlib import Path

from subtitle_translator.library import LibraryService
from subtitle_translator.subtitles import find_videos


def main():
    parser = argparse.ArgumentParser(
        description="Read-only scan of media for Brazilian Portuguese subtitle translation candidates."
    )
    parser.add_argument("root", type=Path, help="Library root")
    parser.add_argument("--show", help="Only scan shows whose folder name contains this text")
    parser.add_argument("--candidates-only", action="store_true", help="Only display episodes that can be translated")
    parser.add_argument("--limit", type=int, help="Stop after scanning this many video files")
    args = parser.parse_args()

    root = args.root.expanduser().resolve()
    if not root.exists():
        sys.exit(f"Library does not exist: {root}")
    if not root.is_dir():
        sys.exit(f"Not a directory: {root}")

    videos = list(find_videos(root))

    if args.show:
        needle = args.show.lower()
        videos = [video for video in videos if needle in str(video.parent.relative_to(root)).lower()]

    if args.limit is not None:
        videos = videos[: args.limit]

    if not videos:
        sys.exit("No video files found.")

    print()
    print("Subtitle Translator - Read-only Scan")
    print("=" * 78)
    print(f"Library: {root}")
    if args.show:
        print(f"Show filter: {args.show}")
    print(f"Videos to scan: {len(videos)}")
    print()

    service = LibraryService(movie_path=root, tv_path=root, state_path=root / ".subtitle-translator")
    results = []
    counters = Counter()

    for position, video in enumerate(videos, start=1):
        from subtitle_translator.subtitles import classify_video

        show = video.parent.name
        try:
            relative = video.relative_to(root)
            if len(relative.parts) > 1:
                show = relative.parts[0]
        except ValueError:
            pass

        print(f"\rScanning {position}/{len(videos)}...", end="", flush=True)
        classification = classify_video(video)
        result = {
            "show": show,
            "episode": video.stem,
            "video": video,
            "status": classification.status,
            "source": classification.reason,
            "detail": classification.reason,
        }
        results.append(result)
        counters[classification.status] += 1

    print("\r" + (" " * 40) + "\r", end="")

    print(f"{'STATUS':<12} {'SHOW':<24} {'EPISODE / SOURCE'}")
    print("-" * 100)

    for result in results:
        if args.candidates_only and result["status"] != "TRANSLATE":
            continue
        print(f"{result['status']:<12} {result['show'][:23]:<24} {result['episode']}")
        print(f"{'':<12} {'':<24} -> {result['source']}: {result['detail']}")

    print()
    print("=" * 78)
    print("SUMMARY")
    print("=" * 78)
    print(f"Total scanned: {len(results)}")
    print(f"Skip:          {counters.get('COMPLETE', 0)}")
    print(f"Translate:     {counters.get('TRANSLATE', 0)}")
    print(f"No source:     {counters.get('NO_SOURCE', 0)}")
    print(f"Unsupported:   {counters.get('UNSUPPORTED', 0)}")
    print(f"Errors:        {counters.get('ERROR', 0)}")
    print()
    print("No files were modified.")


if __name__ == "__main__":
    main()
