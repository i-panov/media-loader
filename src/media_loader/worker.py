from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar

import redis.asyncio as aioredis
from arq import cron, func
from arq.connections import RedisSettings

from media_loader.auth import AUTH_NAMES_KEY
from media_loader.collections import CollectionStore
from media_loader.config import Settings, get_settings
from media_loader.errors import (
    DiskFullError,
    DownloadFailedError,
    JobCancelledError,
    LeaseLostError,
    MediaLoaderError,
    UnsupportedMediaError,
)
from media_loader.metadata_db import MetadataDatabase
from media_loader.progress import ProgressReporter
from media_loader.store import Store
from media_loader.transcode import build_output_plan, probe_media, remux_to_mkv, run_ffmpeg
from media_loader.utils import (
    atomic_move,
    hardlink_or_copy,
    iso,
    parse_dt,
    safe_filename,
    utcnow,
)
from media_loader.ytdlp import (
    DownloadResult,
    MediaMetadata,
    download_source,
    is_retryable_error,
    metadata_to_dict,
    player_clients_for,
)

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class AttemptResult:
    result: DownloadResult
    via_proxy: bool


def _source_is_ready(source: dict[str, Any] | None) -> bool:
    if not source or source.get("status") != "ready":
        return False
    path = source.get("source_path")
    if not path or not Path(str(path)).is_file():
        return False
    expires = parse_dt(str(source.get("expires_at") or ""))
    return bool(expires and expires > utcnow())


def _clear_directory(path: Path) -> None:
    for child in path.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            with contextlib.suppress(FileNotFoundError):
                child.unlink()


async def _save_job(store: Store, job: dict[str, Any]) -> None:
    await store.save_job(job)


async def _fail_job(
    store: Store,
    job: dict[str, Any],
    exc: BaseException,
    http_status: int | None = None,
    code: str | None = None,
) -> None:
    if isinstance(exc, MediaLoaderError):
        status = exc.http_status
        error_code = exc.code
        message = exc.message
    else:
        status = http_status or 502
        error_code = code or "internal_error"
        message = str(exc)
    now = iso(utcnow())
    job.update(
        status="failed",
        stage="failed",
        error=message[-2000:],
        error_code=error_code,
        http_status=status,
        finished_at=now,
    )
    job["progress"] = {"percent": None, "stage": "failed"}
    await _save_job(store, job)
    await asyncio.to_thread(shutil.rmtree, store.job_dir(str(job["request_key"])), True)
    LOGGER.error("job %s failed: %s", job.get("request_key"), message)


async def _download_source(
    job: dict[str, Any],
    source_key: str,
    canonical_url: str,
    temp_dir: Path,
    settings: Settings,
    store: Store,
    reporter: ProgressReporter,
    cancel_event: threading.Event,
    on_metadata: Callable[[MediaMetadata], None] | None = None,
) -> AttemptResult:
    proxy = settings.proxy_url or None
    use_proxy = proxy is not None
    last_error: BaseException | None = None
    partial_failures = 0
    for index, player_client in enumerate(player_clients_for(canonical_url, settings), start=1):
        job.update(
            stage="downloading",
            via_proxy=use_proxy,
            attempts=index,
            download_started_at=job.get("download_started_at") or iso(utcnow()),
        )
        await _save_job(store, job)
        await reporter.clear_source_async(source_key)
        await reporter.job_async(
            str(job["request_key"]),
            stage="downloading",
            percent=0,
            _force=True,
        )
        if temp_dir.exists():
            await asyncio.to_thread(_clear_directory, temp_dir)
        try:
            download_task = asyncio.create_task(
                asyncio.to_thread(
                    download_source,
                    canonical_url,
                    temp_dir,
                    proxy,
                    settings,
                    reporter,
                    source_key,
                    fast_fail=False,
                    cancel_event=cancel_event,
                    player_client=player_client,
                    on_metadata=on_metadata,
                )
            )
            try:
                result = await asyncio.shield(download_task)
            except asyncio.CancelledError:
                cancel_event.set()
                with contextlib.suppress(Exception):
                    await asyncio.shield(download_task)
                raise
            return AttemptResult(
                result=result,
                via_proxy=use_proxy,
            )
        except (UnsupportedMediaError, LeaseLostError):
            raise
        except Exception as exc:
            last_error = exc
            if not is_retryable_error(exc):
                raise DownloadFailedError(str(exc)) from exc
            downloaded = await asyncio.to_thread(
                reporter.source_downloaded_bytes,
                source_key,
            )
            if downloaded > 0:
                partial_failures += 1
                if partial_failures >= 2:
                    raise DownloadFailedError(str(exc)) from exc
                LOGGER.warning(
                    "download for %s failed after %s bytes with player client %s; "
                    "trying another client once",
                    canonical_url,
                    downloaded,
                    player_client or "default",
                )
            else:
                LOGGER.warning(
                    "download failed for %s with player client %s: %s",
                    canonical_url,
                    player_client or "default",
                    exc,
                )
    if last_error is not None:
        raise DownloadFailedError(str(last_error)) from last_error
    raise DownloadFailedError("download failed")


async def _store_source(
    job: dict[str, Any],
    source_key: str,
    canonical_url: str,
    settings: Settings,
    store: Store,
    reporter: ProgressReporter,
    metadata_db: MetadataDatabase,
    lock_name: str,
    lock_token: str,
    cancel_event: threading.Event,
    download_url: str | None = None,
) -> dict[str, Any]:
    network_url = download_url or canonical_url
    temp_dir = Path(tempfile.mkdtemp(prefix=f"source-{source_key}-", dir=settings.tmp_dir))
    now = utcnow()
    record: dict[str, Any] = {
        "source_key": source_key,
        "url": job["url"],
        "canonical_url": canonical_url,
        "status": "downloading",
        "created_at": iso(now),
        "download_started_at": iso(now),
        "finished_at": None,
        "expires_at": None,
        "source_path": None,
        "source_filename": None,
        "source_ext": None,
        "source_size": 0,
        "has_video": False,
        "width": None,
        "height": None,
        "source_quality": None,
        "video_codec": None,
        "audio_codec": None,
        "duration": None,
        "title": None,
        "thumbnail": None,
        "description": None,
        "available_qualities": [],
        "metadata_details": {},
        "via_proxy": False,
        "attempts": 0,
        "error": None,
    }
    await store.save_source(record)
    if shutil.disk_usage(settings.data_dir).free < settings.min_free_disk:
        record.update(
            status="failed",
            finished_at=iso(utcnow()),
            error="not enough free disk space for source download",
        )
        await store.save_source(record)
        raise DiskFullError("not enough free disk space for source download")
    job.update(
        status="downloading_source",
        stage="downloading",
        download_started_at=iso(now),
    )
    await _save_job(store, job)

    loop = asyncio.get_running_loop()

    def on_metadata(meta: MediaMetadata) -> None:
        async def save() -> None:
            try:
                record.update(
                    duration=meta.duration,
                    title=meta.title,
                    thumbnail=meta.thumbnail,
                    description=meta.description,
                    available_qualities=list(meta.available_qualities),
                    metadata_details=meta.details,
                )
                job.update(
                    title=meta.title,
                    duration=meta.duration,
                    thumbnail=meta.thumbnail,
                    description=meta.description,
                    available_qualities=list(meta.available_qualities),
                    metadata_details=meta.details,
                )
                await _save_job(store, job)
                await store.save_source(record)
            except Exception:
                LOGGER.exception("failed to save early source metadata")

        asyncio.run_coroutine_threadsafe(save(), loop).result()

    try:
        attempt = await _download_source(
            job,
            source_key,
            network_url,
            temp_dir,
            settings,
            store,
            reporter,
            cancel_event,
            on_metadata=on_metadata,
        )
        downloaded = await probe_media(attempt.result.path, settings)
        if downloaded.has_video:
            staged = temp_dir / "source.mkv"
            if attempt.result.path.suffix.lower() == ".mkv":
                if attempt.result.path != staged:
                    await asyncio.to_thread(atomic_move, attempt.result.path, staged)
            else:
                await remux_to_mkv(
                    attempt.result.path,
                    staged,
                    settings,
                    cancel_event=cancel_event,
                )
        else:
            ext = attempt.result.path.suffix.lower().lstrip(".") or "m4a"
            staged = temp_dir / f"source.{ext}"
            if attempt.result.path != staged:
                await asyncio.to_thread(atomic_move, attempt.result.path, staged)

        if cancel_event.is_set() or not await store.owns_lock(lock_name, lock_token):
            raise LeaseLostError
        media = await probe_media(staged, settings)
        if cancel_event.is_set() or not await store.owns_lock(lock_name, lock_token):
            raise LeaseLostError
        cache_dir = store.source_dir(source_key)
        await asyncio.to_thread(cache_dir.mkdir, parents=True, exist_ok=True)
        destination = cache_dir / staged.name
        await asyncio.to_thread(atomic_move, staged, destination)
        if cancel_event.is_set() or not await store.owns_lock(lock_name, lock_token):
            raise LeaseLostError
        meta = attempt.result.metadata
        title = meta.title
        ext = destination.suffix.lower().lstrip(".") or "mkv"
        finished = utcnow()
        record.update(
            status="ready",
            finished_at=iso(finished),
            expires_at=iso(finished + timedelta(seconds=settings.cache_ttl)),
            source_path=str(destination),
            source_filename=safe_filename(title, source_key, f".{ext}"),
            source_ext=ext,
            source_size=destination.stat().st_size,
            has_video=media.has_video,
            width=media.width,
            height=media.height,
            source_quality=(
                f"{min(media.width, media.height)}p" if media.width and media.height else None
            ),
            video_codec=media.video_codec,
            audio_codec=media.audio_codec,
            duration=media.duration or meta.duration,
            title=title,
            thumbnail=meta.thumbnail,
            description=meta.description,
            available_qualities=list(meta.available_qualities),
            metadata_details=meta.details,
            via_proxy=attempt.via_proxy,
            attempts=int(job.get("attempts") or 1),
            error=None,
        )
        await store.save_source(record)
        await store.mark_source_ready(record)
        db_metadata = metadata_to_dict(meta)
        db_metadata.update(
            {
                "has_video": media.has_video,
                "has_audio": media.has_audio,
                "width": media.width,
                "height": media.height,
                "max_quality": record["source_quality"],
                "available_qualities": record.get("available_qualities") or [],
                "video_codec": media.video_codec,
                "audio_codec": media.audio_codec,
                "duration": media.duration or meta.duration,
            }
        )
        try:
            await metadata_db.upsert(source_key, canonical_url, db_metadata)
        except Exception:
            LOGGER.exception("failed to save metadata to SQLite")
        job.update(
            via_proxy=attempt.via_proxy,
            attempts=record["attempts"],
            title=title,
            duration=record["duration"],
            thumbnail=record["thumbnail"],
            description=record.get("description"),
            available_qualities=record.get("available_qualities") or [],
            metadata_details=record.get("metadata_details") or {},
        )
        await reporter.job_async(str(job["request_key"]), stage="merging", percent=100, _force=True)
        return record
    except LeaseLostError:
        raise
    except asyncio.CancelledError:
        cancel_event.set()
        record.update(
            status="failed",
            finished_at=iso(utcnow()),
            error="source download cancelled",
        )
        await asyncio.shield(store.save_source(record))
        raise
    except Exception as exc:
        if cancel_event.is_set() or not await store.owns_lock(lock_name, lock_token):
            raise LeaseLostError from exc
        record.update(
            status="failed",
            finished_at=iso(utcnow()),
            error=str(exc)[-2000:],
            via_proxy=bool(job.get("via_proxy")),
            attempts=int(job.get("attempts") or 1),
        )
        await store.save_source(record)
        await asyncio.to_thread(shutil.rmtree, store.source_dir(source_key), True)
        raise
    finally:
        await asyncio.to_thread(shutil.rmtree, temp_dir, True)


async def _renew_lease(
    store: Store,
    lock_name: str,
    token: str,
    ttl: int,
    cancel_event: threading.Event,
) -> None:
    interval = max(1, ttl // 3)
    while True:
        await asyncio.sleep(interval)
        try:
            if not await store.renew_lock(lock_name, token, ttl):
                LOGGER.warning("source lock lease lost: %s", lock_name)
                cancel_event.set()
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("failed to renew source lock %s", lock_name)


async def _watch_cancel(
    store: Store,
    name: str,
    cancel_event: threading.Event,
) -> None:
    while not cancel_event.is_set():
        try:
            if await store.is_cancel_requested(name):
                cancel_event.set()
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("failed to check cancellation for %s", name)
        await asyncio.sleep(1)


async def ensure_source(
    job: dict[str, Any],
    source_key: str,
    canonical_url: str,
    settings: Settings,
    store: Store,
    reporter: ProgressReporter,
    metadata_db: MetadataDatabase,
    download_url: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    network_url = download_url or canonical_url
    deadline = time.monotonic() + settings.job_timeout
    if cancel_event is None:
        cancel_event = threading.Event()
    request_key_value = str(job.get("request_key") or "")

    async def use_source(source: dict[str, Any]) -> dict[str, Any]:
        await store.mark_source_access(source_key)
        await store.incr_active(source_key)
        return source

    while True:
        if cancel_event.is_set() or (
            request_key_value and await store.is_cancel_requested(request_key_value)
        ):
            raise JobCancelledError()
        source = await store.get_source(source_key)
        if _source_is_ready(source):
            assert source is not None
            return await use_source(source)
        lock_name = store.source_lock_name(source_key)
        lock = await store.acquire_lock(lock_name, settings.source_lock_ttl)
        if lock:
            heartbeat = asyncio.create_task(
                _renew_lease(
                    store,
                    lock_name,
                    lock,
                    settings.source_lock_ttl,
                    cancel_event,
                )
            )
            try:
                source = await store.get_source(source_key)
                if _source_is_ready(source):
                    assert source is not None
                    return await use_source(source)
                if source and not await store.delete_source(source_key):
                    await asyncio.sleep(0.5)
                    continue
                stored = await _store_source(
                    job,
                    source_key,
                    canonical_url,
                    settings,
                    store,
                    reporter,
                    metadata_db,
                    lock_name,
                    lock,
                    cancel_event,
                    download_url=network_url,
                )
                return await use_source(stored)
            finally:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
                await store.release_lock(lock_name, lock)

        job.update(status="waiting_for_source", stage="waiting")
        if source and source.get("download_started_at"):
            job["download_started_at"] = source["download_started_at"]
        await _save_job(store, job)
        LOGGER.info("job %s waiting for source %s", job["request_key"], source_key)

        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            if cancel_event.is_set() or (
                request_key_value and await store.is_cancel_requested(request_key_value)
            ):
                raise JobCancelledError()
            source = await store.get_source(source_key)
            if _source_is_ready(source):
                assert source is not None
                return await use_source(source)
            if source and source.get("status") in {"failed", "ready"}:
                break
            if not await store.redis.exists(store.lock_key(store.source_lock_name(source_key))):
                break
        else:
            raise DownloadFailedError("timed out waiting for source download")


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _title_for_output(
    title: str,
    media_type: str,
    actual_quality: str | None,
    suffix: str,
    season: int | None = None,
    episode: int | None = None,
) -> str:
    base = title
    if media_type == "video" and actual_quality:
        base = f"{base} [{actual_quality}]"
    if season is not None and episode is not None:
        base = f"S{season:02d}E{episode:02d} - {base}"
    elif episode is not None:
        base = f"E{episode:02d} - {base}"
    return safe_filename(base, "media", f".{suffix}")


async def _derive(
    job: dict[str, Any],
    source: dict[str, Any],
    settings: Settings,
    store: Store,
    reporter: ProgressReporter,
    cancel_event: threading.Event | None = None,
) -> None:
    source_path = Path(str(source["source_path"]))
    info = await probe_media(source_path, settings)
    media_type = str(job["media_type"])
    output_format = str(job["format"])
    requested_quality = job.get("quality")
    job_dir = store.job_dir(str(job["request_key"]))
    await asyncio.to_thread(shutil.rmtree, job_dir, True)
    await asyncio.to_thread(job_dir.mkdir, parents=True, exist_ok=True)

    provisional = job_dir / "output"
    plan = build_output_plan(
        settings,
        info,
        media_type,
        output_format,
        str(requested_quality) if requested_quality else None,
        provisional,
    )
    filename = _title_for_output(
        str(source.get("title") or "media"),
        media_type,
        plan.actual_quality,
        plan.suffix,
        _int_or_none(job.get("season")),
        _int_or_none(job.get("episode")),
    )
    output_path = job_dir / filename
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelledError()
    if plan.copy_source:
        await asyncio.to_thread(hardlink_or_copy, source_path, output_path)
    elif plan.command:
        source_size = source_path.stat().st_size
        if shutil.disk_usage(settings.job_dir).free < max(settings.min_free_disk, source_size):
            raise DiskFullError("not enough free disk space for derivation")
        plan.command[-1] = str(output_path)
        await run_ffmpeg(
            plan.command,
            info.duration,
            reporter,
            str(job["request_key"]),
            plan.stage,
            cancel_event=cancel_event,
        )
    if cancel_event is not None and cancel_event.is_set():
        raise JobCancelledError()

    size = output_path.stat().st_size
    now = iso(utcnow())
    job.update(
        status="ready",
        stage="ready",
        source_cached=bool(job.get("source_cached")),
        actual_quality=plan.actual_quality,
        source_quality=plan.source_quality,
        quality_clamped=plan.quality_clamped,
        output_path=str(output_path),
        output_filename=filename,
        content_type=plan.content_type,
        size=size,
        width=plan.width,
        height=plan.height,
        video_codec=plan.video_codec,
        audio_codec=plan.audio_codec,
        finished_at=now,
        error=None,
        error_code=None,
        http_status=200,
    )
    ttl = max(60, int(job.get("ttl") or settings.job_ttl))
    job["progress"] = {"percent": 100.0, "stage": "ready"}
    job["expires_at"] = iso(utcnow() + timedelta(seconds=ttl))
    await store.save_job(job, ttl=ttl)
    await reporter.job_async(str(job["request_key"]), stage="ready", percent=100, _force=True)


async def _process_job(
    settings: Settings,
    store: Store,
    metadata_db: MetadataDatabase,
    transcode_sem: asyncio.Semaphore,
    job: dict[str, Any],
) -> None:
    source_key = str(job["source_key"])
    canonical_url = str(job["canonical_url"])
    request_key_value = str(job["request_key"])
    reporter = ProgressReporter(settings)
    source_active = False
    cancel_event = threading.Event()
    cancel_watch = asyncio.create_task(_watch_cancel(store, request_key_value, cancel_event))
    try:
        source = await ensure_source(
            job,
            source_key,
            canonical_url,
            settings,
            store,
            reporter,
            metadata_db,
            download_url=str(job.get("url") or canonical_url),
            cancel_event=cancel_event,
        )
        source_active = True
        job["source_active"] = True
        now = iso(utcnow())
        job.update(
            status="processing",
            stage="processing",
            processing_started_at=now,
            source_quality=source.get("source_quality"),
            title=job.get("title") or source.get("title"),
            duration=job.get("duration") or source.get("duration"),
            thumbnail=job.get("thumbnail") or source.get("thumbnail"),
            description=job.get("description") or source.get("description"),
            available_qualities=source.get("available_qualities") or [],
            metadata_details=source.get("metadata_details") or {},
            via_proxy=source.get("via_proxy", job.get("via_proxy")),
            attempts=source.get("attempts", job.get("attempts")),
        )
        await _save_job(store, job)
        async with transcode_sem:
            await _derive(job, source, settings, store, reporter, cancel_event)
    except asyncio.CancelledError:
        await asyncio.shield(_fail_job(store, job, JobCancelledError()))
        raise
    except LeaseLostError as exc:
        if cancel_event.is_set() or await store.is_cancel_requested(request_key_value):
            await _fail_job(store, job, JobCancelledError())
            return
        await _fail_job(store, job, exc)
    except MediaLoaderError as exc:
        await _fail_job(store, job, exc)
    except Exception as exc:
        LOGGER.exception("unexpected job error")
        await _fail_job(store, job, exc)
    finally:
        cancel_watch.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_watch
        await store.clear_cancel(request_key_value)
        reporter.close()
        if source_active:
            await store.decr_active(source_key)


async def process_request(
    ctx: dict[str, Any],
    request_key: str,
    arq_token: str | None = None,
) -> None:
    settings: Settings = ctx["settings"]
    store: Store = ctx["store"]
    transcode_sem: asyncio.Semaphore = ctx["transcode_sem"]
    metadata_db: MetadataDatabase = ctx["metadata_db"]
    lock_name = f"job:{request_key}"
    lock_token = await store.acquire_lock(lock_name, settings.job_timeout)
    if lock_token is None:
        LOGGER.info("job %s is already being executed", request_key)
        return
    try:
        job = await store.get_job(request_key)
        if not job:
            LOGGER.warning("job %s disappeared before processing", request_key)
            return
        if arq_token and job.get("arq_token") and arq_token != job["arq_token"]:
            LOGGER.info("stale arq job %s ignored", request_key)
            return
        if job.get("status") in {"ready", "failed"}:
            return
        await _process_job(
            settings,
            store,
            metadata_db,
            transcode_sem,
            job,
        )
    finally:
        await store.release_lock(lock_name, lock_token)


async def _wait_for_job(
    store: Store,
    request_key: str,
    timeout: float,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = await store.get_job(request_key)
        if job and job.get("status") in {"ready", "failed"}:
            return job
        await asyncio.sleep(2)
    return await store.get_job(request_key)


def _collection_job(
    collection: dict[str, Any],
    episode: dict[str, Any],
    settings: Settings,
) -> dict[str, Any]:
    now = iso(utcnow())
    return {
        "request_key": str(episode["request_key"]),
        "source_key": str(episode["source_key"]),
        "url": str(episode["url"]),
        "canonical_url": str(episode.get("canonical_url") or episode["url"]),
        "media_type": str(collection["media_type"]),
        "format": str(collection["format"]),
        "quality": collection.get("quality"),
        "collection_key": str(collection["collection_key"]),
        "season": episode.get("season"),
        "episode": episode.get("episode"),
        "source_cached": False,
        "status": "queued",
        "stage": "queued",
        "created_at": now,
        "download_started_at": None,
        "processing_started_at": None,
        "finished_at": None,
        "title": episode.get("title"),
        "duration": episode.get("duration"),
        "thumbnail": None,
        "description": None,
        "available_qualities": [],
        "metadata_details": {},
        "source_quality": None,
        "actual_quality": None,
        "quality_clamped": False,
        "via_proxy": False,
        "attempts": 0,
        "error": None,
        "error_code": None,
        "http_status": None,
        "progress": {"percent": 0.0, "stage": "queued"},
        "ttl": settings.collection_ttl,
    }


def _apply_job_to_episode(episode: dict[str, Any], job: dict[str, Any]) -> None:
    episode.update(
        status=job.get("status") or "failed",
        error=job.get("error"),
        title=job.get("title") or episode.get("title"),
        size=job.get("size"),
        filename=job.get("output_filename"),
        duration=job.get("duration") or episode.get("duration"),
        actual_quality=job.get("actual_quality"),
    )


def _update_collection_counts(collection: dict[str, Any]) -> None:
    entries = [item for item in collection.get("episodes") or [] if isinstance(item, dict)]
    ready = sum(1 for item in entries if item.get("status") == "ready")
    failed = sum(1 for item in entries if item.get("status") == "failed")
    total = len(entries)
    processed = ready + failed
    collection["episodes_ready"] = ready
    collection["episodes_failed"] = failed
    collection["episodes_total"] = total
    collection["progress"] = {
        "percent": round(processed / total * 100.0, 2) if total else 0.0,
        "stage": "collection",
    }


async def process_collection(
    ctx: dict[str, Any],
    collection_key: str,
    arq_token: str | None = None,
) -> None:
    settings: Settings = ctx["settings"]
    store: Store = ctx["store"]
    lock_name = f"collection:{collection_key}"
    lock_token = await store.acquire_lock(lock_name, settings.collection_job_timeout)
    if lock_token is None:
        LOGGER.info("collection %s is already being executed", collection_key)
        return
    try:
        await _process_collection(ctx, collection_key, arq_token)
    finally:
        await store.release_lock(lock_name, lock_token)


async def _process_collection(
    ctx: dict[str, Any],
    collection_key: str,
    arq_token: str | None = None,
) -> None:
    settings: Settings = ctx["settings"]
    store: Store = ctx["store"]
    collections: CollectionStore = ctx["collections"]
    transcode_sem: asyncio.Semaphore = ctx["transcode_sem"]
    metadata_db: MetadataDatabase = ctx["metadata_db"]

    collection = await collections.get(collection_key)
    if not collection:
        LOGGER.warning("collection %s disappeared before processing", collection_key)
        return
    if arq_token and collection.get("arq_token") and arq_token != collection["arq_token"]:
        LOGGER.info("stale arq collection job %s ignored", collection_key)
        return
    if collection.get("status") in {"ready", "failed"}:
        return

    collection.update(
        status="processing",
        stage="processing",
        started_at=collection.get("started_at") or iso(utcnow()),
        error=None,
        error_code=None,
    )
    await collections.save(collection)
    try:
        entries = [item for item in collection.get("episodes") or [] if isinstance(item, dict)]
        for episode in entries:
            if await store.is_cancel_requested(collection_key):
                raise JobCancelledError("collection job cancelled")
            request_key_value = str(episode["request_key"])
            existing = await store.get_job(request_key_value)
            output_path = str((existing or {}).get("output_path") or "")
            if (
                existing
                and existing.get("status") == "ready"
                and output_path
                and Path(output_path).is_file()
            ):
                existing["ttl"] = settings.collection_ttl
                existing["expires_at"] = iso(utcnow() + timedelta(seconds=settings.collection_ttl))
                await store.save_job(existing, ttl=settings.collection_ttl)
                _apply_job_to_episode(episode, existing)
                _update_collection_counts(collection)
                await collections.save(collection)
                continue

            if existing and existing.get("status") not in {"ready", "failed"}:
                if existing.get("status") == "queued":
                    existing.update(
                        arq_token=f"collection:{collection_key}",
                        ttl=settings.collection_ttl,
                        collection_key=collection_key,
                        season=episode.get("season"),
                        episode=episode.get("episode"),
                        title=existing.get("title") or episode.get("title"),
                    )
                    await store.save_job(existing, ttl=settings.collection_ttl)
                    job = existing
                else:
                    waited: dict[str, Any] | None = existing
                    while waited and waited.get("status") not in {"ready", "failed"}:
                        waited = await _wait_for_job(
                            store,
                            request_key_value,
                            settings.job_timeout,
                        )
                    if (
                        waited
                        and waited.get("status") == "ready"
                        and str(waited.get("output_path") or "")
                        and Path(str(waited["output_path"])).is_file()
                    ):
                        waited["ttl"] = settings.collection_ttl
                        waited["expires_at"] = iso(
                            utcnow() + timedelta(seconds=settings.collection_ttl)
                        )
                        await store.save_job(waited, ttl=settings.collection_ttl)
                        _apply_job_to_episode(episode, waited)
                        _update_collection_counts(collection)
                        await collections.save(collection)
                        continue
                    job = _collection_job(collection, episode, settings)
                    job["arq_token"] = f"collection:{collection_key}"
                    await store.save_job(job, ttl=settings.collection_ttl)
            else:
                job = _collection_job(collection, episode, settings)
                job["arq_token"] = f"collection:{collection_key}"
                await store.save_job(job, ttl=settings.collection_ttl)
            collection["current"] = {
                "request_key": request_key_value,
                "season": episode.get("season"),
                "episode": episode.get("episode"),
                "title": episode.get("title"),
            }
            _update_collection_counts(collection)
            await collections.save(collection)
            await _process_job(
                settings,
                store,
                metadata_db,
                transcode_sem,
                job,
            )
            processed = await store.get_job(request_key_value)
            if processed:
                _apply_job_to_episode(episode, processed)
            else:
                episode.update(status="failed", error="episode job disappeared")
            collection["current"] = None
            _update_collection_counts(collection)
            await collections.save(collection)
    except asyncio.CancelledError:
        collection.update(
            status="failed",
            stage="failed",
            error="collection job cancelled",
            error_code="job_cancelled",
            finished_at=iso(utcnow()),
        )
        collection["progress"] = {"percent": None, "stage": "failed"}
        collection["current"] = None
        await store.clear_cancel(collection_key)
        await asyncio.shield(collections.save(collection))
        raise
    except JobCancelledError:
        collection.update(
            status="failed",
            stage="failed",
            error="collection job cancelled",
            error_code="job_cancelled",
            finished_at=iso(utcnow()),
        )
        collection["progress"] = {"percent": None, "stage": "failed"}
        collection["current"] = None
        await store.clear_cancel(collection_key)
        await collections.save(collection)
        return
    except Exception as exc:
        LOGGER.exception("collection %s failed", collection_key)
        collection.update(
            status="failed",
            stage="failed",
            error=str(exc)[-2000:],
            error_code="collection_failed",
            finished_at=iso(utcnow()),
        )
        collection["progress"] = {"percent": None, "stage": "failed"}
        collection["current"] = None
        await collections.save(collection)
        return

    _update_collection_counts(collection)
    finished = iso(utcnow())
    if int(collection.get("episodes_ready") or 0):
        collection.update(
            status="ready",
            stage="ready",
            finished_at=finished,
            error=None,
            error_code=None,
            partial=bool(collection.get("episodes_failed")),
        )
        collection["progress"] = {"percent": 100.0, "stage": "ready"}
    else:
        collection.update(
            status="failed",
            stage="failed",
            finished_at=finished,
            error="all episodes failed",
            error_code="collection_failed",
        )
        collection["progress"] = {"percent": None, "stage": "failed"}
    collection["current"] = None
    collection["expires_at"] = iso(utcnow() + timedelta(seconds=settings.collection_ttl))
    await collections.save(collection)


async def cleanup_task(ctx: dict[str, Any]) -> None:
    store: Store = ctx["store"]
    try:
        sources = await store.cleanup_sources()
        jobs = await store.cleanup_jobs()
        LOGGER.info("cleanup: sources=%s jobs_removed=%s", sources, jobs)
    except Exception:
        LOGGER.exception("cleanup failed")


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    logging.getLogger().setLevel(settings.log_level.upper())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings.ensure_dirs()
    redis: Any = aioredis.Redis.from_url(settings.redis_url, decode_responses=True)
    ctx["settings"] = settings
    ctx["redis"] = redis
    ctx["store"] = Store(redis, settings)
    ctx["collections"] = CollectionStore(redis, settings)
    ctx["metadata_db"] = MetadataDatabase(settings.metadata_db_path)
    ctx["transcode_sem"] = asyncio.Semaphore(settings.max_concurrent_transcodes)
    await ctx["store"].clear_execution_locks()
    recovered = await ctx["store"].recover_incomplete_jobs()
    if recovered:
        LOGGER.warning("recovered %s incomplete jobs after worker restart", recovered)
    recovered_collections = await ctx["collections"].recover_incomplete(ctx["store"])
    if recovered_collections:
        LOGGER.warning(
            "recovered %s incomplete collections after worker restart",
            recovered_collections,
        )
    if settings.auth_enabled and await redis.hlen(AUTH_NAMES_KEY) == 0:
        LOGGER.warning(
            "no API tokens configured; create one with media-loader-auth create --name ..."
        )


async def shutdown(ctx: dict[str, Any]) -> None:
    metadata_db = ctx.get("metadata_db")
    if metadata_db is not None:
        await metadata_db.close()
    redis = ctx.get("redis")
    if redis is not None:
        await redis.aclose()


def _cleanup_schedule(interval: int) -> tuple[set[int] | None, set[int]]:
    if interval >= 3600:
        step = max(1, round(interval / 3600))
        return set(range(0, 24, step)), {0}
    step = max(1, round(interval / 60))
    return None, set(range(0, 60, step))


class WorkerSettings:
    settings = get_settings()
    functions: ClassVar[list[Any]] = [
        process_request,
        func(process_collection, timeout=settings.collection_job_timeout),
    ]
    cleanup_hour, cleanup_minute = _cleanup_schedule(settings.cache_cleanup_interval)
    cron_jobs: ClassVar[list[Any]] = [
        cron(
            cleanup_task,
            hour=cleanup_hour,
            minute=cleanup_minute,
            run_at_startup=True,
        )
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = settings.max_concurrent_jobs
    job_timeout = settings.job_timeout
    keep_result = 0
    max_tries = 1
    health_check_interval = 30
