"""Stage 3 & 4: Multi-signal ranking, deduplication, playlist assembly, and BPM sequencing."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone

from mochy_discover.config import (
    DEFAULT_LAYER_WEIGHTS,
    MANAGED_PLAYLIST_IDS,
    AppConfig,
)
from mochy_discover.db import StateStore
from mochy_discover.engine.bandit import sample_arm
from mochy_discover.engine.matcher import canonical_track_key, is_junk_track, normalize_text
from mochy_discover.engine.retrieval import weighted_sample
from mochy_discover.engine.taste import (
    TasteProfile,
    detect_script_language,
    normalize_artist_name,
)
from mochy_discover.mochy_io import LibraryData
from mochy_discover.models import (
    AlbumRef,
    ArtistRef,
    CandidateTrack,
    ManagedPlaylist,
    RankedTrack,
    SongItem,
    TasteCluster,
)

DAILY_COVER = "bl"
MIX_COVERS: tuple[str, ...] = ("gt", "gb", "bd")
POP_NEUTRAL_FALLBACK = 0.65
POP_SWEET_LOW = 150_000
POP_SWEET_HIGH = 650_000
POP_VIRAL_HIGH = 850_000


def pop_sweet_spot(deezer_rank: int | None) -> float:
    """Compute bell-curve popularity score peaking in [150k..650k] with 0.65 neutral fallback."""
    if deezer_rank is None or deezer_rank <= 0:
        return POP_NEUTRAL_FALLBACK
    rank = float(deezer_rank)
    if rank < POP_SWEET_LOW:
        return 0.35 + 0.65 * math.sin((math.pi / 2.0) * (rank / POP_SWEET_LOW))
    if rank <= POP_SWEET_HIGH:
        return 1.0
    if rank <= POP_VIRAL_HIGH:
        return 0.65 + 0.35 * math.cos(
            (math.pi / 2.0) * ((rank - POP_SWEET_HIGH) / (POP_VIRAL_HIGH - POP_SWEET_HIGH))
        )
    return max(0.20, 0.65 * math.exp(-((rank - POP_VIRAL_HIGH) / 200_000.0)))


def freshness_score(
    release_date: str | None, release_year: int | None, now_ms: int
) -> float:
    """Score release recency: <=90d -> 1.0, <=180d -> 0.7, <=2y -> 0.4, older -> 0.25."""
    now_date = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).date()
    if release_date and len(release_date.strip()) >= 10 and not release_date.strip().startswith("0000"):
        try:
            rel = datetime.strptime(release_date.strip()[:10], "%Y-%m-%d").date()
            age_days = max(0, (now_date - rel).days)
            if age_days <= 90:
                return 1.0
            if age_days <= 180:
                return 0.7
            if age_days <= 730:
                return 0.4
            return 0.25
        except ValueError:
            pass

    if release_year is not None and 1900 <= release_year <= 2100:
        year_diff = now_date.year - release_year
        if year_diff <= 0:
            return 0.7
        if year_diff <= 2:
            return 0.4
        return 0.25

    return 0.4


def _song_lead_artist(song: SongItem) -> str:
    return song.artists[0].name if song.artists else ""


def _song_track_key(song: SongItem) -> str:
    return canonical_track_key(song.title, _song_lead_artist(song))


def _song_norm_artists(song: SongItem) -> set[str]:
    norms = {normalize_artist_name(a.name) for a in song.artists if a.name}
    norms.discard("")
    return norms


def _candidate_to_song(cand: CandidateTrack) -> SongItem | None:
    if cand.song_item is not None:
        return cand.song_item
    if not cand.video_id:
        return None
    artist_names = cand.artists if cand.artists else ([cand.artist] if cand.artist else [])
    return SongItem(
        id=cand.video_id,
        title=cand.title,
        artists=[ArtistRef(name=a, id=None) for a in artist_names if a],
        album=AlbumRef(name=cand.album, id=None) if cand.album else None,
        duration=cand.duration_secs,
        thumbnail="",
        explicit=False,
        music_video_type=None,
    )


def _song_quality_rank(song: SongItem) -> tuple[int, int, int, int]:
    return (
        1 if song.music_video_type == "MUSIC_VIDEO_TYPE_ATV" else 0,
        1 if song.album is not None else 0,
        1 if song.duration is not None else 0,
        1 if song.thumbnail else 0,
    )


@dataclass(slots=True)
class _CandidateGroup:
    canonical_key: str
    songs_by_id: dict[str, SongItem] = field(default_factory=dict)
    nominations: list[CandidateTrack] = field(default_factory=list)
    deezer_rank: int | None = None
    bpm: float | None = None
    release_date: str | None = None
    release_year: int | None = None

    def add(self, song: SongItem, cand: CandidateTrack) -> None:
        if song.id not in self.songs_by_id:
            self.songs_by_id[song.id] = song
        else:
            if _song_quality_rank(song) > _song_quality_rank(self.songs_by_id[song.id]):
                self.songs_by_id[song.id] = song
        self.nominations.append(cand)
        if cand.deezer_rank is not None and cand.deezer_rank > 0:
            if self.deezer_rank is None:
                self.deezer_rank = cand.deezer_rank
        if cand.bpm is not None and cand.bpm > 0.0:
            if self.bpm is None:
                self.bpm = cand.bpm
        if cand.release_date and not cand.release_date.startswith("0000"):
            if self.release_date is None or cand.release_date > self.release_date:
                self.release_date = cand.release_date
        if cand.release_year is not None:
            if self.release_year is None or cand.release_year > self.release_year:
                self.release_year = cand.release_year

    def merge_from(self, other: _CandidateGroup) -> None:
        for song in other.songs_by_id.values():
            if song.id not in self.songs_by_id:
                self.songs_by_id[song.id] = song
            elif _song_quality_rank(song) > _song_quality_rank(self.songs_by_id[song.id]):
                self.songs_by_id[song.id] = song
        self.nominations.extend(other.nominations)
        if self.deezer_rank is None:
            self.deezer_rank = other.deezer_rank
        if self.bpm is None:
            self.bpm = other.bpm
        if other.release_date and (self.release_date is None or other.release_date > self.release_date):
            self.release_date = other.release_date
        if other.release_year is not None and (
            self.release_year is None or other.release_year > self.release_year
        ):
            self.release_year = other.release_year

    def best_song(self) -> SongItem:
        return max(self.songs_by_id.values(), key=_song_quality_rank)


def _resolve_seed_strength(
    cand: CandidateTrack,
    taste: TasteProfile,
    max_artist_score: float,
    cluster_weights: dict[str, float],
    max_cluster_weight: float,
) -> tuple[float, float]:
    """Return (normalized_seed_strength, weighting_reliability)."""
    if max_artist_score > 0.0:
        candidates_to_try = [cand.seed_label]
        if " — " in cand.seed_label:
            candidates_to_try.append(cand.seed_label.split(" — ", 1)[1])
        for raw_seed in candidates_to_try:
            norm = normalize_artist_name(raw_seed)
            if norm in taste.artist_scores:
                return (min(1.0, max(0.0, taste.artist_scores[norm] / max_artist_score)), 1.0)

    if cand.cluster_id and cand.cluster_id in cluster_weights and max_cluster_weight > 0.0:
        return (0.60 * (cluster_weights[cand.cluster_id] / max_cluster_weight), 0.5)
    return (0.50, 0.5)


def _build_reason(
    nominations: list[CandidateTrack],
    distinct_pair_count: int,
) -> str:
    same_eco_seeds: list[str] = []
    bridge_seeds: list[str] = []
    fresh_seeds: list[str] = []
    sources: set[str] = set()

    for nom in nominations:
        if nom.source:
            sources.add(nom.source.lower())
        lbl = nom.seed_label.strip()
        if nom.layer == "bridge":
            if lbl and lbl not in bridge_seeds:
                bridge_seeds.append(lbl)
        elif nom.layer == "fresh":
            if lbl and lbl not in fresh_seeds:
                fresh_seeds.append(lbl)
        else:
            if lbl and lbl not in same_eco_seeds:
                same_eco_seeds.append(lbl)

    parts: list[str] = []
    if same_eco_seeds:
        parts.append(f"2-hop via {', '.join(same_eco_seeds[:3])}")
    if bridge_seeds:
        parts.append(f"bridge: {', '.join(bridge_seeds[:2])}")
    if fresh_seeds:
        parts.append(f"fresh release ({', '.join(fresh_seeds[:2])})")

    sorted_sources = sorted(sources) if sources else ["ytm"]
    src_label = "source" if len(sorted_sources) == 1 else "sources"
    parts.append(f"{src_label}: {'+'.join(sorted_sources)}")
    parts.append(f"consensus: {distinct_pair_count}x")
    return " · ".join(parts)


def rank_candidates(
    candidates: list[CandidateTrack],
    taste: TasteProfile,
    store: StateStore,
    cfg: AppConfig,
    now_ms: int,
    rng: random.Random,
) -> list[RankedTrack]:
    """Filter, deduplicate by videoId and canonical track key, score, and sort candidates."""
    recent_ids = store.recent_recommended_ids(cfg.novelty_window_days, now_ms)
    blocked = _combined_blocked(taste, cfg)

    groups: list[_CandidateGroup] = []
    by_vid: dict[str, _CandidateGroup] = {}
    by_ckey: dict[str, _CandidateGroup] = {}

    for cand in candidates:
        song = _candidate_to_song(cand)
        if song is None or not song.id or not song.title:
            continue
        if is_junk_track(
            song.title,
            song.music_video_type,
            cfg.exclude_keywords,
            seed_title=cand.seed_song_title,
        ):
            continue
        if song.id in taste.hard_skip_song_ids or song.id in recent_ids:
            continue

        track_artists = _song_norm_artists(song)
        for raw_a in [cand.artist, *cand.artists]:
            norm_a = normalize_artist_name(raw_a)
            if norm_a:
                track_artists.add(norm_a)
        if track_artists & blocked:
            continue

        ckey = _song_track_key(song)
        grp_v = by_vid.get(song.id)
        grp_c = by_ckey.get(ckey)

        if grp_v is None and grp_c is None:
            grp = _CandidateGroup(canonical_key=ckey)
            grp.add(song, cand)
            groups.append(grp)
            by_vid[song.id] = grp
            by_ckey[ckey] = grp
        elif grp_v is not None and grp_c is None:
            grp_v.add(song, cand)
            by_ckey[ckey] = grp_v
        elif grp_v is None and grp_c is not None:
            grp_c.add(song, cand)
            by_vid[song.id] = grp_c
        elif grp_v is grp_c:
            grp_v.add(song, cand)
        else:
            assert grp_v is not None and grp_c is not None
            grp_v.merge_from(grp_c)
            grp_v.add(song, cand)
            for vid_k, ptr in list(by_vid.items()):
                if ptr is grp_c:
                    by_vid[vid_k] = grp_v
            for ck_k, ptr in list(by_ckey.items()):
                if ptr is grp_c:
                    by_ckey[ck_k] = grp_v
            groups.remove(grp_c)

    if not groups:
        return []

    max_artist_score = max(
        (s for a, s in taste.artist_scores.items() if a not in blocked and s > 0.0),
        default=0.0,
    )
    cluster_weights = {c.id: c.weight for c in taste.clusters}
    max_cluster_weight = max(cluster_weights.values(), default=0.0)
    fallback_cluster = taste.clusters[0].id if taste.clusters else "general"

    # Deterministic group order before consuming rng for Thompson Sampling.
    groups.sort(key=lambda g: (g.canonical_key, g.best_song().id))

    ranked: list[RankedTrack] = []
    for grp in groups:
        song = grp.best_song()
        track_artists = _song_norm_artists(song)

        distinct_pairs = {
            (
                nom.source.strip().lower(),
                normalize_text(nom.seed_label) or nom.seed_label.strip().lower(),
            )
            for nom in grp.nominations
        }
        consensus = min(1.0, math.log(1.0 + len(distinct_pairs)) / math.log(4.0))

        # Seed affinity weighted average across nominations, scaled by candidate artist soft penalty.
        num = 0.0
        den = 0.0
        for nom in grp.nominations:
            strength, rel_w = _resolve_seed_strength(
                nom, taste, max_artist_score, cluster_weights, max_cluster_weight
            )
            num += strength * rel_w
            den += rel_w
        seed_affinity = (num / den) if den > 0.0 else 0.5
        cand_artist_penalty = min(
            (taste.artist_penalties.get(a, 1.0) for a in track_artists),
            default=1.0,
        )
        seed_affinity *= cand_artist_penalty

        pop_score = pop_sweet_spot(grp.deezer_rank)
        fresh = freshness_score(grp.release_date, grp.release_year, now_ms)

        # Sample each distinct nominating arm once in deterministic order.
        arms_seen: list[tuple[str, str, str | None]] = []
        seen_arm_ids: set[str] = set()
        for nom in grp.nominations:
            if nom.arm_id not in seen_arm_ids:
                seen_arm_ids.add(nom.arm_id)
                arms_seen.append((nom.arm_id, nom.layer, nom.cluster_id))
        arms_seen.sort(key=lambda x: x[0])

        best_bandit = -1.0
        best_arm_id = arms_seen[0][0]
        best_layer = arms_seen[0][1]
        best_cluster_id = arms_seen[0][2]
        for arm_id, layer, cid in arms_seen:
            sample_val = sample_arm(store, arm_id, rng)
            if sample_val > best_bandit:
                best_bandit = sample_val
                best_arm_id = arm_id
                best_layer = layer
                if cid is not None:
                    best_cluster_id = cid

        if best_cluster_id is None:
            best_cluster_id = next(
                (n.cluster_id for n in grp.nominations if n.cluster_id is not None),
                fallback_cluster,
            )

        penalties = 0.0
        if cand_artist_penalty < 1.0:
            penalties += 0.25 * (1.0 - cand_artist_penalty)
        if song.duration is not None and (song.duration < 45 or song.duration > 600):
            penalties += 0.15

        total_score = (
            0.30 * consensus
            + 0.25 * seed_affinity
            + 0.15 * pop_score
            + 0.10 * fresh
            + 0.20 * best_bandit
            - penalties
        )

        ranked.append(
            RankedTrack(
                song=song,
                score=total_score,
                arm_id=best_arm_id,
                layer=best_layer,
                cluster_id=best_cluster_id,
                reason=_build_reason(grp.nominations, len(distinct_pairs)),
                bpm=grp.bpm,
                is_familiar=song.id in taste.heard_song_ids,
            )
        )

    ranked.sort(key=lambda t: (-t.score, t.song.id))
    return ranked


def _combined_blocked(taste: TasteProfile, cfg: AppConfig) -> set[str]:
    """Combine inferred hard-banned artists and user-configured blocked_artists."""
    return set(taste.hard_ban_artists) | {
        normalize_artist_name(a) for a in cfg.blocked_artists if normalize_artist_name(a)
    }


def _heard_and_skipped_keys(
    taste: TasteProfile, library: LibraryData
) -> tuple[set[str], set[str]]:
    heard_keys: set[str] = set()
    skipped_keys: set[str] = set()
    for sid, lib_song in library.songs.items():
        ckey = _song_track_key(lib_song.item)
        if sid in taste.heard_song_ids:
            heard_keys.add(ckey)
        if sid in taste.hard_skip_song_ids:
            skipped_keys.add(ckey)
    return heard_keys, skipped_keys


def _artists_overlap(a: RankedTrack, b: RankedTrack) -> bool:
    na = _song_norm_artists(a.song)
    nb = _song_norm_artists(b.song)
    return bool(na and nb and (na & nb))


def _sequence_by_bpm(
    tracks: list[RankedTrack], *, no_consecutive_same_artist: bool = True
) -> list[RankedTrack]:
    """Order tracks via greedy nearest-BPM walk while avoiding consecutive same artist."""
    if len(tracks) <= 1:
        return list(tracks)

    remaining = sorted(tracks, key=lambda t: (-t.score, t.song.id))
    artist_counts: dict[str, int] = {}
    for t in remaining:
        for a in _song_norm_artists(t.song):
            artist_counts[a] = artist_counts.get(a, 0) + 1

    # Prefer starting with highest-scoring track that has BPM (if any) and shares max remaining count.
    start_idx = max(
        range(len(remaining)),
        key=lambda i: (
            1 if remaining[i].bpm is not None else 0,
            max((artist_counts.get(a, 0) for a in _song_norm_artists(remaining[i].song)), default=0)
            if no_consecutive_same_artist
            else 0,
            remaining[i].score,
        ),
    )
    ordered: list[RankedTrack] = [remaining.pop(start_idx)]
    for a in _song_norm_artists(ordered[0].song):
        artist_counts[a] = max(0, artist_counts.get(a, 0) - 1)

    while remaining:
        prev = ordered[-1]
        prev_artists = _song_norm_artists(prev.song)
        eligible = (
            [t for t in remaining if not (_song_norm_artists(t.song) & prev_artists)]
            if no_consecutive_same_artist
            else remaining
        )
        if not eligible:
            eligible = remaining

        # Anti-deadlock guard: if any eligible artist holds > half of remaining tracks, schedule it now.
        half = len(remaining) // 2
        dominant = [
            t
            for t in eligible
            if any(artist_counts.get(a, 0) > half for a in _song_norm_artists(t.song))
        ]
        pool = dominant if dominant else eligible

        if prev.bpm is not None:
            with_bpm = [t for t in pool if t.bpm is not None]
            if with_bpm:
                chosen = min(
                    with_bpm,
                    key=lambda t: (abs(t.bpm - prev.bpm), -t.score, t.song.id),  # type: ignore[operator]
                )
            else:
                chosen = max(pool, key=lambda t: (t.score, t.song.id))
        else:
            chosen = max(
                pool,
                key=lambda t: (1 if t.bpm is not None else 0, t.score, t.song.id),
            )

        remaining.remove(chosen)
        ordered.append(chosen)
        for a in _song_norm_artists(chosen.song):
            artist_counts[a] = max(0, artist_counts.get(a, 0) - 1)

    return ordered


def _interleave_and_smooth_mix(
    new_tracks: list[RankedTrack], fam_tracks: list[RankedTrack]
) -> list[RankedTrack]:
    """Interleave familiar anchors every 2-3 new tracks with nearest-BPM walk and zero adjacent same artist."""
    if not fam_tracks:
        return _sequence_by_bpm(new_tracks, no_consecutive_same_artist=True)
    if not new_tracks:
        return _sequence_by_bpm(fam_tracks, no_consecutive_same_artist=True)

    n_new = len(new_tracks)
    n_fam = len(fam_tracks)
    total = n_new + n_fam

    # Distribute familiar slots evenly (every ~2-3 new tracks) starting after 2 new tracks when possible.
    step = total / (n_fam + 0.5)
    fam_slot_indices: set[int] = set()
    for k in range(n_fam):
        pos = min(total - 1, max(1, int(round((k + 1) * step)) - 1))
        while pos in fam_slot_indices and pos + 1 < total:
            pos += 1
        while pos in fam_slot_indices and pos - 1 >= 0:
            pos -= 1
        fam_slot_indices.add(pos)

    rem_new = sorted(new_tracks, key=lambda t: (-t.score, t.song.id))
    rem_fam = sorted(fam_tracks, key=lambda t: (-t.score, t.song.id))

    result: list[RankedTrack] = []
    for slot_idx in range(total):
        want_fam = slot_idx in fam_slot_indices
        primary_pool = rem_fam if want_fam else rem_new
        secondary_pool = rem_new if want_fam else rem_fam
        chosen_pool = primary_pool if primary_pool else secondary_pool

        prev = result[-1] if result else None
        prev_artists = _song_norm_artists(prev.song) if prev else set()

        eligible = (
            [t for t in chosen_pool if not (_song_norm_artists(t.song) & prev_artists)]
            if prev_artists
            else list(chosen_pool)
        )
        if not eligible and secondary_pool:
            sec_eligible = [
                t for t in secondary_pool if not (_song_norm_artists(t.song) & prev_artists)
            ]
            if sec_eligible:
                eligible = sec_eligible
                chosen_pool = secondary_pool
        if not eligible:
            eligible = list(chosen_pool)

        if prev is not None and prev.bpm is not None:
            with_bpm = [t for t in eligible if t.bpm is not None]
            if with_bpm:
                picked = min(
                    with_bpm,
                    key=lambda t: (abs(t.bpm - prev.bpm), -t.score, t.song.id),  # type: ignore[operator]
                )
            else:
                picked = max(eligible, key=lambda t: (t.score, t.song.id))
        else:
            picked = max(eligible, key=lambda t: (t.score, t.song.id))

        chosen_pool.remove(picked)
        result.append(picked)

    # Repair any residual consecutive same-artist adjacency via same-kind swap.
    for i in range(len(result) - 1):
        if not _artists_overlap(result[i], result[i + 1]):
            continue
        swapped = False
        for swap_idx in (i + 1, i):
            target_fam = result[swap_idx].is_familiar
            for j in range(len(result)):
                if j in (i, i + 1) or result[j].is_familiar != target_fam:
                    continue
                cand = result[j]
                left_ok = swap_idx == 0 or not _artists_overlap(result[swap_idx - 1], cand)
                right_ok = swap_idx + 1 >= len(result) or not _artists_overlap(
                    cand, result[swap_idx + 1]
                )
                prev_j_ok = j == 0 or not _artists_overlap(result[j - 1], result[swap_idx])
                next_j_ok = j + 1 >= len(result) or not _artists_overlap(
                    result[swap_idx], result[j + 1]
                )
                if left_ok and right_ok and prev_j_ok and next_j_ok:
                    result[swap_idx], result[j] = result[j], result[swap_idx]
                    swapped = True
                    break
            if swapped:
                break

    return result


def _allocate_cluster_quotas(
    active_clusters: list[TasteCluster],
    available_counts: dict[str, int],
    target_total: int,
) -> dict[str, int]:
    """Allocate target_total slots proportionally with min 4 per active cluster where feasible."""
    if not active_clusters or target_total <= 0:
        return {}

    min_floor = min(4, max(1, target_total // len(active_clusters)))
    quotas: dict[str, int] = {}
    used = 0
    for c in active_clusters:
        give = min(min_floor, available_counts.get(c.id, 0))
        quotas[c.id] = give
        used += give

    remaining = max(0, target_total - used)
    if remaining == 0:
        return quotas

    total_weight = sum(max(0.01, c.weight) for c in active_clusters)
    remainders: list[tuple[float, str]] = []
    for c in active_clusters:
        cap_left = max(0, available_counts.get(c.id, 0) - quotas[c.id])
        exact = remaining * (max(0.01, c.weight) / total_weight)
        add = min(cap_left, int(math.floor(exact)))
        quotas[c.id] += add
        remainders.append((exact - math.floor(exact), c.id))

    shortfall = target_total - sum(quotas.values())
    if shortfall > 0:
        remainders.sort(key=lambda x: (-x[0], x[1]))
        while shortfall > 0:
            progressed = False
            for _, cid in remainders:
                if quotas[cid] < available_counts.get(cid, 0):
                    quotas[cid] += 1
                    shortfall -= 1
                    progressed = True
                    if shortfall == 0:
                        break
            if not progressed:
                break

    return quotas


def _build_discover_daily(
    unheard_ranked: list[RankedTrack],
    taste: TasteProfile,
    cfg: AppConfig,
    now_ms: int,
) -> ManagedPlaylist:
    target_size = max(0, int(cfg.playlist_size))
    used_artists: set[str] = set()
    used_ids: set[str] = set()
    used_keys: set[str] = set()

    def _can_pick(track: RankedTrack) -> bool:
        if track.song.id in used_ids:
            return False
        ckey = _song_track_key(track.song)
        if ckey in used_keys:
            return False
        norms = _song_norm_artists(track.song)
        if norms & used_artists:
            return False
        return True

    def _commit(track: RankedTrack) -> None:
        used_ids.add(track.song.id)
        used_keys.add(_song_track_key(track.song))
        used_artists.update(_song_norm_artists(track.song))

    # Count max unique-artist tracks available per cluster.
    by_cluster: dict[str, list[RankedTrack]] = {}
    for t in unheard_ranked:
        by_cluster.setdefault(t.cluster_id, []).append(t)

    active_clusters = [c for c in taste.clusters if by_cluster.get(c.id)]
    max_unique_per_cluster: dict[str, int] = {}
    for c in active_clusters:
        seen_a: set[str] = set()
        seen_k: set[str] = set()
        cnt = 0
        for t in by_cluster[c.id]:
            ck = _song_track_key(t.song)
            na = _song_norm_artists(t.song)
            if ck in seen_k or (na & seen_a):
                continue
            seen_k.add(ck)
            seen_a.update(na)
            cnt += 1
        max_unique_per_cluster[c.id] = cnt

    quotas = _allocate_cluster_quotas(active_clusters, max_unique_per_cluster, target_size)

    def _pos_weight(key: str) -> float:
        raw = float(cfg.layer_weights.get(key, 0.0))
        return raw if math.isfinite(raw) and raw > 0.0 else 0.0

    same_w = _pos_weight("same_eco")
    bridge_w = _pos_weight("bridge")
    fresh_w = _pos_weight("fresh")
    total_w = same_w + bridge_w + fresh_w
    if total_w <= 0.0:
        same_w = float(DEFAULT_LAYER_WEIGHTS["same_eco"])
        bridge_w = float(DEFAULT_LAYER_WEIGHTS["bridge"])
        fresh_w = float(DEFAULT_LAYER_WEIGHTS["fresh"])
        total_w = same_w + bridge_w + fresh_w

    target_bridge = (
        min(target_size, round(target_size * (bridge_w / total_w)))
        if bridge_w > 0.0
        else 0
    )
    target_fresh = (
        min(target_size - target_bridge, int(target_size * (fresh_w / total_w) + 0.5))
        if fresh_w > 0.0
        else 0
    )
    picked: list[RankedTrack] = []
    cluster_picked_counts: dict[str, int] = {c.id: 0 for c in active_clusters}
    layer_counts: dict[str, int] = {"bridge": 0, "fresh": 0, "same_eco": 0}

    def _pick_from_pool(
        pool: list[RankedTrack], desired_layers: tuple[str, ...] | None = None
    ) -> RankedTrack | None:
        for t in pool:
            if desired_layers is not None and t.layer not in desired_layers:
                continue
            if _can_pick(t):
                return t
        return None

    # Pass 1: Allocate cluster quotas while hitting bridge (~30%) and fresh (~12%) targets.
    if active_clusters:
        progressed = True
        while len(picked) < target_size and progressed:
            progressed = False
            for c in active_clusters:
                if len(picked) >= target_size:
                    break
                if cluster_picked_counts[c.id] >= quotas.get(c.id, 0):
                    continue
                pool = by_cluster[c.id]
                choice: RankedTrack | None = None
                if layer_counts["bridge"] < target_bridge:
                    choice = _pick_from_pool(pool, ("bridge",))
                if choice is None and layer_counts["fresh"] < target_fresh:
                    choice = _pick_from_pool(pool, ("fresh",))
                if choice is None and same_w > 0.0:
                    choice = _pick_from_pool(pool, ("same_eco",))
                if choice is None:
                    choice = _pick_from_pool(pool, None)
                if choice is not None:
                    _commit(choice)
                    picked.append(choice)
                    cluster_picked_counts[c.id] += 1
                    layer_counts[choice.layer] = layer_counts.get(choice.layer, 0) + 1
                    progressed = True

    # Pass 2: Spillover across any cluster/layer if some clusters ran dry due to 1/artist cap.
    while len(picked) < target_size:
        choice = None
        if layer_counts["bridge"] < target_bridge:
            choice = _pick_from_pool(unheard_ranked, ("bridge",))
        if choice is None and layer_counts["fresh"] < target_fresh:
            choice = _pick_from_pool(unheard_ranked, ("fresh",))
        if choice is None and same_w > 0.0:
            choice = _pick_from_pool(unheard_ranked, ("same_eco",))
        if choice is None:
            choice = _pick_from_pool(unheard_ranked, None)
        if choice is None:
            break
        _commit(choice)
        picked.append(choice)
        layer_counts[choice.layer] = layer_counts.get(choice.layer, 0) + 1

    sequenced = _sequence_by_bpm(picked, no_consecutive_same_artist=True)
    date_label = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).strftime("%d/%m")
    return ManagedPlaylist(
        id=MANAGED_PLAYLIST_IDS[0],
        name="Discover Daily",
        description=f"{len(sequenced)} bài hoàn toàn mới · cập nhật {date_label}",
        cover=DAILY_COVER,
        tracks=sequenced,
        generated_at_ms=now_ms,
    )


def _partition_ranked_tracks(
    ranked: list[RankedTrack],
    taste: TasteProfile,
    blocked: set[str],
    heard_keys: set[str],
    excluded_ids: set[str],
    excluded_keys: set[str],
) -> tuple[list[RankedTrack], list[RankedTrack]]:
    """Partition ranked tracks into (unheard, verified_heard_familiar), dropping unplayed duplicates."""
    unheard: list[RankedTrack] = []
    familiar: list[RankedTrack] = []
    for t in ranked:
        if t.song.id in excluded_ids:
            continue
        if _song_norm_artists(t.song) & blocked:
            continue
        ck = _song_track_key(t.song)
        if ck in excluded_keys:
            continue
        if t.song.id in taste.heard_song_ids:
            familiar.append(
                RankedTrack(
                    song=t.song,
                    score=t.score,
                    arm_id=t.arm_id,
                    layer=t.layer,
                    cluster_id=t.cluster_id,
                    reason=t.reason,
                    bpm=t.bpm,
                    is_familiar=True,
                )
            )
        elif t.is_familiar or ck in heard_keys:
            # Drop unplayed alternate videoIds matching a heard song so familiar pools only use LibrarySongs.
            continue
        else:
            unheard.append(t)
    return unheard, familiar


def _cluster_familiar_pool(
    cluster: TasteCluster,
    ranked_familiar: list[RankedTrack],
    taste: TasteProfile,
    library: LibraryData,
    cfg: AppConfig,
    blocked: set[str],
    skipped_keys: set[str],
    rng: random.Random,
) -> list[RankedTrack]:
    """Build rotated familiar anchor candidates belonging to a cluster."""
    cluster_artists = {normalize_artist_name(a) for a in cluster.artist_names if a}
    cluster_top_set = set(cluster.top_song_ids)

    candidates: dict[str, RankedTrack] = {}
    for t in ranked_familiar:
        if t.song.id not in taste.heard_song_ids or t.song.id in taste.hard_skip_song_ids:
            continue
        if t.cluster_id == cluster.id or (_song_norm_artists(t.song) & cluster_artists):
            candidates[t.song.id] = t

    for sid, lib_song in library.songs.items():
        if sid not in taste.heard_song_ids or sid in taste.hard_skip_song_ids:
            continue
        if sid in candidates:
            continue
        song = lib_song.item
        if not song.id or not song.title:
            continue
        if is_junk_track(song.title, song.music_video_type, cfg.exclude_keywords):
            continue
        norms = _song_norm_artists(song)
        if norms & blocked:
            continue
        if _song_track_key(song) in skipped_keys:
            continue
        if sid not in cluster_top_set and not (norms & cluster_artists):
            continue
        score = float(taste.song_scores.get(sid, 0.5))
        candidates[sid] = RankedTrack(
            song=song,
            score=score,
            arm_id=f"{cluster.id}:familiar",
            layer="familiar",
            cluster_id=cluster.id,
            reason=f"familiar anchor · {cluster.name}",
            bpm=None,
            is_familiar=True,
        )

    weighted_pool = [
        (track, max(0.05, float(taste.song_scores.get(track.song.id, track.score))))
        for track in sorted(candidates.values(), key=lambda tr: (-tr.score, tr.song.id))
    ]
    return weighted_sample(weighted_pool, len(weighted_pool), rng)


def assemble_daily_playlists(
    ranked: list[RankedTrack],
    taste: TasteProfile,
    library: LibraryData,
    cfg: AppConfig,
    now_ms: int,
    rng: random.Random,
) -> list[ManagedPlaylist]:
    """Assemble Discover Daily and Daily Mix 1..K with strict novelty, artist caps, and BPM flow."""
    blocked = _combined_blocked(taste, cfg)
    heard_keys, skipped_keys = _heard_and_skipped_keys(taste, library)

    unheard_ranked, ranked_familiar = _partition_ranked_tracks(
        ranked=ranked,
        taste=taste,
        blocked=blocked,
        heard_keys=heard_keys,
        excluded_ids=set(taste.hard_skip_song_ids),
        excluded_keys=skipped_keys,
    )

    daily = _build_discover_daily(unheard_ranked, taste, cfg, now_ms)
    playlists: list[ManagedPlaylist] = [daily]

    used_new_ids: set[str] = {t.song.id for t in daily.tracks}
    used_new_keys: set[str] = {_song_track_key(t.song) for t in daily.tracks}

    max_mixes = max(0, min(int(cfg.max_daily_mixes), len(taste.clusters), len(MANAGED_PLAYLIST_IDS) - 1))
    target_size = max(0, int(cfg.playlist_size))
    novelty_ratio = max(0.0, min(1.0, float(cfg.mix_novelty_ratio)))

    for idx, cluster in enumerate(taste.clusters[:max_mixes], start=1):
        target_new = round(target_size * novelty_ratio)
        target_fam = target_size - target_new

        artist_counts: dict[str, int] = {}
        mix_ids: set[str] = set()
        mix_keys: set[str] = set()

        def _fits_mix(track: RankedTrack, allow_used_new: bool) -> bool:
            if track.song.id in mix_ids:
                return False
            if not allow_used_new and track.song.id in used_new_ids:
                return False
            ck = _song_track_key(track.song)
            if ck in mix_keys or (not allow_used_new and ck in used_new_keys):
                return False
            for a in _song_norm_artists(track.song):
                if artist_counts.get(a, 0) >= 2:
                    return False
            return True

        def _take_mix(track: RankedTrack) -> None:
            mix_ids.add(track.song.id)
            mix_keys.add(_song_track_key(track.song))
            for a in _song_norm_artists(track.song):
                artist_counts[a] = artist_counts.get(a, 0) + 1

        cluster_new_pool = [t for t in unheard_ranked if t.cluster_id == cluster.id]
        new_selected: list[RankedTrack] = []
        for t in cluster_new_pool:
            if len(new_selected) >= target_new:
                break
            if _fits_mix(t, allow_used_new=False):
                _take_mix(t)
                new_selected.append(t)

        fam_pool = _cluster_familiar_pool(
            cluster, ranked_familiar, taste, library, cfg, blocked, skipped_keys, rng
        )
        fam_selected: list[RankedTrack] = []
        for t in fam_pool:
            if len(fam_selected) >= target_fam:
                break
            if _fits_mix(t, allow_used_new=True):
                _take_mix(t)
                fam_selected.append(t)

        # Backfill up to target_size if familiar pool was smaller than target_fam.
        if len(new_selected) + len(fam_selected) < target_size:
            for t in cluster_new_pool:
                if len(new_selected) + len(fam_selected) >= target_size:
                    break
                if _fits_mix(t, allow_used_new=False):
                    _take_mix(t)
                    new_selected.append(t)

        for t in new_selected:
            used_new_ids.add(t.song.id)
            used_new_keys.add(_song_track_key(t.song))

        sequenced = _interleave_and_smooth_mix(new_selected, fam_selected)
        rep_artists = ", ".join(cluster.artist_names[:3])
        desc = (
            f"{rep_artists} và các nghệ sĩ cùng gu"
            if rep_artists
            else f"{cluster.name} · Daily Mix {idx}"
        )
        playlists.append(
            ManagedPlaylist(
                id=MANAGED_PLAYLIST_IDS[idx],
                name=f"Daily Mix {idx} · {cluster.name}",
                description=desc,
                cover=MIX_COVERS[(idx - 1) % len(MIX_COVERS)],
                tracks=sequenced,
                generated_at_ms=now_ms,
            )
        )

    return playlists


def assemble_smart_radio(
    ranked: list[RankedTrack],
    seed: SongItem,
    taste: TasteProfile,
    library: LibraryData,
    cfg: AppConfig,
    existing_queue_ids: set[str],
    count: int = 15,
) -> list[RankedTrack]:
    """Assemble on-demand Smart Radio (80% unheard / 20% familiar), excluding seed, queue, and skips."""
    target_count = max(0, int(count))
    if target_count == 0:
        return []

    blocked = _combined_blocked(taste, cfg)
    heard_keys, skipped_keys = _heard_and_skipped_keys(taste, library)
    seed_key = _song_track_key(seed)
    excluded_ids = {seed.id, *existing_queue_ids, *taste.hard_skip_song_ids}
    excluded_keys = {seed_key, *skipped_keys}
    for qid in existing_queue_ids:
        if qid in library.songs:
            excluded_keys.add(_song_track_key(library.songs[qid].item))

    # Identify matching cluster for prioritizing familiar radio tracks.
    seed_artists = _song_norm_artists(seed)
    matched_cluster: TasteCluster | None = None
    for c in taste.clusters:
        if seed.id in c.top_song_ids or (seed_artists & {normalize_artist_name(a) for a in c.artist_names}):
            matched_cluster = c
            break
    seed_lang = detect_script_language([seed.title], _song_lead_artist(seed))

    new_candidates, fam_from_ranked = _partition_ranked_tracks(
        ranked=ranked,
        taste=taste,
        blocked=blocked,
        heard_keys=heard_keys,
        excluded_ids=excluded_ids,
        excluded_keys=excluded_keys,
    )

    # Build cluster/language-prioritized familiar pool from library + ranked.
    matched_artists = (
        {normalize_artist_name(a) for a in matched_cluster.artist_names if a}
        if matched_cluster is not None
        else set()
    )
    matched_top_ids = set(matched_cluster.top_song_ids) if matched_cluster is not None else set()

    fam_scored: list[tuple[int, float, RankedTrack]] = []
    seen_fam_ids: set[str] = set()
    for t in fam_from_ranked:
        if t.song.id not in taste.heard_song_ids:
            continue
        seen_fam_ids.add(t.song.id)
        tier = (
            2
            if (matched_cluster and t.cluster_id == matched_cluster.id)
            or (_song_norm_artists(t.song) & seed_artists)
            else 1
        )
        fam_scored.append((tier, t.score, t))

    for sid, lib_song in library.songs.items():
        if sid in excluded_ids or sid in seen_fam_ids or sid not in taste.heard_song_ids:
            continue
        song = lib_song.item
        if not song.id or not song.title:
            continue
        norms = _song_norm_artists(song)
        if norms & blocked:
            continue
        ck = _song_track_key(song)
        if ck in excluded_keys:
            continue
        if is_junk_track(song.title, song.music_video_type, cfg.exclude_keywords):
            continue

        in_cluster = sid in matched_top_ids or bool(norms & matched_artists) or bool(norms & seed_artists)
        same_lang = detect_script_language([song.title], _song_lead_artist(song)) == seed_lang
        tier = 2 if in_cluster else (1 if same_lang else 0)
        sc = float(taste.song_scores.get(sid, 0.5))
        cid = matched_cluster.id if matched_cluster else "radio"
        fam_scored.append(
            (
                tier,
                sc,
                RankedTrack(
                    song=song,
                    score=sc,
                    arm_id=f"{cid}:familiar",
                    layer="familiar",
                    cluster_id=cid,
                    reason="familiar radio match",
                    bpm=None,
                    is_familiar=True,
                ),
            )
        )

    fam_scored.sort(key=lambda row: (-row[0], -row[1], row[2].song.id))
    fam_pool = [row[2] for row in fam_scored]

    target_new = round(target_count * 0.80)
    target_fam = target_count - target_new

    picked_ids: set[str] = set()
    picked_keys: set[str] = set()
    artist_counts: dict[str, int] = {}

    def _take_if_free(track: RankedTrack, max_per_artist: int | None) -> bool:
        if track.song.id in picked_ids:
            return False
        ck = _song_track_key(track.song)
        if ck in picked_keys:
            return False
        norms = _song_norm_artists(track.song)
        if max_per_artist is not None:
            for a in norms:
                if artist_counts.get(a, 0) >= max_per_artist:
                    return False
        picked_ids.add(track.song.id)
        picked_keys.add(ck)
        for a in norms:
            artist_counts[a] = artist_counts.get(a, 0) + 1
        return True

    new_selected: list[RankedTrack] = []
    for cap in (2, None):
        for t in new_candidates:
            if len(new_selected) >= target_new:
                break
            if _take_if_free(t, cap):
                new_selected.append(t)

    fam_selected: list[RankedTrack] = []
    for cap in (2, None):
        for t in fam_pool:
            if len(fam_selected) >= target_fam:
                break
            if _take_if_free(t, cap):
                fam_selected.append(t)

    # Backfill if either pool came up short.
    for t in new_candidates:
        if len(new_selected) + len(fam_selected) >= target_count:
            break
        if _take_if_free(t, None):
            new_selected.append(t)

    for t in fam_pool:
        if len(new_selected) + len(fam_selected) >= target_count:
            break
        if _take_if_free(t, None):
            fam_selected.append(t)

    return _interleave_and_smooth_mix(new_selected, fam_selected)
