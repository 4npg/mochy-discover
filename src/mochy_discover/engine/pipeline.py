"""Stage 5 pipeline orchestrator for refresh, staging/apply, Smart Radio, and MCP playback."""

from __future__ import annotations

import inspect
import logging
import random
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal

from mochy_discover.clients.deezer import DeezerClient
from mochy_discover.clients.innertube import InnerTubeClient
from mochy_discover.clients.itunes import ITunesClient
from mochy_discover.config import MANAGED_PLAYLIST_IDS, AppConfig, load_config, save_config
from mochy_discover.db import StateStore, read_state_snapshot
from mochy_discover.engine.bandit import evaluate_feedback
from mochy_discover.engine.human_verify import verify_ranked_tracks
from mochy_discover.engine.ranker import assemble_daily_playlists, assemble_smart_radio, rank_candidates
from mochy_discover.engine.retrieval import retrieve_candidates, retrieve_radio_candidates
from mochy_discover.engine.taste import build_taste_profile, normalize_artist_name
from mochy_discover.mcp_client import MochyMcpClient
from mochy_discover.mochy_io import (
    LibraryData,
    MochyStatus,
    graceful_restart_apply,
    load_library,
    probe_mochy_status,
    write_managed_playlists,
)
from mochy_discover.models import AlbumRef, ArtistRef, ManagedPlaylist, RankedTrack, SongItem

MIN_DISCOVER_DAILY_TRACKS = 4
_LOG_MAX_BYTES = 1_048_576
_LOG_BACKUP_COUNT = 3
_EMPTY_FEEDBACK: dict[str, int] = {
    "evaluated": 0,
    "liked": 0,
    "completed": 0,
    "skipped": 0,
    "decayed": 0,
}

_PLAYLIST_TARGET_MAP: dict[str, str] = {
    "daily": MANAGED_PLAYLIST_IDS[0],
    "discover-daily": MANAGED_PLAYLIST_IDS[0],
    "discover_daily": MANAGED_PLAYLIST_IDS[0],
    "discover daily": MANAGED_PLAYLIST_IDS[0],
    MANAGED_PLAYLIST_IDS[0]: MANAGED_PLAYLIST_IDS[0],
    "mix1": MANAGED_PLAYLIST_IDS[1],
    "mix-1": MANAGED_PLAYLIST_IDS[1],
    "mix 1": MANAGED_PLAYLIST_IDS[1],
    MANAGED_PLAYLIST_IDS[1]: MANAGED_PLAYLIST_IDS[1],
    "mix2": MANAGED_PLAYLIST_IDS[2],
    "mix-2": MANAGED_PLAYLIST_IDS[2],
    "mix 2": MANAGED_PLAYLIST_IDS[2],
    MANAGED_PLAYLIST_IDS[2]: MANAGED_PLAYLIST_IDS[2],
    "mix3": MANAGED_PLAYLIST_IDS[3],
    "mix-3": MANAGED_PLAYLIST_IDS[3],
    "mix 3": MANAGED_PLAYLIST_IDS[3],
    MANAGED_PLAYLIST_IDS[3]: MANAGED_PLAYLIST_IDS[3],
}


@dataclass(slots=True)
class RefreshResult:
    """Outcome summary returned by `run_refresh`."""

    playlists: list[ManagedPlaylist]
    applied: bool
    staged: bool
    skipped_already_ran: bool
    feedback_counts: dict[str, int]
    message: str


@contextmanager
def _run_logger(data_dir: Path) -> Iterator[logging.Logger]:
    """Attach a scoped RotatingFileHandler for `data_dir/logs/mochy-discover.log`."""
    log_dir = Path(data_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "mochy-discover.log"

    logger = logging.getLogger("mochy_discover.pipeline")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    handler = RotatingFileHandler(
        log_path,
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    try:
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.flush()
        handler.close()


async def _close_client(client: Any) -> None:
    """Close an async client safely via `aclose()` if present."""
    aclose = getattr(client, "aclose", None)
    if callable(aclose):
        res = aclose()
        if inspect.isawaitable(res):
            await res


def _sync_discovered_exe(data_dir: Path, cfg: AppConfig, status: MochyStatus) -> None:
    """Persist newly discovered running Mochy executable path into config.toml."""
    if (
        status.running
        and status.exe_path is not None
        and (cfg.mochy_exe_path is None or Path(cfg.mochy_exe_path) != Path(status.exe_path))
    ):
        cfg.mochy_exe_path = status.exe_path
        save_config(data_dir, cfg)


def _probe_and_sync_exe(
    data_dir: Path,
    cfg: AppConfig,
    *,
    persist: bool = True,
) -> MochyStatus:
    """Probe Mochy lock/PID status and persist newly discovered exe_path into config.toml."""
    mochy_dir = cfg.mochy_library_path.parent
    status = probe_mochy_status(mochy_dir, saved_exe=cfg.mochy_exe_path)
    if persist:
        _sync_discovered_exe(data_dir, cfg, status)
    return status


def _discover_daily_count(playlists: list[ManagedPlaylist]) -> int:
    """Return the track count of Discover Daily in a generated playlist batch."""
    daily = next((pl for pl in playlists if pl.id == MANAGED_PLAYLIST_IDS[0]), None)
    return len(daily.tracks) if daily is not None else 0


def _local_today_str() -> str:
    """Return local calendar date formatted as YYYY-MM-DD."""
    return datetime.now().strftime("%Y-%m-%d")


def _record_non_familiar_recommendations(
    store: StateStore, playlists: list[ManagedPlaylist], now_ms: int
) -> None:
    """Persist new discovery tracks (excluding familiar anchors) into recommended_history."""
    for pl in playlists:
        new_tracks = [track for track in pl.tracks if not track.is_familiar]
        if new_tracks:
            store.record_recommendations(pl.id, new_tracks, now_ms)


def _apply_to_library(
    base_dir: Path,
    cfg: AppConfig,
    store: StateStore,
    playlists: list[ManagedPlaylist],
    *,
    restart: bool,
    force: bool,
    logger: logging.Logger,
) -> tuple[bool, str]:
    """Write playlists to Library.json directly or via graceful Mochy restart, marking staged applied."""
    backup_dir = base_dir / "backups"
    mochy_dir = cfg.mochy_library_path.parent

    if restart:
        ok, msg = graceful_restart_apply(
            mochy_dir,
            cfg.mochy_library_path,
            backup_dir,
            store,
            playlists,
            saved_exe=cfg.mochy_exe_path,
            force=force,
            daily_archive_keep=cfg.daily_archive_keep,
        )
        if ok:
            store.mark_staged_applied(int(time.time() * 1000))
            logger.info("Applied playlists via restart: %s", msg)
        else:
            logger.warning("Restart apply deferred: %s", msg)
        return (ok, msg)

    stats = write_managed_playlists(
        cfg.mochy_library_path,
        backup_dir,
        store,
        playlists,
        daily_archive_keep=cfg.daily_archive_keep,
    )
    store.mark_staged_applied(int(time.time() * 1000))
    msg = (
        f"Applied {stats['written_playlists']} playlist(s) to Library.json "
        f"(+{stats['added_songs']} new, -{stats['pruned_songs']} pruned)."
    )
    logger.info(msg)
    return (True, msg)


async def run_refresh(
    data_dir: Path,
    dry_run: bool = False,
    apply_restart: bool = False,
    no_apply: bool = False,
    force: bool = False,
    only_if_due_today: bool = False,
) -> RefreshResult:
    """Run the full 4-stage discovery pipeline and stage or apply managed playlists."""
    base_dir = Path(data_dir)
    today_str = _local_today_str()

    with _run_logger(base_dir) as logger:
        store = StateStore(base_dir / "state.db")
        try:
            if only_if_due_today and not force and store.last_refresh_date() == today_str:
                msg = f"Refresh already ran today ({today_str}); skipping."
                logger.info(msg)
                return RefreshResult(
                    playlists=[],
                    applied=False,
                    staged=False,
                    skipped_already_ran=True,
                    feedback_counts=dict(_EMPTY_FEEDBACK),
                    message=msg,
                )

            cfg = load_config(base_dir)
            if not cfg.mochy_library_path.exists():
                raise FileNotFoundError(
                    f"Mochy Library.json not found at {cfg.mochy_library_path}"
                )
            library = load_library(cfg.mochy_library_path)

            now_ms = int(time.time() * 1000)
            rng = random.Random()

            if dry_run:
                feedback_counts = dict(_EMPTY_FEEDBACK)
            else:
                feedback_counts = evaluate_feedback(library, store, now_ms)

            deezer = DeezerClient(store)
            innertube = InnerTubeClient(store)
            itunes = ITunesClient(store)
            try:
                taste = await build_taste_profile(library, cfg, deezer, innertube, now_ms)
                candidates = await retrieve_candidates(
                    taste, library, cfg, deezer, innertube, store, now_ms, rng
                )
                ranked = rank_candidates(candidates, taste, store, cfg, now_ms, rng)
                target_unheard = (
                    max(0, int(cfg.playlist_size)) * (1 + max(0, int(cfg.max_daily_mixes))) + 25
                )
                verify_report = await verify_ranked_tracks(
                    ranked, taste, cfg, deezer, itunes, target_unheard_count=target_unheard
                )
                logger.info(
                    "Human verification: kept=%d unheard=%d dropped=%s circuit_broken=%s",
                    len(verify_report.verified),
                    verify_report.verified_unheard_count,
                    verify_report.dropped_counts,
                    verify_report.itunes_circuit_broken,
                )
                playlists = assemble_daily_playlists(
                    verify_report.verified, taste, library, cfg, now_ms, rng
                )
            finally:
                await _close_client(deezer)
                await _close_client(innertube)
                await _close_client(itunes)

            daily_count = _discover_daily_count(playlists)
            min_healthy = (
                max(MIN_DISCOVER_DAILY_TRACKS, cfg.playlist_size // 2)
                if cfg.playlist_size >= MIN_DISCOVER_DAILY_TRACKS
                else MIN_DISCOVER_DAILY_TRACKS
            )
            if daily_count < MIN_DISCOVER_DAILY_TRACKS or (
                verify_report.itunes_circuit_broken and daily_count < min_healthy
            ):
                if verify_report.itunes_circuit_broken and daily_count < min_healthy:
                    msg = (
                        f"Aborted refresh: iTunes circuit breaker cut Discover Daily to "
                        f"{daily_count} track(s) (< {min_healthy}); preserved existing Library.json "
                        "and staged playlists."
                    )
                else:
                    msg = (
                        f"Aborted refresh: Discover Daily yielded {daily_count} track(s) "
                        f"(< {MIN_DISCOVER_DAILY_TRACKS}); preserved existing Library.json and staged playlists."
                    )
                logger.warning(msg)
                return RefreshResult(
                    playlists=playlists,
                    applied=False,
                    staged=False,
                    skipped_already_ran=False,
                    feedback_counts=feedback_counts,
                    message=msg,
                )

            if dry_run:
                msg = (
                    f"Dry run complete: generated {len(playlists)} playlist(s) "
                    f"({daily_count} tracks in Discover Daily); no files or state written."
                )
                logger.info(msg)
                return RefreshResult(
                    playlists=playlists,
                    applied=False,
                    staged=False,
                    skipped_already_ran=False,
                    feedback_counts=feedback_counts,
                    message=msg,
                )

            status = _probe_and_sync_exe(base_dir, cfg, persist=True)
            _record_non_familiar_recommendations(store, playlists, now_ms)
            store.save_staged_playlists(playlists, now_ms)
            store.set_last_refresh_date(today_str)

            if no_apply:
                msg = (
                    f"Staged {len(playlists)} playlist(s) ({daily_count} in Discover Daily); "
                    "Library.json left untouched (--no-apply)."
                )
                logger.info(msg)
                return RefreshResult(
                    playlists=playlists,
                    applied=False,
                    staged=True,
                    skipped_already_ran=False,
                    feedback_counts=feedback_counts,
                    message=msg,
                )

            if not status.lock_held or apply_restart:
                ok, apply_msg = _apply_to_library(
                    base_dir,
                    cfg,
                    store,
                    playlists,
                    restart=status.lock_held and apply_restart,
                    force=force,
                    logger=logger,
                )
                return RefreshResult(
                    playlists=playlists,
                    applied=ok,
                    staged=not ok,
                    skipped_already_ran=False,
                    feedback_counts=feedback_counts,
                    message=apply_msg,
                )

            msg = (
                f"Mochy Desktop is running; staged {len(playlists)} playlist(s) safely. "
                "Run 'mochy-discover apply --restart' or close Mochy to apply automatically."
            )
            logger.info(msg)
            return RefreshResult(
                playlists=playlists,
                applied=False,
                staged=True,
                skipped_already_ran=False,
                feedback_counts=feedback_counts,
                message=msg,
            )
        except Exception as exc:
            logger.exception("Refresh failed: %s", exc)
            raise
        finally:
            store.close()


def _has_pending_staged_readonly(db_path: Path) -> bool | None:
    """Fast read-only check for pending staged playlists without triggering WAL/DDL setup."""
    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        row = conn.execute(
            "SELECT 1 FROM staged_playlists WHERE applied_at IS NULL LIMIT 1"
        ).fetchone()
        return row is not None
    except (sqlite3.Error, ValueError):
        return None
    finally:
        if conn is not None:
            conn.close()


def run_apply_staged(
    data_dir: Path,
    restart: bool = False,
    force: bool = False,
    if_staged_only: bool = False,
) -> tuple[bool, str]:
    """Apply pending staged playlists to Library.json, with <20ms fast exit for scheduled runs."""
    base_dir = Path(data_dir)
    db_path = base_dir / "state.db"

    if if_staged_only and not restart:
        if not db_path.exists():
            return (True, "No staged playlists pending.")
        ro_pending = _has_pending_staged_readonly(db_path)
        if ro_pending is False:
            return (True, "No staged playlists pending.")
        if ro_pending is True:
            cfg = load_config(base_dir)
            status = probe_mochy_status(
                cfg.mochy_library_path.parent, saved_exe=cfg.mochy_exe_path
            )
            if status.lock_held:
                return (True, "Mochy Desktop is running; staged playlists remain pending.")

    store = StateStore(db_path)
    try:
        if not store.has_pending_staged():
            return (True, "No staged playlists pending.")

        cfg = load_config(base_dir)
        mochy_dir = cfg.mochy_library_path.parent
        status = probe_mochy_status(mochy_dir, saved_exe=cfg.mochy_exe_path)

        if if_staged_only and not restart and status.lock_held:
            return (True, "Mochy Desktop is running; staged playlists remain pending.")

        if not restart and status.lock_held:
            return (
                False,
                "Mochy Desktop is currently running; close Mochy or pass --restart to apply staged playlists.",
            )

        _sync_discovered_exe(base_dir, cfg, status)

        playlists = store.load_staged_playlists()
        daily_count = _discover_daily_count(playlists)
        if daily_count < MIN_DISCOVER_DAILY_TRACKS:
            msg = (
                f"Refused to apply staged playlists: Discover Daily has {daily_count} track(s) "
                f"(< {MIN_DISCOVER_DAILY_TRACKS})."
            )
            with _run_logger(base_dir) as logger:
                logger.warning(msg)
            return (False, msg)

        if not cfg.mochy_library_path.exists():
            msg = f"Mochy Library.json not found at {cfg.mochy_library_path}."
            with _run_logger(base_dir) as logger:
                logger.error(msg)
            return (False, msg)

        with _run_logger(base_dir) as logger:
            return _apply_to_library(
                base_dir,
                cfg,
                store,
                playlists,
                restart=restart,
                force=force,
                logger=logger,
            )
    finally:
        store.close()


def _song_from_now_playing(track: dict[str, Any], library: LibraryData) -> SongItem:
    """Convert an MCP `now_playing['track']` payload into a SongItem, enriching from Library.json."""
    video_id = str(track.get("video_id") or "").strip()
    if video_id in library.songs:
        return library.songs[video_id].item

    channel_by_artist: dict[str, str] = {}
    for lib_song in library.songs.values():
        for ref in lib_song.item.artists:
            norm = normalize_artist_name(ref.name)
            if norm and ref.id and norm not in channel_by_artist:
                channel_by_artist[norm] = ref.id

    artists: list[ArtistRef] = []
    raw_artists = track.get("artists")
    if isinstance(raw_artists, list):
        for entry in raw_artists:
            if isinstance(entry, str) and entry.strip():
                name = entry.strip()
                artists.append(
                    ArtistRef(
                        name=name,
                        id=channel_by_artist.get(normalize_artist_name(name)),
                    )
                )
            elif isinstance(entry, dict):
                ref = ArtistRef.from_mochy_dict(entry)
                if ref.name:
                    if ref.id is None:
                        ref.id = channel_by_artist.get(normalize_artist_name(ref.name))
                    artists.append(ref)

    if not artists:
        subtitle = str(track.get("subtitle") or "").strip()
        if subtitle:
            artists.append(
                ArtistRef(
                    name=subtitle,
                    id=channel_by_artist.get(normalize_artist_name(subtitle)),
                )
            )

    raw_album = track.get("album")
    album: AlbumRef | None = None
    if isinstance(raw_album, dict):
        album = AlbumRef.from_mochy_dict(raw_album)
    elif isinstance(raw_album, str) and raw_album.strip():
        album = AlbumRef(name=raw_album.strip(), id=None)

    raw_dur = track.get("duration")
    try:
        duration = int(float(raw_dur)) if raw_dur is not None and float(raw_dur) > 0 else None
    except (TypeError, ValueError):
        duration = None

    return SongItem(
        id=video_id,
        title=str(track.get("title") or video_id),
        artists=artists,
        album=album,
        duration=duration,
        thumbnail="",
        explicit=False,
        music_video_type=None,
    )


def _fetch_all_queue_ids(mcp: MochyMcpClient) -> set[str]:
    """Fetch all queued video IDs from Mochy MCP via bounded pagination (limit=50)."""
    queue_ids: set[str] = set()
    offset = 0
    limit = 50
    while True:
        page = mcp.queue_list(offset=offset, limit=limit)
        items = page.get("items") or []
        for item in items:
            if isinstance(item, dict):
                vid = item.get("video_id") or item.get("id")
                if isinstance(vid, str) and vid.strip():
                    queue_ids.add(vid.strip())
        total = int(page.get("total") or 0)
        if not items or offset + len(items) >= total:
            break
        offset += len(items)
    return queue_ids


async def run_smart_radio(
    data_dir: Path,
    seed_query: str | None = None,
    count: int = 15,
    position: Literal["next", "end"] = "next",
) -> tuple[list[RankedTrack], str]:
    """Generate and push an on-demand Smart Radio queue to Mochy Desktop via MCP."""
    if count <= 0:
        raise ValueError("count must be positive")
    if position not in ("next", "end"):
        raise ValueError(f"Invalid queue position: {position!r}")
    if seed_query is not None and not seed_query.strip():
        raise ValueError("Seed query must not be empty.")

    base_dir = Path(data_dir)
    cfg = load_config(base_dir)
    if not cfg.mochy_library_path.exists():
        raise FileNotFoundError(f"Mochy Library.json not found at {cfg.mochy_library_path}")
    library = load_library(cfg.mochy_library_path)

    mcp = MochyMcpClient()
    np_track: dict[str, Any] | None = None
    if seed_query is None:
        np_state = mcp.now_playing()
        raw_track = np_state.get("track") if isinstance(np_state, dict) else None
        vid = str(raw_track.get("video_id") or "").strip() if isinstance(raw_track, dict) else ""
        if not vid:
            raise RuntimeError(
                "No track is currently playing in Mochy (now_playing is idle). "
                "Start playing a track or pass --seed '<song or artist>'."
            )
        np_track = raw_track

    existing_queue_ids = _fetch_all_queue_ids(mcp)

    with _run_logger(base_dir) as logger:
        store = StateStore(base_dir / "state.db")
        try:
            now_ms = int(time.time() * 1000)
            rng = random.Random()

            deezer = DeezerClient(store)
            innertube = InnerTubeClient(store)
            itunes = ITunesClient(store)
            try:
                if seed_query is not None:
                    cleaned_seed = seed_query.strip()
                    search_hits = await innertube.search_songs(cleaned_seed, limit=5)
                    if not search_hits:
                        raise RuntimeError(
                            f"No matching YouTube Music track found for seed {cleaned_seed!r}."
                        )
                    seed_song = search_hits[0]
                else:
                    assert np_track is not None
                    seed_song = _song_from_now_playing(np_track, library)

                taste = await build_taste_profile(library, cfg, deezer, innertube, now_ms)
                candidates = await retrieve_radio_candidates(
                    seed_song, taste, cfg, deezer, innertube, store, now_ms
                )
                ranked = rank_candidates(candidates, taste, store, cfg, now_ms, rng)
                verify_report = await verify_ranked_tracks(
                    ranked, taste, cfg, deezer, itunes, target_unheard_count=count + 10
                )
                logger.info(
                    "Smart Radio human verification: kept=%d unheard=%d dropped=%s circuit_broken=%s",
                    len(verify_report.verified),
                    verify_report.verified_unheard_count,
                    verify_report.dropped_counts,
                    verify_report.itunes_circuit_broken,
                )
                radio_tracks = assemble_smart_radio(
                    verify_report.verified,
                    seed_song,
                    taste,
                    library,
                    cfg,
                    existing_queue_ids,
                    count=count,
                )
            finally:
                await _close_client(deezer)
                await _close_client(innertube)
                await _close_client(itunes)

            if not radio_tracks:
                msg = f"No Smart Radio tracks could be generated from seed '{seed_song.title}'."
                logger.warning(msg)
                return ([], msg)

            mcp.queue_add_batch([t.song.id for t in radio_tracks], position=position)
            new_radio = [t for t in radio_tracks if not t.is_familiar]
            if new_radio:
                store.record_recommendations("smart-radio", new_radio, now_ms)

            msg = (
                f"Queued {len(radio_tracks)} Smart Radio track(s) ({position}) "
                f"seeded from '{seed_song.title}'."
            )
            logger.info(msg)
            return (radio_tracks, msg)
        except Exception as exc:
            logger.exception("Smart Radio failed: %s", exc)
            raise
        finally:
            store.close()


def _resolve_playlist_target(target: str) -> str:
    """Resolve user-friendly target alias (`daily`, `mix1..3`, or full ID) to managed ID."""
    key = " ".join(target.strip().lower().split())
    if key in _PLAYLIST_TARGET_MAP:
        return _PLAYLIST_TARGET_MAP[key]
    raise ValueError(
        f"Unknown playlist target {target!r}. Expected one of: daily, mix1, mix2, mix3."
    )


def _playlist_from_library(library: LibraryData, playlist_id: str) -> ManagedPlaylist | None:
    """Reconstruct a ManagedPlaylist from Library.json's managed LocalPlaylist entry."""
    local_pl = next((pl for pl in library.playlists if pl.id == playlist_id), None)
    if local_pl is None:
        return None

    tracks: list[RankedTrack] = []
    for sid in local_pl.song_ids:
        lib_song = library.songs.get(sid)
        song = (
            lib_song.item
            if lib_song is not None
            else SongItem(
                id=sid,
                title=sid,
                artists=[],
                album=None,
                duration=None,
                thumbnail="",
                explicit=False,
                music_video_type=None,
            )
        )
        tracks.append(
            RankedTrack(
                song=song,
                score=0.0,
                arm_id="library",
                layer="library",
                cluster_id="library",
                reason="loaded from Library.json",
                bpm=None,
                is_familiar=False,
            )
        )

    return ManagedPlaylist(
        id=local_pl.id,
        name=local_pl.name,
        description=local_pl.description or "",
        cover=local_pl.cover or "bl",
        tracks=tracks,
        generated_at_ms=local_pl.created_at,
    )


def load_active_playlists(
    data_dir: Path,
    cfg: AppConfig,
    *,
    staged_playlists: list[ManagedPlaylist] | None = None,
    library: LibraryData | None = None,
) -> list[ManagedPlaylist]:
    """Return active staged playlists, or fall back to Library.json when none are staged."""
    base_dir = Path(data_dir)
    staged_list = (
        list(staged_playlists)
        if staged_playlists is not None
        else read_state_snapshot(
            base_dir / "state.db", cfg.novelty_window_days
        ).staged_playlists
    )
    if staged_list:
        return staged_list

    if library is not None or cfg.mochy_library_path.exists():
        lib_data = library if library is not None else load_library(cfg.mochy_library_path)
        loaded: list[ManagedPlaylist] = []
        for pid in MANAGED_PLAYLIST_IDS:
            lib_pl = _playlist_from_library(lib_data, pid)
            if lib_pl is not None:
                loaded.append(lib_pl)
        return loaded
    return []


def run_play_playlist(
    data_dir: Path,
    target: str,
    replace: bool = False,
) -> tuple[ManagedPlaylist, str]:
    """Push a managed playlist (preferring staged_playlists, falling back to Library.json) via MCP."""
    playlist_id = _resolve_playlist_target(target)
    base_dir = Path(data_dir)
    cfg = load_config(base_dir)

    snapshot = read_state_snapshot(base_dir / "state.db", cfg.novelty_window_days)
    staged = snapshot.staged_playlists
    selected: ManagedPlaylist | None = next(
        (pl for pl in staged if pl.id == playlist_id), None
    )
    if selected is None:
        if not cfg.mochy_library_path.exists():
            if not staged:
                raise FileNotFoundError(
                    f"No staged playlists found and Mochy Library.json does not exist at {cfg.mochy_library_path}."
                )
            raise ValueError(
                f"Playlist {playlist_id!r} was not found. Run 'mochy-discover refresh' first."
            )
        library = load_library(cfg.mochy_library_path)
        selected = _playlist_from_library(library, playlist_id)

    if selected is None:
        raise ValueError(
            f"Playlist {playlist_id!r} was not found. Run 'mochy-discover refresh' first."
        )
    if not selected.tracks:
        raise RuntimeError(f"Playlist '{selected.name}' contains no tracks to play.")

    mcp = MochyMcpClient()
    video_ids = [track.song.id for track in selected.tracks]
    mcp.play_tracks(video_ids, replace=replace)

    if replace:
        msg = f"Started '{selected.name}' ({len(video_ids)} tracks, replaced queue)."
    else:
        msg = f"Queued '{selected.name}' next ({len(video_ids)} tracks)."
    return (selected, msg)
