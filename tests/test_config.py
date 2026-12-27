from __future__ import annotations

from pathlib import Path

import pytest

from media_loader.config import Settings, parse_duration, parse_size


def test_parse_duration() -> None:
    assert parse_duration("24h") == 86400
    assert parse_duration("1h30m") == 5400
    assert parse_duration(90) == 90


def test_parse_size() -> None:
    assert parse_size("5GB") == 5 * 1024**3
    assert parse_size("512MiB") == 512 * 1024**2
    assert parse_size(100) == 100


def test_settings_human_values(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        cache_ttl="24h",  # type: ignore[arg-type]
        cache_max_size="5GB",  # type: ignore[arg-type]
        quality_levels="360p,720p,1080p",
    )
    assert settings.cache_ttl == 86400
    assert settings.cache_max_size == 5 * 1024**3
    assert settings.quality_level_set == {"360p", "720p", "1080p"}
    assert settings.cache_dir == tmp_path / "cache"
    assert settings.job_dir == tmp_path / "jobs"
    assert settings.tmp_dir == tmp_path / "tmp"
    assert settings.metadata_db_path == tmp_path / "metadata.sqlite3"
    assert settings.youtube_player_clients == (
        None,
        "tv_embedded",
        "web_embedded",
        "mweb",
        "android_vr",
    )


def test_youtube_player_clients_default(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        ytdlp_youtube_player_clients="default, tv_embedded,,",
    )
    assert settings.youtube_player_clients == (None, "tv_embedded")


def test_download_capability_tokens_are_not_in_uvicorn_access_logs() -> None:
    from pathlib import Path

    compose = Path("compose.yaml").read_text()
    dockerfile = Path("Dockerfile").read_text()
    assert "--no-access-log" in compose
    assert "--no-access-log" in dockerfile


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_concurrent_jobs", 0),
        ("max_concurrent_transcodes", 0),
        ("source_lock_ttl", 0),
        ("max_collection_episodes", -1),
        ("quality_levels", "high"),
        ("video_crf", 52),
    ],
)
def test_invalid_setting_ranges_rejected(field: str, value: object) -> None:
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})  # type: ignore[call-arg, arg-type]
