"""Shared pytest fixtures for mochy-discover tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """Return an isolated runtime data directory for mochy-discover."""
    d = tmp_path / "mochy-discover-data"
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture
def sample_library_dict() -> dict:
    """Minimal valid Mochy Library.json payload matching serde contract."""
    return {
        "songs": {
            "dQw4w9WgXcQ": {
                "id": "dQw4w9WgXcQ",
                "item": {
                    "id": "dQw4w9WgXcQ",
                    "title": "Tinh Yeu Vi Mo",
                    "artists": [{"name": "Wren Evans", "id": "UCwren123"}],
                    "album": {"name": "Loi Choi", "id": "MPREb_wren1"},
                    "duration": 215,
                    "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
                    "explicit": False,
                    "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
                },
                "likedAt": 1797200000000,
                "lastPlayedAt": 1797250000000,
                "playCount": 3,
                "listenedMs": 600000,
            }
        },
        "events": [
            {"songId": "dQw4w9WgXcQ", "playedAt": 1797250000000, "playTime": 200000}
        ],
        "skips": [],
        "playlists": [
            {
                "id": "user-pl-1",
                "name": "My Favorites",
                "createdAt": 1797000000000,
                "songIds": ["dQw4w9WgXcQ"],
                "isPinned": False,
                "cover": "bl",
                "description": "Personal playlist",
            }
        ],
    }


@pytest.fixture
def sample_library_path(tmp_path: Path, sample_library_dict: dict) -> Path:
    """Write sample_library_dict to a temporary Library.json file."""
    path = tmp_path / "Mochy" / "Library.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sample_library_dict, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
