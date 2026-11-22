from __future__ import annotations

import asyncio
import logging

from media_loader.config import Settings
from media_loader.errors import DownloadFailedError, UnsupportedMediaError
from media_loader.ytdlp import (
    MediaMetadata,
    is_retryable_error,
    player_clients_for,
    probe_source_metadata,
)

LOGGER = logging.getLogger(__name__)


async def _probe(
    canonical_url: str,
    proxy: str | None,
    settings: Settings,
    player_client: str | None = None,
) -> MediaMetadata:
    metadata, _info = await asyncio.to_thread(
        probe_source_metadata,
        canonical_url,
        proxy,
        settings,
        True,
        player_client=player_client,
    )
    return metadata


async def fetch_metadata(canonical_url: str, settings: Settings) -> MediaMetadata:
    proxy = settings.proxy_url or None
    last_error: BaseException | None = None
    for player_client in player_clients_for(canonical_url, settings):
        try:
            return await _probe(canonical_url, proxy, settings, player_client)
        except UnsupportedMediaError:
            raise
        except Exception as exc:
            if not is_retryable_error(exc):
                raise DownloadFailedError(str(exc)) from exc
            last_error = exc
            LOGGER.debug(
                "metadata probe failed for %s with player client %s: %s",
                canonical_url,
                player_client or "default",
                exc,
            )
    if last_error is not None:
        raise DownloadFailedError(str(last_error)) from last_error
    raise DownloadFailedError("metadata probe failed")
