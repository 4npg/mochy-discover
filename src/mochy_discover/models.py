"""Data models matching Mochy's Library.json serde contract and pipeline domain types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class ArtistRef:
    """Reference to an artist in a Mochy SongItem."""

    name: str
    id: str | None = None

    def to_mochy_dict(self) -> dict[str, Any]:
        return {"name": self.name, "id": self.id}

    @classmethod
    def from_mochy_dict(cls, data: dict[str, Any]) -> ArtistRef:
        return cls(name=str(data.get("name") or ""), id=data.get("id"))


@dataclass(slots=True)
class AlbumRef:
    """Reference to an album in a Mochy SongItem."""

    name: str
    id: str | None = None

    def to_mochy_dict(self) -> dict[str, Any]:
        return {"name": self.name, "id": self.id}

    @classmethod
    def from_mochy_dict(cls, data: dict[str, Any]) -> AlbumRef:
        return cls(name=str(data.get("name") or ""), id=data.get("id"))


@dataclass(slots=True)
class SongItem:
    """Mochy YouTube/audio track metadata matching Rust serde SongItem."""

    id: str
    title: str
    artists: list[ArtistRef]
    album: AlbumRef | None
    duration: int | None
    thumbnail: str
    explicit: bool = False
    music_video_type: str | None = None
    source: str | None = None

    def to_mochy_dict(self) -> dict[str, Any]:
        """Serialize to Mochy camelCase JSON dict, omitting source when None."""
        payload: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "artists": [a.to_mochy_dict() for a in self.artists],
            "album": self.album.to_mochy_dict() if self.album is not None else None,
            "duration": self.duration,
            "thumbnail": str(self.thumbnail) if self.thumbnail is not None else "",
            "explicit": bool(self.explicit),
            "musicVideoType": self.music_video_type,
        }
        if self.source is not None:
            payload["source"] = self.source
        return payload

    @classmethod
    def from_mochy_dict(cls, data: dict[str, Any]) -> SongItem:
        """Deserialize from Mochy camelCase JSON dict."""
        raw_album = data.get("album")
        raw_dur = data.get("duration")
        return cls(
            id=str(data["id"]),
            title=str(data.get("title") or ""),
            artists=[ArtistRef.from_mochy_dict(a) for a in (data.get("artists") or [])],
            album=AlbumRef.from_mochy_dict(raw_album) if isinstance(raw_album, dict) else None,
            duration=int(raw_dur) if raw_dur is not None else None,
            thumbnail=str(data.get("thumbnail") or ""),
            explicit=bool(data.get("explicit", False)),
            music_video_type=data.get("musicVideoType"),
            source=data.get("source"),
        )


@dataclass(slots=True)
class LibrarySong:
    """Entry inside Library.json['songs']."""

    id: str
    item: SongItem
    liked_at: int | None = None
    last_played_at: int | None = None
    play_count: int = 0
    listened_ms: int = 0

    def to_mochy_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item": self.item.to_mochy_dict(),
            "likedAt": self.liked_at,
            "lastPlayedAt": self.last_played_at,
            "playCount": self.play_count,
            "listenedMs": self.listened_ms,
        }

    @classmethod
    def from_mochy_dict(cls, data: dict[str, Any]) -> LibrarySong:
        return cls(
            id=str(data["id"]),
            item=SongItem.from_mochy_dict(data["item"]),
            liked_at=data.get("likedAt"),
            last_played_at=data.get("lastPlayedAt"),
            play_count=int(data.get("playCount") or 0),
            listened_ms=int(data.get("listenedMs") or 0),
        )


@dataclass(slots=True)
class PlayEvent:
    """Entry inside Library.json['events']."""

    song_id: str
    played_at: int
    play_time: int | None = None

    def to_mochy_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "songId": self.song_id,
            "playedAt": self.played_at,
        }
        if self.play_time is not None:
            payload["playTime"] = self.play_time
        return payload

    @classmethod
    def from_mochy_dict(cls, data: dict[str, Any]) -> PlayEvent:
        raw_pt = data.get("playTime")
        return cls(
            song_id=str(data["songId"]),
            played_at=int(data["playedAt"]),
            play_time=int(raw_pt) if raw_pt is not None else None,
        )


@dataclass(slots=True)
class SkipEvent:
    """Entry inside Library.json['skips']."""

    song_id: str
    artists: list[str]
    at: int

    def to_mochy_dict(self) -> dict[str, Any]:
        return {
            "songId": self.song_id,
            "artists": list(self.artists),
            "at": self.at,
        }

    @classmethod
    def from_mochy_dict(cls, data: dict[str, Any]) -> SkipEvent:
        return cls(
            song_id=str(data["songId"]),
            artists=[str(a) for a in (data.get("artists") or [])],
            at=int(data["at"]),
        )


@dataclass(slots=True)
class LocalPlaylist:
    """Entry inside Library.json['playlists']."""

    id: str
    name: str
    created_at: int
    song_ids: list[str] = field(default_factory=list)
    is_pinned: bool = False
    cover: str | None = None
    description: str | None = None

    def to_mochy_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "createdAt": self.created_at,
            "songIds": list(self.song_ids),
            "isPinned": bool(self.is_pinned),
        }
        if self.cover is not None:
            payload["cover"] = self.cover
        if self.description is not None:
            payload["description"] = self.description
        return payload

    @classmethod
    def from_mochy_dict(cls, data: dict[str, Any]) -> LocalPlaylist:
        return cls(
            id=str(data["id"]),
            name=str(data.get("name") or ""),
            created_at=int(data.get("createdAt") or 0),
            song_ids=[str(s) for s in (data.get("songIds") or [])],
            is_pinned=bool(data.get("isPinned", False)),
            cover=data.get("cover"),
            description=data.get("description"),
        )


@dataclass(slots=True)
class CandidateTrack:
    """Intermediate retrieval candidate before YTM resolution and final ranking."""

    source: str
    layer: str
    arm_id: str
    seed_label: str
    title: str
    artist: str
    artists: list[str] = field(default_factory=list)
    album: str | None = None
    duration_secs: int | None = None
    video_id: str | None = None
    song_item: SongItem | None = None
    deezer_track_id: int | None = None
    deezer_rank: int | None = None
    bpm: float | None = None
    release_year: int | None = None
    release_date: str | None = None
    cluster_id: str | None = None
    seed_song_title: str | None = None


@dataclass(slots=True)
class RankedTrack:
    """Scored and sequenced track ready for playlist assembly and staging."""

    song: SongItem
    score: float
    arm_id: str
    layer: str
    cluster_id: str
    reason: str
    bpm: float | None = None
    is_familiar: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize RankedTrack with full SongItem and recommendation metadata."""
        return {
            "song": self.song.to_mochy_dict(),
            "score": float(self.score),
            "arm_id": self.arm_id,
            "layer": self.layer,
            "cluster_id": self.cluster_id,
            "reason": self.reason,
            "bpm": self.bpm,
            "is_familiar": bool(self.is_familiar),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RankedTrack:
        """Deserialize RankedTrack from staged JSON storage."""
        raw_bpm = data.get("bpm")
        return cls(
            song=SongItem.from_mochy_dict(data["song"]),
            score=float(data["score"]),
            arm_id=str(data["arm_id"]),
            layer=str(data["layer"]),
            cluster_id=str(data["cluster_id"]),
            reason=str(data.get("reason") or ""),
            bpm=float(raw_bpm) if raw_bpm is not None else None,
            is_familiar=bool(data.get("is_familiar", False)),
        )


@dataclass(slots=True)
class TasteCluster:
    """Detected listening taste cluster used to build Daily Mixes."""

    id: str
    name: str
    language: str
    primary_genre: str
    bridge_genres: list[str]
    weight: float
    artist_names: list[str]
    artist_ids: list[str]
    top_song_ids: list[str]


@dataclass(slots=True)
class ManagedPlaylist:
    """Playlist managed by mochy-discover (Discover Daily or Daily Mix 1..3)."""

    id: str
    name: str
    description: str
    cover: str
    tracks: list[RankedTrack]
    generated_at_ms: int
