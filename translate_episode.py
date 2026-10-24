#!/usr/bin/env python3
"""CLI wrapper around the shared episode translation flow."""

import argparse
import os
import sys
import tempfile
from pathlib import Path

from openai import OpenAI

from subtitle_translator.subtitles import (
    SubtitleError,
    classify_video,
    extract_embedded_subtitle,
)
from subtitle_translator.translate import (
    TranslationError,
    make_openai_translate_fn,
    translate_srt_file,
)


VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi"}


def main():
    parser = argparse.ArgumentParser(
        description="Translate an episode's English subtitles to Brazilian Portuguese."
    )
    parser.add_argument("video", type=Path, help="Episode video file")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Translate even if Portuguese subtitles already exist",
    )
    args = parser.parse_args()

    video = args.video.expanduser().resolve()
    if not video.exists():
        sys.exit(f"Video does not exist: {video}")
    if video.suffix.lower() not in VIDEO_EXTENSIONS:
        sys.exit(f"Unsupported video type: {video.suffix}")

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        sys.exit("OPENAI_API_KEY is not set.\nRun: source ~/subtitle-translator/env.sh")

    print()
    print(f"Episode: {video.name}")
    print()

    classification = classify_video(video)

    if classification.status == "COMPLETE" and not args.force:
        print("SKIP: Portuguese subtitle already exists.")
        print(f"  {classification.reason}")
        return

    if classification.status != "TRANSLATE":
        print(f"SKIP: {classification.reason}")
        return

    source = classification.selected_source
    if source is None:
        sys.exit("No usable source selected.")

    output = video.with_name(f"{video.stem}.pt-BR.srt")

    client = OpenAI(api_key=api_key)
    translate_fn = make_openai_translate_fn(client)

    input_path: Path
    cleanup_path: Path | None = None

    if source.kind == "external":
        print("English source: external subtitle")
        print(f"  {source.path.name}")
        print()
        input_path = source.path
    else:
        print(f"English source: embedded stream {source.stream_index}")
        print(f"Codec: {source.codec}")
        if source.title:
            print(f"Title: {source.title}")
        print()

        tmp_dir = Path(tempfile.mkdtemp(prefix="subtitle-translator-"))
        cleanup_path = tmp_dir
        input_path = tmp_dir / f"{video.stem}.eng.srt"
        print("Extracting embedded English subtitle...")
        extract_embedded_subtitle(video, source.stream_index, input_path)
        print(f"Extracted temporary subtitle: {input_path.stat().st_size / 1024:.1f} KiB")
        print()

    print("Starting translation...")
    print()

    try:
        translate_srt_file(
            input_path,
            output,
            model=os.environ.get("SUBTITLE_MODEL", "gpt-4o-mini"),
            chunk_size=int(os.environ.get("CHUNK_SIZE", "40")),
            translate_fn=translate_fn,
            force=args.force,
        )
    except (TranslationError, SubtitleError) as exc:
        sys.exit(str(exc))
    finally:
        if cleanup_path:
            import shutil

            shutil.rmtree(cleanup_path, ignore_errors=True)

    print()
    print(f"Created: {output}")


if __name__ == "__main__":
    main()
