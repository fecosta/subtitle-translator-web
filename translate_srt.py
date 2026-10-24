#!/usr/bin/env python3
"""CLI wrapper around the shared SRT translation engine."""

import argparse
import os
import sys
from pathlib import Path

from openai import OpenAI

from subtitle_translator.translate import (
    TranslationError,
    make_openai_translate_fn,
    output_path_for,
    translate_srt_file,
)


def main():
    parser = argparse.ArgumentParser(
        description="Translate an English SRT subtitle to Brazilian Portuguese."
    )
    parser.add_argument("input", type=Path, help="English .srt subtitle file")
    parser.add_argument("--output", type=Path, default=None, help="Optional output path")
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=40,
        help="Subtitle entries per translation request (default: 40)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("SUBTITLE_MODEL", "gpt-4o-mini"),
        help="OpenAI model",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite an existing output file")
    args = parser.parse_args()

    input_path = args.input.expanduser().resolve()
    if not input_path.exists():
        sys.exit(f"Input file does not exist: {input_path}")
    if input_path.suffix.lower() != ".srt":
        sys.exit("Input must be an .srt file.")
    if args.chunk_size <= 0:
        sys.exit("--chunk-size must be greater than zero.")

    output_path = (
        args.output.expanduser().resolve()
        if args.output
        else output_path_for(input_path)
    )

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        sys.exit("OPENAI_API_KEY is not set.\nRun: source ~/subtitle-translator/env.sh")

    client = OpenAI(api_key=api_key)
    translate_fn = make_openai_translate_fn(client)

    try:
        translate_srt_file(
            input_path,
            output_path,
            model=args.model,
            chunk_size=args.chunk_size,
            translate_fn=translate_fn,
            force=args.force,
        )
    except TranslationError as exc:
        sys.exit(str(exc))

    print("Translation completed successfully.")
    print(f"Created: {output_path}")


if __name__ == "__main__":
    main()
