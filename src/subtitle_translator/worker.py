"""Background translation worker."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Callable

from subtitle_translator.config import Settings
from subtitle_translator.db import Database, Job, JobQueueError
from subtitle_translator.subtitles import (
    SubtitleError,
    VideoClassification,
    classify_video,
    extract_embedded_subtitle,
)
from subtitle_translator.translate import TranslationError, translate_srt_file


TranslateFn = Callable[[str, str, str], str]


class TranslationWorker:
    """Single-process FIFO worker for the SQLite-backed job queue."""

    def __init__(
        self,
        database: Database,
        settings: Settings,
        translate_fn: TranslateFn,
    ):
        self.database = database
        self.settings = settings
        self.translate_fn = translate_fn
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop_event.set()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = await self.database.claim_next_job()
            except JobQueueError as exc:
                await asyncio.sleep(5)
                continue

            if job is None:
                await asyncio.sleep(2)
                continue

            try:
                await self._execute_job(job)
                await self.database.mark_completed(job.id)
            except Exception as exc:
                try:
                    await self.database.mark_failed(job.id, str(exc))
                except Exception:
                    pass
                await asyncio.sleep(2)

    async def _execute_job(self, job: Job) -> None:
        media_path = Path(job.media_path)
        output_path = Path(job.output_path)

        if not media_path.exists():
            raise TranslationError(f"Media file no longer exists: {media_path}")

        if output_path.exists():
            raise TranslationError(
                f"Output subtitle already exists: {output_path}. "
                "Delete it manually if you want to retranslate."
            )

        input_path: Path
        cleanup_path: Path | None = None

        if job.source_type == "external":
            if not job.source_path:
                raise TranslationError("External source path is missing.")
            input_path = Path(job.source_path)
            if not input_path.exists():
                raise TranslationError(f"Source subtitle no longer exists: {input_path}")
        elif job.source_type == "embedded":
            if job.source_stream_index is None:
                raise TranslationError("Embedded stream index is missing.")

            tmp_dir = Path(tempfile.mkdtemp(prefix="subtitle-translator-"))
            cleanup_path = tmp_dir
            input_path = tmp_dir / f"{media_path.stem}.eng.srt"
            extract_embedded_subtitle(media_path, job.source_stream_index, input_path)
        else:
            raise TranslationError(f"Unknown source type: {job.source_type}")

        def progress_callback(current: int, total: int) -> None:
            asyncio.create_task(
                self.database.update_progress(job.id, current, total)
            )

        try:
            translate_srt_file(
                input_path,
                output_path,
                model=self.settings.openai_model,
                chunk_size=self.settings.chunk_size,
                translate_fn=self.translate_fn,
                progress_callback=progress_callback,
                force=False,
            )
        finally:
            if cleanup_path:
                import shutil

                shutil.rmtree(cleanup_path, ignore_errors=True)


def build_translate_fn(settings: Settings) -> TranslateFn:
    """Build the production OpenAI translate function."""
    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key or "")
    return translate.make_openai_translate_fn(client)


# Import placed at bottom to avoid circular import issues at module load time.
from subtitle_translator import translate
