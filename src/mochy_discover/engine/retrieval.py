"""Stage 2: 3-layer multi-source retrieval (2-hop Same-Ecosystem, Bridge Genres, Fresh Releases)."""

from __future__ import annotations

import asyncio
import math
import random
from datetime import date, datetime, timezone
from typing import Any, TypeVar

from mochy_discover.clients.deezer import DeezerClient
from mochy_discover.clients.innertube import InnerTubeClient
from mochy_discover.config import DEFAULT_BRIDGE_GENRES, AppConfig
from mochy_discover.db import StateStore
from mochy_discover.engine.bandit import sample_arm
from mochy_discover.engine.matcher import canonical_track_key, is_junk_track, resolve_to_ytm
from mochy_discover.engine.taste import (
    TasteProfile,
    detect_script_language,
    normalize_artist_name,
)
from mochy_discover.mochy_io import LibraryData
from mochy_discover.models import CandidateTrack, SongItem, TasteCluster

T = TypeVar("T")

FRESH_RELEASE_MAX_DAYS = 180
MAX_SEEDS_PER_CLUSTER = 3
MAX_1HOP_ARTISTS_PER_SEED = 3
MAX_2HOP_BRANCHES_PER_SEED = 1
MAX_2HOP_ARTISTS_PER_BRANCH = 2
MAX_RADIO_TRACKS_PER_SEED = 10
MAX_PLAYLISTS_PER_BRIDGE = 2
MAX_FRESH_ALBUMS_PER_ARTIST = 2
RESOLVE_CONCURRENCY = 6


def weighted_sample(items: list[tuple[T, float]], k: int, rng: random.Random) -> list[T]:
    """Perform Efraimidis-Spirakis weighted random sampling without replacement."""
    if k <= 0 or not items:
        return []

    keyed: list[tuple[float, int, T]] = []
    for idx, (item, raw_weight) in enumerate(items):
        weight = float(raw_weight)
        if not math.isfinite(weight) or weight <= 0.0:
            continue
        # 1.0 - rng.random() lies strictly in (0.0, 1.0], avoiding log(0).
        u = 1.0 - rng.random()
        key = math.log(u) / weight
        keyed.append((key, -idx, item))

    keyed.sort(reverse=True)
    return [item for _, _, item in keyed[:k]]


def _bridge_arm_id(cluster_id: str, genre: str) -> str:
    slug = "_".join(genre.strip().lower().split())
    return f"{cluster_id}:bridge:{slug}"


def _parse_iso_date(raw: str | None) -> date | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if len(cleaned) < 10 or cleaned.startswith("0000"):
        return None
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError:
        return None


def _is_fresh_release(
    release_date: str | None, release_year: int | None, now_date: date
) -> bool:
    parsed = _parse_iso_date(release_date)
    if parsed is not None:
        age_days = (now_date - parsed).days
        return -7 <= age_days <= FRESH_RELEASE_MAX_DAYS
    if release_year is not None and 1900 <= release_year <= 2100:
        if release_year == now_date.year:
            return True
        if now_date.month <= 6 and release_year == now_date.year - 1:
            return True
    return False


def _blocked_artists(taste: TasteProfile, cfg: AppConfig) -> set[str]:
    blocked = set(taste.hard_ban_artists)
    for name in cfg.blocked_artists:
        norm = normalize_artist_name(name)
        if norm:
            blocked.add(norm)
    return blocked


def _artist_banned(artist_names: list[str], blocked: set[str]) -> bool:
    for name in artist_names:
        norm = normalize_artist_name(name)
        if norm and norm in blocked:
            return True
    return False


def _artist_channel_map(library: LibraryData) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for song in library.songs.values():
        for ref in song.item.artists:
            norm = normalize_artist_name(ref.name)
            if not norm or not ref.id:
                continue
            existing = mapping.get(norm)
            if existing is None or (not existing.startswith("UC") and ref.id.startswith("UC")):
                mapping[norm] = ref.id
    return mapping


def _cluster_seed_song_weight(
    song_id: str, taste: TasteProfile, library: LibraryData
) -> float:
    base = max(0.05, float(taste.song_scores.get(song_id, 0.5)))
    lib_song = library.songs.get(song_id)
    if lib_song and lib_song.item.duration and lib_song.item.duration > 0 and lib_song.play_count > 0:
        avg_ratio = lib_song.listened_ms / (lib_song.play_count * lib_song.item.duration * 1000.0)
        if avg_ratio >= 0.75:
            base *= 1.25
    return base


def _song_seed_label(song_id: str, cluster: TasteCluster, library: LibraryData) -> str:
    lib_song = library.songs.get(song_id)
    if lib_song is not None:
        title = lib_song.item.title
        lead_artist = lib_song.item.artists[0].name if lib_song.item.artists else ""
        if lead_artist:
            return f"{title} — {lead_artist}"
        return title
    return cluster.artist_names[0] if cluster.artist_names else song_id


def _deezer_track_to_candidate(
    raw: dict[str, Any],
    *,
    layer: str,
    arm_id: str,
    seed_label: str,
    cluster_id: str,
    blocked: set[str],
    fallback_artist: str = "",
    album_name: str | None = None,
    release_date: str | None = None,
    seed_song_title: str | None = None,
) -> CandidateTrack | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or raw.get("title_short") or "").strip()
    if not title:
        return None

    artist_obj = raw.get("artist")
    lead_artist = ""
    if isinstance(artist_obj, dict):
        lead_artist = str(artist_obj.get("name") or "").strip()
    if not lead_artist:
        lead_artist = fallback_artist.strip()
    if not lead_artist:
        return None

    artists: list[str] = [lead_artist]
    for contrib in raw.get("contributors") or []:
        if isinstance(contrib, dict):
            cname = str(contrib.get("name") or "").strip()
            if cname and cname not in artists:
                artists.append(cname)

    if _artist_banned(artists, blocked):
        return None

    raw_tid = raw.get("id")
    try:
        dz_tid = int(raw_tid) if raw_tid is not None else None
    except (TypeError, ValueError):
        dz_tid = None

    raw_dur = raw.get("duration")
    try:
        dur_secs = int(raw_dur) if raw_dur is not None and int(raw_dur) > 0 else None
    except (TypeError, ValueError):
        dur_secs = None

    raw_rank = raw.get("rank")
    try:
        dz_rank = int(raw_rank) if raw_rank is not None and int(raw_rank) > 0 else None
    except (TypeError, ValueError):
        dz_rank = None

    raw_bpm = raw.get("bpm")
    try:
        bpm = float(raw_bpm) if raw_bpm is not None and float(raw_bpm) > 0.0 else None
    except (TypeError, ValueError):
        bpm = None

    rel_date_str = str(raw.get("release_date") or release_date or "").strip() or None
    parsed_date = _parse_iso_date(rel_date_str)
    rel_year = parsed_date.year if parsed_date is not None else None
    if parsed_date is None:
        rel_date_str = None

    alb_title = album_name
    if alb_title is None and isinstance(raw.get("album"), dict):
        alb_title = str(raw["album"].get("title") or "").strip() or None

    return CandidateTrack(
        source="deezer",
        layer=layer,
        arm_id=arm_id,
        seed_label=seed_label,
        title=title,
        artist=lead_artist,
        artists=artists,
        album=alb_title,
        duration_secs=dur_secs,
        video_id=None,
        song_item=None,
        deezer_track_id=dz_tid,
        deezer_rank=dz_rank,
        bpm=bpm,
        release_year=rel_year,
        release_date=rel_date_str,
        cluster_id=cluster_id,
        seed_song_title=seed_song_title,
    )


def _ytm_song_to_candidate(
    song: SongItem,
    *,
    layer: str,
    arm_id: str,
    seed_label: str,
    cluster_id: str,
    blocked: set[str],
    album_name: str | None = None,
    release_year: int | None = None,
    seed_song_title: str | None = None,
) -> CandidateTrack | None:
    if not song.id or not song.title:
        return None
    artists = [ref.name.strip() for ref in song.artists if ref.name and ref.name.strip()]
    if _artist_banned(artists, blocked):
        return None
    lead_artist = artists[0] if artists else ""
    return CandidateTrack(
        source="ytm",
        layer=layer,
        arm_id=arm_id,
        seed_label=seed_label,
        title=song.title,
        artist=lead_artist,
        artists=artists,
        album=album_name or (song.album.name if song.album else None),
        duration_secs=song.duration,
        video_id=song.id,
        song_item=song,
        release_year=release_year,
        cluster_id=cluster_id,
        seed_song_title=seed_song_title,
    )


def _slice_artist_tracks(tracks: list[T], is_brand_new: bool, max_deep: int = 8) -> list[T]:
    """Select deep cuts (#3..#15) for known artists, plus #1..#2 for brand-new artists."""
    deep_cuts = tracks[2 : 2 + max_deep]
    if is_brand_new:
        return [*deep_cuts, *tracks[:2]]
    return deep_cuts


def _prioritize_unheard(
    songs: list[SongItem],
    heard_ids: set[str],
    skip_ids: set[str],
    limit: int = 20,
) -> list[SongItem]:
    unheard = [s for s in songs if s.id not in heard_ids and s.id not in skip_ids]
    familiar = [s for s in songs if s.id in heard_ids and s.id not in skip_ids]
    return [*unheard, *familiar][:limit]


async def _safe_call(coro: Any, fallback: Any) -> Any:
    try:
        return await coro
    except Exception:
        return fallback


def _dedup_key_for_resolution(cand: CandidateTrack) -> str:
    if cand.deezer_track_id is not None:
        return f"dz:{cand.deezer_track_id}"
    return f"tk:{canonical_track_key(cand.title, cand.artist)}"


async def _resolve_and_enrich_candidates(
    raw_candidates: list[CandidateTrack],
    taste: TasteProfile,
    deezer: DeezerClient,
    innertube: InnerTubeClient,
    store: StateStore,
    cfg: AppConfig,
    now_ms: int,
) -> list[CandidateTrack]:
    """Resolve Deezer candidates to YTM SongItems, filter junk, and enrich Deezer metadata."""
    sem = asyncio.Semaphore(RESOLVE_CONCURRENCY)

    ytm_direct: list[CandidateTrack] = []
    deezer_groups: dict[str, list[CandidateTrack]] = {}
    for cand in raw_candidates:
        if cand.song_item is not None:
            if cand.song_item.id not in taste.hard_skip_song_ids:
                ytm_direct.append(cand)
        else:
            key = _dedup_key_for_resolution(cand)
            deezer_groups.setdefault(key, []).append(cand)

    async def _check_ytm(cand: CandidateTrack) -> CandidateTrack | None:
        resolved = await _safe_call(
            resolve_to_ytm(cand, innertube, store, cfg, now_ms), None
        )
        if resolved is None:
            return None
        cand.video_id = resolved.id
        cand.song_item = resolved
        return cand

    async def _resolve_deezer_group(group: list[CandidateTrack]) -> list[CandidateTrack]:
        rep = group[0]
        async with sem:
            resolved = await _safe_call(
                resolve_to_ytm(rep, innertube, store, cfg, now_ms), None
            )
            if resolved is None or resolved.id in taste.hard_skip_song_ids:
                return []

            tid = next((c.deezer_track_id for c in group if c.deezer_track_id is not None), None)
            needs_enrich = tid is not None and any(
                c.bpm is None or c.release_date is None or c.deezer_rank is None
                for c in group
            )
            details: dict[str, Any] | None = None
            if needs_enrich and tid is not None:
                details = await _safe_call(deezer.track_details(tid), None)

        bpm = next((c.bpm for c in group if c.bpm is not None), None)
        dz_rank = next((c.deezer_rank for c in group if c.deezer_rank is not None), None)
        rel_date = next((c.release_date for c in group if c.release_date is not None), None)
        rel_year = next((c.release_year for c in group if c.release_year is not None), None)

        if isinstance(details, dict):
            raw_bpm = details.get("bpm")
            try:
                if bpm is None and raw_bpm is not None and float(raw_bpm) > 0.0:
                    bpm = float(raw_bpm)
            except (TypeError, ValueError):
                pass
            raw_rank = details.get("rank")
            try:
                if dz_rank is None and raw_rank is not None and int(raw_rank) > 0:
                    dz_rank = int(raw_rank)
            except (TypeError, ValueError):
                pass
            parsed = _parse_iso_date(details.get("release_date"))
            if parsed is not None:
                rel_date = parsed.isoformat()
                rel_year = parsed.year

        out: list[CandidateTrack] = []
        for cand in group:
            cand.video_id = resolved.id
            cand.song_item = resolved
            if bpm is not None:
                cand.bpm = bpm
            if dz_rank is not None:
                cand.deezer_rank = dz_rank
            if rel_date is not None:
                cand.release_date = rel_date
            if rel_year is not None:
                cand.release_year = rel_year
            out.append(cand)
        return out

    ytm_tasks = [_check_ytm(c) for c in ytm_direct]
    dz_tasks = [_resolve_deezer_group(grp) for grp in deezer_groups.values()]
    ytm_results, dz_results = await asyncio.gather(
        asyncio.gather(*ytm_tasks),
        asyncio.gather(*dz_tasks),
    )

    resolved_all: list[CandidateTrack] = [c for c in ytm_results if c is not None]
    for grp_res in dz_results:
        resolved_all.extend(grp_res)
    return resolved_all


async def _retrieve_cluster_candidates(
    cluster: TasteCluster,
    taste: TasteProfile,
    library: LibraryData,
    cfg: AppConfig,
    deezer: DeezerClient,
    innertube: InnerTubeClient,
    store: StateStore,
    now_date: date,
    rng: random.Random,
    channel_map: dict[str, str],
    blocked: set[str],
) -> list[CandidateTrack]:
    """Retrieve Layer A (Same-Eco), Layer B (Bridge Genres), and Layer C (Fresh) for a cluster."""
    candidates: list[CandidateTrack] = []

    weighted_artists: list[tuple[str, float]] = []
    for name in cluster.artist_names:
        norm = normalize_artist_name(name)
        if norm and norm not in blocked:
            weighted_artists.append((name, max(0.05, float(taste.artist_scores.get(norm, 1.0)))))
    seed_artists = weighted_sample(weighted_artists, MAX_SEEDS_PER_CLUSTER, rng)
    if not seed_artists and cluster.artist_names:
        seed_artists = [a for a in cluster.artist_names if normalize_artist_name(a) not in blocked][
            :MAX_SEEDS_PER_CLUSTER
        ]

    weighted_songs: list[tuple[str, float]] = [
        (sid, _cluster_seed_song_weight(sid, taste, library))
        for sid in cluster.top_song_ids
        if sid not in taste.hard_skip_song_ids
    ]
    seed_songs = weighted_sample(weighted_songs, MAX_SEEDS_PER_CLUSTER, rng)

    run_same_eco = float(cfg.layer_weights.get("same_eco", 0.0)) > 0.0
    run_bridge = float(cfg.layer_weights.get("bridge", 0.0)) > 0.0
    run_fresh = float(cfg.layer_weights.get("fresh", 0.0)) > 0.0

    # Build canonical heard/skipped keys once so fresh-release filtering skips already-known tracks.
    excluded_fresh_keys: set[str] = set()
    for sid, lib_song in library.songs.items():
        if sid in taste.heard_song_ids or sid in taste.hard_skip_song_ids:
            lead = lib_song.item.artists[0].name if lib_song.item.artists else ""
            excluded_fresh_keys.add(canonical_track_key(lib_song.item.title, lead))

    # Track discovered 1-hop artists & YTM albums to reuse in Layer C without duplicate API calls.
    dz_artist_seeds: dict[int, str] = {}
    dz_1hop_artists: dict[int, str] = {}
    ytm_artist_albums: list[tuple[str, dict[str, Any]]] = []

    async def _dz_seed_expansion(seed_name: str) -> None:
        dz_artist = await _safe_call(deezer.search_artist(seed_name), None)
        if not isinstance(dz_artist, dict) or dz_artist.get("id") is None:
            return
        try:
            dz_id = int(dz_artist["id"])
        except (TypeError, ValueError):
            return
        dz_artist_seeds[dz_id] = seed_name

        if not run_same_eco:
            return

        related, radio = await asyncio.gather(
            _safe_call(deezer.artist_related(dz_id, limit=15), []),
            _safe_call(deezer.artist_radio(dz_id, limit=25), []),
        )
        arm_id = f"{cluster.id}:2hop_deezer"

        radio_picked = 0
        for raw in radio:
            cand = _deezer_track_to_candidate(
                raw,
                layer="same_eco",
                arm_id=arm_id,
                seed_label=seed_name,
                cluster_id=cluster.id,
                blocked=blocked,
            )
            if cand is not None:
                candidates.append(cand)
                radio_picked += 1
                if radio_picked >= MAX_RADIO_TRACKS_PER_SEED:
                    break

        clean_related: list[tuple[int, str, bool]] = []
        for item in related:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            rname = str(item.get("name") or "").strip()
            norm_r = normalize_artist_name(rname)
            if not rname or norm_r in blocked:
                continue
            try:
                rid = int(item["id"])
            except (TypeError, ValueError):
                continue
            is_top15 = norm_r in taste.top_artist_names
            clean_related.append((rid, rname, is_top15))

        # Prioritize artists outside the user's top 15 heavily-played artists.
        clean_related.sort(key=lambda row: (row[2],))
        chosen_1hop = clean_related[:MAX_1HOP_ARTISTS_PER_SEED]
        for rid, rname, _ in chosen_1hop:
            dz_1hop_artists.setdefault(rid, rname)

        async def _fetch_1hop_top_and_2hop(rid: int, rname: str, expand_2hop: bool) -> None:
            top_tracks = await _safe_call(deezer.artist_top(rid, limit=15), [])
            is_brand_new = normalize_artist_name(rname) not in taste.artist_scores
            for raw in _slice_artist_tracks(top_tracks, is_brand_new=is_brand_new):
                cand = _deezer_track_to_candidate(
                    raw,
                    layer="same_eco",
                    arm_id=arm_id,
                    seed_label=seed_name,
                    cluster_id=cluster.id,
                    blocked=blocked,
                    fallback_artist=rname,
                )
                if cand is not None:
                    candidates.append(cand)

            if not expand_2hop:
                return
            rel2 = await _safe_call(deezer.artist_related(rid, limit=10), [])
            seen_ids = {dz_id, *{x[0] for x in chosen_1hop}}
            hop2_picks: list[tuple[int, str]] = []
            for item2 in rel2:
                if not isinstance(item2, dict) or item2.get("id") is None:
                    continue
                rname2 = str(item2.get("name") or "").strip()
                norm2 = normalize_artist_name(rname2)
                if not rname2 or norm2 in blocked or norm2 in taste.top_artist_names:
                    continue
                try:
                    rid2 = int(item2["id"])
                except (TypeError, ValueError):
                    continue
                if rid2 in seen_ids:
                    continue
                seen_ids.add(rid2)
                hop2_picks.append((rid2, rname2))
                if len(hop2_picks) >= MAX_2HOP_ARTISTS_PER_BRANCH:
                    break

            for rid2, rname2 in hop2_picks:
                top2 = await _safe_call(deezer.artist_top(rid2, limit=15), [])
                brand_new2 = normalize_artist_name(rname2) not in taste.artist_scores
                for raw2 in _slice_artist_tracks(top2, is_brand_new=brand_new2, max_deep=4):
                    cand2 = _deezer_track_to_candidate(
                        raw2,
                        layer="same_eco",
                        arm_id=arm_id,
                        seed_label=seed_name,
                        cluster_id=cluster.id,
                        blocked=blocked,
                        fallback_artist=rname2,
                    )
                    if cand2 is not None:
                        candidates.append(cand2)

        await asyncio.gather(
            *[
                _fetch_1hop_top_and_2hop(rid, rname, idx < MAX_2HOP_BRANCHES_PER_SEED)
                for idx, (rid, rname, _) in enumerate(chosen_1hop)
            ]
        )

    async def _ytm_seed_song_expansion(song_id: str) -> None:
        if not run_same_eco:
            return
        radio_songs, related_bid = await _safe_call(innertube.watch_next(song_id), ([], None))
        seed_label = _song_seed_label(song_id, cluster, library)
        lib_song = library.songs.get(song_id)
        seed_song_title = lib_song.item.title if lib_song is not None else None
        arm_id = f"{cluster.id}:2hop_ytm"
        for s in _prioritize_unheard(radio_songs, taste.heard_song_ids, taste.hard_skip_song_ids):
            if s.id == song_id:
                continue
            cand = _ytm_song_to_candidate(
                s,
                layer="same_eco",
                arm_id=arm_id,
                seed_label=seed_label,
                cluster_id=cluster.id,
                blocked=blocked,
                seed_song_title=seed_song_title,
            )
            if cand is not None:
                candidates.append(cand)

        if related_bid:
            rel_songs = await _safe_call(innertube.related_songs(related_bid), [])
            for s in _prioritize_unheard(rel_songs, taste.heard_song_ids, taste.hard_skip_song_ids):
                if s.id == song_id:
                    continue
                cand = _ytm_song_to_candidate(
                    s,
                    layer="same_eco",
                    arm_id=arm_id,
                    seed_label=seed_label,
                    cluster_id=cluster.id,
                    blocked=blocked,
                    seed_song_title=seed_song_title,
                )
                if cand is not None:
                    candidates.append(cand)

    async def _ytm_seed_artist_expansion(seed_name: str, channel_id: str) -> None:
        page = await _safe_call(innertube.artist_page(channel_id), {})
        if not isinstance(page, dict):
            return
        for alb in page.get("albums") or []:
            if isinstance(alb, dict):
                ytm_artist_albums.append((seed_name, alb))

        if not run_same_eco:
            return
        arm_id = f"{cluster.id}:2hop_ytm"
        sim_artists = []
        for sim in page.get("similar_artists") or []:
            sname = str(getattr(sim, "name", "") or "").strip()
            sid = getattr(sim, "id", None)
            norm_s = normalize_artist_name(sname)
            if not sname or not sid or norm_s in blocked:
                continue
            sim_artists.append((sid, sname, norm_s in taste.top_artist_names))
        sim_artists.sort(key=lambda row: (row[2],))
        chosen_sims = sim_artists[:MAX_1HOP_ARTISTS_PER_SEED]

        async def _fetch_sim(sim_id: str, sim_name: str, expand_hop2: bool) -> None:
            sim_page = await _safe_call(innertube.artist_page(sim_id), {})
            if not isinstance(sim_page, dict):
                return
            for alb in sim_page.get("albums") or []:
                if isinstance(alb, dict):
                    ytm_artist_albums.append((sim_name, alb))
            is_brand_new = normalize_artist_name(sim_name) not in taste.artist_scores
            songs = _slice_artist_tracks(list(sim_page.get("songs") or []), is_brand_new=is_brand_new)
            for s in songs:
                cand = _ytm_song_to_candidate(
                    s,
                    layer="same_eco",
                    arm_id=arm_id,
                    seed_label=seed_name,
                    cluster_id=cluster.id,
                    blocked=blocked,
                )
                if cand is not None:
                    candidates.append(cand)

            if not expand_hop2:
                return
            hop2_list = []
            for sim2 in sim_page.get("similar_artists") or []:
                s2name = str(getattr(sim2, "name", "") or "").strip()
                s2id = getattr(sim2, "id", None)
                norm2 = normalize_artist_name(s2name)
                if not s2name or not s2id or s2id == channel_id or norm2 in blocked or norm2 in taste.top_artist_names:
                    continue
                hop2_list.append((s2id, s2name))
                if len(hop2_list) >= MAX_2HOP_ARTISTS_PER_BRANCH:
                    break
            for s2id, s2name in hop2_list:
                page2 = await _safe_call(innertube.artist_page(s2id), {})
                if not isinstance(page2, dict):
                    continue
                brand_new2 = normalize_artist_name(s2name) not in taste.artist_scores
                for s in _slice_artist_tracks(list(page2.get("songs") or []), is_brand_new=brand_new2):
                    cand = _ytm_song_to_candidate(
                        s,
                        layer="same_eco",
                        arm_id=arm_id,
                        seed_label=seed_name,
                        cluster_id=cluster.id,
                        blocked=blocked,
                    )
                    if cand is not None:
                        candidates.append(cand)

        await asyncio.gather(
            *[
                _fetch_sim(sid, sname, idx < MAX_2HOP_BRANCHES_PER_SEED)
                for idx, (sid, sname, _) in enumerate(chosen_sims)
            ]
        )

    async def _run_layer_b_bridges() -> None:
        if not run_bridge or not cluster.bridge_genres:
            return
        scored_bridges = [
            (sample_arm(store, _bridge_arm_id(cluster.id, g), rng), -idx, g)
            for idx, g in enumerate(cluster.bridge_genres)
        ]
        scored_bridges.sort(reverse=True)
        selected_genres = [g for _, _, g in scored_bridges[:2]]

        async def _fetch_bridge(genre: str) -> None:
            arm_id = _bridge_arm_id(cluster.id, genre)
            songs_found, playlists_found = await asyncio.gather(
                _safe_call(innertube.search_songs(genre, limit=15, is_genre=True), []),
                _safe_call(innertube.search_playlists(genre, limit=MAX_PLAYLISTS_PER_BRIDGE), []),
            )
            for s in songs_found:
                cand = _ytm_song_to_candidate(
                    s,
                    layer="bridge",
                    arm_id=arm_id,
                    seed_label=genre,
                    cluster_id=cluster.id,
                    blocked=blocked,
                )
                if cand is not None:
                    candidates.append(cand)

            pl_tasks = [
                _safe_call(innertube.playlist_songs(str(pl["id"]), limit=20), [])
                for pl in playlists_found[:MAX_PLAYLISTS_PER_BRIDGE]
                if isinstance(pl, dict) and pl.get("id")
            ]
            if pl_tasks:
                pl_song_lists = await asyncio.gather(*pl_tasks)
                for song_list in pl_song_lists:
                    for s in _prioritize_unheard(
                        song_list, taste.heard_song_ids, taste.hard_skip_song_ids, limit=12
                    ):
                        cand = _ytm_song_to_candidate(
                            s,
                            layer="bridge",
                            arm_id=arm_id,
                            seed_label=genre,
                            cluster_id=cluster.id,
                            blocked=blocked,
                        )
                        if cand is not None:
                            candidates.append(cand)

        await asyncio.gather(*[_fetch_bridge(g) for g in selected_genres])

    # Build mapping of seed artist -> YTM channel_id using library + cluster.artist_ids fallback.
    ytm_seed_pairs: list[tuple[str, str]] = []
    seen_cids: set[str] = set()
    for idx, sname in enumerate(seed_artists):
        norm = normalize_artist_name(sname)
        cid = channel_map.get(norm)
        if cid is None and len(cluster.artist_names) == len(cluster.artist_ids):
            try:
                orig_idx = cluster.artist_names.index(sname)
                cid = cluster.artist_ids[orig_idx]
            except ValueError:
                cid = None
        if cid and cid not in seen_cids:
            seen_cids.add(cid)
            ytm_seed_pairs.append((sname, cid))
    if not ytm_seed_pairs and cluster.artist_ids:
        fallback_name = seed_artists[0] if seed_artists else cluster.name
        for cid in cluster.artist_ids[:MAX_SEEDS_PER_CLUSTER]:
            if cid and cid not in seen_cids:
                seen_cids.add(cid)
                ytm_seed_pairs.append((fallback_name, cid))

    # Run Layer A (Deezer + YTM) and Layer B concurrently.
    layer_ab_tasks: list[Any] = [
        *[_dz_seed_expansion(sname) for sname in seed_artists],
        *[_ytm_seed_song_expansion(sid) for sid in seed_songs],
        *[_ytm_seed_artist_expansion(sname, cid) for sname, cid in ytm_seed_pairs],
        _run_layer_b_bridges(),
    ]
    await asyncio.gather(*layer_ab_tasks)

    # Layer C: Fresh Releases <= 180d from top artists + 1-hop related artists.
    if run_fresh:
        fresh_arm = f"{cluster.id}:fresh_releases"

        async def _dz_fresh_for_artist(dz_id: int, artist_name: str) -> None:
            albums = await _safe_call(deezer.artist_albums(dz_id, limit=10), [])
            recent_albums = [
                alb
                for alb in albums
                if isinstance(alb, dict)
                and alb.get("id") is not None
                and _is_fresh_release(alb.get("release_date"), None, now_date)
            ][:MAX_FRESH_ALBUMS_PER_ARTIST]

            for alb in recent_albums:
                try:
                    alb_id = int(alb["id"])
                except (TypeError, ValueError):
                    continue
                det = await _safe_call(deezer.album_details(alb_id), None)
                if not isinstance(det, dict):
                    continue
                rel_date = str(det.get("release_date") or alb.get("release_date") or "").strip() or None
                alb_title = str(det.get("title") or alb.get("title") or "").strip() or None
                tracks_obj = det.get("tracks")
                raw_tracks = (
                    tracks_obj.get("data")
                    if isinstance(tracks_obj, dict)
                    else (tracks_obj if isinstance(tracks_obj, list) else [])
                )
                picked = 0
                for raw_tr in raw_tracks or []:
                    cand = _deezer_track_to_candidate(
                        raw_tr,
                        layer="fresh",
                        arm_id=fresh_arm,
                        seed_label=artist_name,
                        cluster_id=cluster.id,
                        blocked=blocked,
                        fallback_artist=artist_name,
                        album_name=alb_title,
                        release_date=rel_date,
                    )
                    if cand is None:
                        continue
                    if canonical_track_key(cand.title, cand.artist) in excluded_fresh_keys:
                        continue
                    if is_junk_track(
                        cand.title,
                        None,
                        cfg.exclude_keywords,
                        seed_title=cand.seed_song_title,
                    ):
                        continue
                    candidates.append(cand)
                    picked += 1
                    if picked >= 2:
                        break

        async def _ytm_fresh_for_album(artist_name: str, alb: dict[str, Any]) -> None:
            pl_id = alb.get("playlist_id")
            if not pl_id:
                return
            songs = await _safe_call(innertube.playlist_songs(str(pl_id), limit=5), [])
            picked = 0
            for s in songs:
                if s.id in taste.heard_song_ids or s.id in taste.hard_skip_song_ids:
                    continue
                cand = _ytm_song_to_candidate(
                    s,
                    layer="fresh",
                    arm_id=fresh_arm,
                    seed_label=artist_name,
                    cluster_id=cluster.id,
                    blocked=blocked,
                    album_name=str(alb.get("title") or "").strip() or None,
                    release_year=alb.get("year"),
                )
                if cand is None:
                    continue
                if canonical_track_key(cand.title, cand.artist) in excluded_fresh_keys:
                    continue
                if is_junk_track(
                    s.title,
                    s.music_video_type,
                    cfg.exclude_keywords,
                    seed_title=cand.seed_song_title,
                ):
                    continue
                candidates.append(cand)
                picked += 1
                if picked >= 2:
                    break

        dz_fresh_targets: dict[int, str] = dict(dz_artist_seeds)
        for rid, rname in list(dz_1hop_artists.items())[:MAX_SEEDS_PER_CLUSTER]:
            dz_fresh_targets.setdefault(rid, rname)

        max_ytm_fresh = MAX_SEEDS_PER_CLUSTER * MAX_FRESH_ALBUMS_PER_ARTIST * 2
        fresh_ytm_targets: list[tuple[str, dict[str, Any]]] = []
        seen_ytm_albs: set[str] = set()
        for artist_name, alb in ytm_artist_albums:
            if len(fresh_ytm_targets) >= max_ytm_fresh:
                break
            if normalize_artist_name(artist_name) in blocked:
                continue
            bid = str(alb.get("browse_id") or "")
            pl_id = str(alb.get("playlist_id") or "")
            if not pl_id or (bid and bid in seen_ytm_albs):
                continue
            if _is_fresh_release(None, alb.get("year"), now_date):
                if bid:
                    seen_ytm_albs.add(bid)
                fresh_ytm_targets.append((artist_name, alb))

        await asyncio.gather(
            *[_dz_fresh_for_artist(did, aname) for did, aname in dz_fresh_targets.items()],
            *[_ytm_fresh_for_album(aname, alb) for aname, alb in fresh_ytm_targets[:max_ytm_fresh]],
        )

    return candidates


async def retrieve_candidates(
    taste: TasteProfile,
    library: LibraryData,
    cfg: AppConfig,
    deezer: DeezerClient,
    innertube: InnerTubeClient,
    store: StateStore,
    now_ms: int,
    rng: random.Random,
) -> list[CandidateTrack]:
    """Retrieve and YTM-resolve 3-layer discovery candidates across all taste clusters."""
    if not taste.clusters:
        return []

    now_date = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).date()
    channel_map = _artist_channel_map(library)
    blocked = _blocked_artists(taste, cfg)

    cluster_lists = await asyncio.gather(
        *[
            _retrieve_cluster_candidates(
                cluster=cluster,
                taste=taste,
                library=library,
                cfg=cfg,
                deezer=deezer,
                innertube=innertube,
                store=store,
                now_date=now_date,
                rng=rng,
                channel_map=channel_map,
                blocked=blocked,
            )
            for cluster in taste.clusters
        ]
    )

    raw_candidates = [cand for sublist in cluster_lists for cand in sublist]
    if not raw_candidates:
        return []

    return await _resolve_and_enrich_candidates(
        raw_candidates, taste, deezer, innertube, store, cfg, now_ms
    )


def _match_seed_cluster(
    seed_song: SongItem, taste: TasteProfile, cfg: AppConfig
) -> tuple[str, list[str]]:
    seed_artists = {normalize_artist_name(a.name) for a in seed_song.artists if a.name}
    for cluster in taste.clusters:
        if seed_song.id in cluster.top_song_ids:
            return cluster.id, list(cluster.bridge_genres)
        cluster_norms = {normalize_artist_name(a) for a in cluster.artist_names}
        if seed_artists & cluster_norms:
            return cluster.id, list(cluster.bridge_genres)

    lead_artist = seed_song.artists[0].name if seed_song.artists else ""
    lang = detect_script_language([seed_song.title], lead_artist)
    genre_key = {"vi": "v-pop", "zh": "c-pop", "ko": "k-pop"}.get(lang, "intl")
    bridges = list(
        cfg.bridge_genres.get(genre_key)
        or DEFAULT_BRIDGE_GENRES.get(genre_key)
        or DEFAULT_BRIDGE_GENRES["intl"]
    )
    return "radio", bridges


async def retrieve_radio_candidates(
    seed_song: SongItem,
    taste: TasteProfile,
    cfg: AppConfig,
    deezer: DeezerClient,
    innertube: InnerTubeClient,
    store: StateStore,
    now_ms: int,
) -> list[CandidateTrack]:
    """Retrieve on-demand Smart Radio candidates seeded from a single SongItem."""
    blocked = _blocked_artists(taste, cfg)
    cluster_id, bridge_genres = _match_seed_cluster(seed_song, taste, cfg)

    lead_artist = seed_song.artists[0].name.strip() if seed_song.artists else ""
    seed_channel_id = next(
        (a.id for a in seed_song.artists if a.id and a.id.startswith("UC")),
        seed_song.artists[0].id if seed_song.artists else None,
    )
    seed_label = f"{seed_song.title} — {lead_artist}" if lead_artist else seed_song.title
    candidates: list[CandidateTrack] = []

    async def _ytm_watch_and_related() -> None:
        radio_songs, related_bid = await _safe_call(innertube.watch_next(seed_song.id), ([], None))
        arm_id = f"{cluster_id}:2hop_ytm"
        for s in radio_songs:
            if s.id == seed_song.id:
                continue
            cand = _ytm_song_to_candidate(
                s,
                layer="same_eco",
                arm_id=arm_id,
                seed_label=seed_label,
                cluster_id=cluster_id,
                blocked=blocked,
                seed_song_title=seed_song.title,
            )
            if cand is not None:
                candidates.append(cand)
        if related_bid:
            rel_songs = await _safe_call(innertube.related_songs(related_bid), [])
            for s in rel_songs:
                if s.id == seed_song.id:
                    continue
                cand = _ytm_song_to_candidate(
                    s,
                    layer="same_eco",
                    arm_id=arm_id,
                    seed_label=seed_label,
                    cluster_id=cluster_id,
                    blocked=blocked,
                    seed_song_title=seed_song.title,
                )
                if cand is not None:
                    candidates.append(cand)

    async def _ytm_similar_artists() -> None:
        if not seed_channel_id:
            return
        page = await _safe_call(innertube.artist_page(seed_channel_id), {})
        if not isinstance(page, dict):
            return
        arm_id = f"{cluster_id}:2hop_ytm"
        sims = [
            sim
            for sim in (page.get("similar_artists") or [])
            if getattr(sim, "id", None)
            and normalize_artist_name(getattr(sim, "name", "")) not in blocked
        ][:4]

        sim_pages = await asyncio.gather(
            *[_safe_call(innertube.artist_page(str(sim.id)), {}) for sim in sims]
        )
        for sim, spage in zip(sims, sim_pages):
            if not isinstance(spage, dict):
                continue
            sim_name = str(getattr(sim, "name", "") or "")
            is_brand_new = normalize_artist_name(sim_name) not in taste.artist_scores
            for s in _slice_artist_tracks(list(spage.get("songs") or []), is_brand_new=is_brand_new):
                if s.id == seed_song.id:
                    continue
                cand = _ytm_song_to_candidate(
                    s,
                    layer="same_eco",
                    arm_id=arm_id,
                    seed_label=lead_artist or seed_song.title,
                    cluster_id=cluster_id,
                    blocked=blocked,
                )
                if cand is not None:
                    candidates.append(cand)

    async def _deezer_radio_and_related() -> None:
        if not lead_artist:
            return
        dz_artist = await _safe_call(deezer.search_artist(lead_artist), None)
        if not isinstance(dz_artist, dict) or dz_artist.get("id") is None:
            return
        try:
            dz_id = int(dz_artist["id"])
        except (TypeError, ValueError):
            return
        arm_id = f"{cluster_id}:2hop_deezer"
        related, radio = await asyncio.gather(
            _safe_call(deezer.artist_related(dz_id, limit=10), []),
            _safe_call(deezer.artist_radio(dz_id, limit=25), []),
        )
        for raw in radio:
            cand = _deezer_track_to_candidate(
                raw,
                layer="same_eco",
                arm_id=arm_id,
                seed_label=lead_artist,
                cluster_id=cluster_id,
                blocked=blocked,
            )
            if cand is not None:
                candidates.append(cand)

        rel_picks = []
        for item in related:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            rname = str(item.get("name") or "").strip()
            if not rname or normalize_artist_name(rname) in blocked:
                continue
            try:
                rel_picks.append((int(item["id"]), rname))
            except (TypeError, ValueError):
                continue
            if len(rel_picks) >= 3:
                break

        tops = await asyncio.gather(
            *[_safe_call(deezer.artist_top(rid, limit=15), []) for rid, _ in rel_picks]
        )
        for (_, rname), top_tracks in zip(rel_picks, tops):
            is_brand_new = normalize_artist_name(rname) not in taste.artist_scores
            for raw in _slice_artist_tracks(top_tracks, is_brand_new=is_brand_new):
                cand = _deezer_track_to_candidate(
                    raw,
                    layer="same_eco",
                    arm_id=arm_id,
                    seed_label=lead_artist,
                    cluster_id=cluster_id,
                    blocked=blocked,
                    fallback_artist=rname,
                )
                if cand is not None:
                    candidates.append(cand)

    async def _bridge_search() -> None:
        if not bridge_genres:
            return
        # Deterministic arm mean selection since retrieve_radio_candidates takes no rng.
        scored = []
        for idx, g in enumerate(bridge_genres):
            alpha, beta = store.get_arm(_bridge_arm_id(cluster_id, g))
            mean = alpha / (alpha + beta) if (alpha + beta) > 0 else 0.5
            scored.append((mean, -idx, g))
        scored.sort(reverse=True)
        for _, _, genre in scored[:2]:
            songs_found = await _safe_call(
                innertube.search_songs(genre, limit=10, is_genre=True), []
            )
            arm_id = _bridge_arm_id(cluster_id, genre)
            for s in songs_found:
                if s.id == seed_song.id:
                    continue
                cand = _ytm_song_to_candidate(
                    s,
                    layer="bridge",
                    arm_id=arm_id,
                    seed_label=genre,
                    cluster_id=cluster_id,
                    blocked=blocked,
                )
                if cand is not None:
                    candidates.append(cand)

    await asyncio.gather(
        _ytm_watch_and_related(),
        _ytm_similar_artists(),
        _deezer_radio_and_related(),
        _bridge_search(),
    )

    if not candidates:
        return []

    return await _resolve_and_enrich_candidates(
        candidates, taste, deezer, innertube, store, cfg, now_ms
    )
