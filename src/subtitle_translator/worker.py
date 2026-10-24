"""Background translation worker."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Callable

from subtitle_translator.config import Settings
from subtitle_translator.db import Database, Job, JobQueueError
from subtitle_translator.subtitles import (
    SubtitleError,
    extract_embedded_subtitle,
)
from subtitle_translator.translate import (
    TranslationError,
    checkpoint_path_for,
    parse_srt,
    translate_srt_file,
)


TranslateFn = Callable[[str, str, str], str]


def _stable_extracted_path(state_path: Path, video: Path, stream_index: int) -> Path:
    """Return a deterministic path for an extracted embedded subtitle.

    Using a stable path instead of a temporary directory means retries reuse the
    same source file and the translation checkpoint remains valid across
    restarts.
    """
    video_hash = hashlib.sha256(str(video.resolve()).encode("utf-8")).hexdigest()[:16]
    return state_path / "extracted" / video_hash / f"{video.stem}.s{stream_index}.eng.srt"


def _output_appears_complete(input_path: Path, output_path: Path) -> bool:
    """Check whether an existing output is a valid full translation."""
    try:
        input_entries = parse_srt(input_path.read_text(encoding="utf-8-sig"))
        output_entries = parse_srt(output_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return False
    return len(output_entries) > 0 and len(output_entries) == len(input_entries)


class TranslationWorker:
    """Single-process FIFO worker for the SQLite-backed job queue.

    Blocking translation work runs in a thread pool so that the FastAPI event
    loop stays responsive. One job is executed at a time.
    """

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
        """Signal the worker to stop and wait for the active translation.

        The run loop exits only after the current translation thread returns.
        This keeps the process heartbeat alive while files may still be written,
        preventing another process from taking over the same job.
        """
        if self._task is None:
            return
        self._stop_event.set()
        await self._task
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

            extracted_path: Path | None = None
            try:
                extracted_path = await self._execute_job(job)
                await self.database.mark_completed(job.id)
                if extracted_path is not None and extracted_path.exists():
                    extracted_path.unlink()
            except Exception as exc:
                try:
                    await self.database.mark_failed(job.id, str(exc))
                except Exception:
                    pass
                # Leave the extracted file in place so an interrupted embedded
                # job can be retried without re-extracting.
                await asyncio.sleep(2)

    async def _execute_job(self, job: Job) -> Path | None:
        loop = asyncio.get_running_loop()
        return await asyncio.to_thread(self._execute_job_sync, job, loop)

    def _execute_job_sync(
        self, job: Job, loop: asyncio.AbstractEventLoop
    ) -> Path | None:
        """Run the translation body in a worker thread.

        Returns the stable extracted path when an embedded subtitle was used, so
        the caller can clean it up after the job is successfully persisted.
        """
        media_path = Path(job.media_path)
        output_path = Path(job.output_path)

        if not media_path.exists():
            raise TranslationError(f"Media file no longer exists: {media_path}")

        input_path: Path
        extracted_path: Path | None = None

        if job.source_type == "external":
            if not job.source_path:
                raise TranslationError("External source path is missing.")
            input_path = Path(job.source_path)
            if not input_path.exists():
                raise TranslationError(f"Source subtitle no longer exists: {input_path}")
        elif job.source_type == "embedded":
            if job.source_stream_index is None:
                raise TranslationError("Embedded stream index is missing.")

            extracted_path = _stable_extracted_path(
                self.settings.app_state_path,
                media_path,
                job.source_stream_index,
            )
            if not extracted_path.exists():
                extracted_path.parent.mkdir(parents=True, exist_ok=True)
                extract_embedded_subtitle(
                    media_path,
                    job.source_stream_index,
                    extracted_path,
                )
            input_path = extracted_path
        else:
            raise TranslationError(f"Unknown source type: {job.source_type}")

        checkpoint_path = checkpoint_path_for(output_path)

        if output_path.exists():
            if _output_appears_complete(input_path, output_path):
                # The output is already a full translation (e.g., a previous run
                # finished writing but crashed before marking the job complete).
                # Remove a stale checkpoint if present and let the caller mark
                # the job completed.
                try:
                    checkpoint_path.unlink()
                except FileNotFoundError:
                    pass
                return extracted_path
            # The output exists but is incomplete or conflicts with the source.
            # Do not overwrite; require manual operator intervention.
            raise TranslationError(
                f"Output subtitle already exists and does not match the source: "
                f"{output_path}. Delete it manually if you want to retranslate."
            )

        def progress_callback(current: int, total: int) -> None:
            asyncio.run_coroutine_threadsafe(
                self.database.update_progress(job.id, current, total),
                loop,
            )

        translate_srt_file(
            input_path,
            output_path,
            model=self.settings.openai_model,
            chunk_size=self.settings.chunk_size,
            translate_fn=self.translate_fn,
            progress_callback=progress_callback,
        )

        return extracted_path


def build_translate_fn(settings: Settings) -> TranslateFn:
    """Build the production OpenAI translate function.

    The client is created lazily so the application can start and browse the
    library without credentials. Translation jobs fail with a clear error if the
    key is missing.
    """
    if not settings.openai_api_key:
        def missing_key_translate(*args, **kwargs) -> str:
            raise TranslationError(
                "OpenAI API key is not configured. Set OPENAI_API_KEY and restart."
            )
        return missing_key_translate

    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key)
    return translate.make_openai_translate_fn(client)


# Import placed at bottom to avoid circular import issues at module load time.
from subtitle_translator import translate
