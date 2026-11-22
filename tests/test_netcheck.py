from __future__ import annotations

import pytest

import media_loader.netcheck as netcheck
from media_loader.config import Settings
from media_loader.errors import DownloadFailedError, UnsupportedMediaError
from media_loader.ytdlp import MediaMetadata


def _metadata() -> MediaMetadata:
    return MediaMetadata(
        title="Example",
        description="Text",
        duration=10.0,
        thumbnail=None,
        has_video=True,
        has_audio=True,
        width=1280,
        height=720,
        max_quality="720p",
        available_qualities=("720p",),
        video_codec="h264",
        audio_codec="aac",
        details={"id": "abc"},
    )


async def test_fetch_metadata_uses_proxy(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxies: list[str | None] = []

    def fake_probe(
        url: str,
        proxy: str | None,
        settings: Settings,
        fast_fail: bool,
        player_client: str | None = None,
    ) -> tuple[MediaMetadata, dict[str, object]]:
        del url, settings, fast_fail, player_client
        proxies.append(proxy)
        return _metadata(), {}

    monkeypatch.setattr(netcheck, "probe_source_metadata", fake_probe)
    settings.proxy_url = ""
    assert (await netcheck.fetch_metadata("https://example.com/video", settings)).title == "Example"
    assert proxies == [None]

    settings.proxy_url = "socks5://proxy.example:1080"
    await netcheck.fetch_metadata("https://example.com/video", settings)
    assert proxies == [None, settings.proxy_url]


async def test_fetch_metadata_iterates_youtube_clients(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.ytdlp_youtube_player_clients = "default,tv_embedded"
    clients: list[str | None] = []

    def fake_probe(
        url: str,
        proxy: str | None,
        settings: Settings,
        fast_fail: bool,
        player_client: str | None = None,
    ) -> tuple[MediaMetadata, dict[str, object]]:
        del url, proxy, settings, fast_fail
        clients.append(player_client)
        if len(clients) == 1:
            raise RuntimeError("connection reset by peer")
        return _metadata(), {}

    monkeypatch.setattr(netcheck, "probe_source_metadata", fake_probe)
    result = await netcheck.fetch_metadata("https://www.youtube.com/watch?v=abc", settings)
    assert result.title == "Example"
    assert clients == [None, "tv_embedded"]


async def test_fetch_metadata_non_retryable_and_unsupported(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*args: object, **kwargs: object) -> tuple[MediaMetadata, dict[str, object]]:
        del args, kwargs
        raise RuntimeError("video unavailable")

    monkeypatch.setattr(netcheck, "probe_source_metadata", unavailable)
    with pytest.raises(DownloadFailedError, match="video unavailable"):
        await netcheck.fetch_metadata("https://example.com/video", settings)

    def unsupported(*args: object, **kwargs: object) -> tuple[MediaMetadata, dict[str, object]]:
        del args, kwargs
        raise UnsupportedMediaError("playlists are not supported")

    monkeypatch.setattr(netcheck, "probe_source_metadata", unsupported)
    with pytest.raises(UnsupportedMediaError):
        await netcheck.fetch_metadata("https://example.com/video", settings)


async def test_fetch_metadata_reports_last_error(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.ytdlp_youtube_player_clients = "default,tv_embedded"
    calls = 0

    def fake_probe(*args: object, **kwargs: object) -> tuple[MediaMetadata, dict[str, object]]:
        nonlocal calls
        del args, kwargs
        calls += 1
        raise RuntimeError(f"connection reset {calls}")

    monkeypatch.setattr(netcheck, "probe_source_metadata", fake_probe)
    with pytest.raises(DownloadFailedError, match="connection reset 2"):
        await netcheck.fetch_metadata("https://www.youtube.com/watch?v=abc", settings)
    assert calls == 2
