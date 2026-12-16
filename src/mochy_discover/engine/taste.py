"""Stage 1: Taste Profile scoring, Android/Desktop skip inference, and taste clustering."""

from __future__ import annotations

import asyncio
import math
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from mochy_discover.clients.deezer import DeezerClient
from mochy_discover.clients.innertube import InnerTubeClient
from mochy_discover.config import DEFAULT_BRIDGE_GENRES, AppConfig
from mochy_discover.mochy_io import LibraryData
from mochy_discover.models import LibrarySong, PlayEvent, TasteCluster

DAY_MS = 86_400_000
SESSION_COPLAY_WINDOW_MS = 30 * 60 * 1000
DEFAULT_DECAY_TAU_DAYS = 21.0
LIKE_DECAY_TAU_DAYS = 120.0
MAX_EVENT_AGE_DAYS = 90.0
LONG_TAIL_MAX_DAYS = 365.0
LONG_TAIL_FLOOR = 0.15
LONG_TAIL_MIN_PLAY_COUNT = 5
TOP_CLUSTERING_ARTISTS = 40
TOP_ARTIST_NAMES_CAP = 15
COLD_START_MIN_ARTISTS = 10
MIN_CLUSTER_ARTISTS = 3
MIN_CLUSTER_WEIGHT_RATIO = 0.10
MAX_LP_ITERATIONS = 25

DEEZER_GENRE_ID_MAP: dict[int, str] = {
    132: "pop",
    116: "rap/hip hop",
    165: "r&b",
    85: "alternative",
    129: "jazz",
    16: "asian",
    152: "rock",
    113: "dance",
    106: "electro",
    464: "metal",
    98: "classical",
    144: "reggae",
    173: "ost",
    197: "latin",
    466: "folk",
    153: "blues",
    169: "r&b",
    84: "country",
}

_DEEZER_GENRE_NAME_MAP: dict[str, str] = {
    "pop": "pop",
    "rap/hip hop": "rap/hip hop",
    "hip-hop": "rap/hip hop",
    "hip hop": "rap/hip hop",
    "r&b": "r&b",
    "soul & funk": "r&b",
    "alternative": "alternative",
    "indie": "alternative",
    "jazz": "jazz",
    "asian music": "asian",
    "asian": "asian",
    "rock": "rock",
    "dance": "dance",
    "electro": "electro",
    "electronic": "electro",
    "metal": "metal",
    "classical": "classical",
    "reggae": "reggae",
    "films/games": "ost",
    "latin music": "latin",
    "folk": "folk",
    "blues": "blues",
    "country": "country",
}

# Uniquely Vietnamese NFC characters (outside shared French/Spanish accents)
_VI_UNIQUE_CHARS = frozenset("ăĂđĐơƠưƯĩĨũŨ")
# Grave/acute letters rare or absent in French/Spanish/English loanwords
_VI_TONE_HINT_CHARS = frozenset("ìÌòÒýÝ")
_NON_VI_EUROPEAN_CHARS = frozenset("ñÑçÇäÄöÖüÜëËïÏÿŸœŒæÆß¿¡")
_VI_DIGRAPHS = ("êu", "âu", "ây", "iê", "uô", "ươ")


@dataclass(slots=True)
class TasteProfile:
    """Computed user taste scores, skip signals, and detected taste clusters."""

    song_scores: dict[str, float]
    artist_scores: dict[str, float]
    artist_penalties: dict[str, float]
    heard_song_ids: set[str]
    hard_skip_song_ids: set[str]
    hard_ban_artists: set[str]
    clusters: list[TasteCluster]
    top_artist_names: set[str]


@dataclass(slots=True)
class _ArtistMeta:
    norm_name: str
    display_name: str
    score: float
    language: str
    coarse_genre: str | None
    ytm_channel_id: str | None
    deezer_id: int | None = None
    song_ids: list[str] = field(default_factory=list)
    related_names: set[str] = field(default_factory=set)
    related_dz_ids: set[int] = field(default_factory=set)
    related_ytm_ids: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _RawCluster:
    artists: list[str]
    raw_weight: float


def normalize_artist_name(name: str) -> str:
    """Return canonical NFC-normalized lowercase artist name for matching."""
    cleaned = unicodedata.normalize("NFC", " ".join(name.strip().split()))
    return cleaned.lower()


def _is_vi_unique_char(ch: str) -> bool:
    return ch in _VI_UNIQUE_CHARS or ("\u1ea0" <= ch <= "\u1ef9")


def _is_hangul(ch: str) -> bool:
    return (
        ("\uac00" <= ch <= "\ud7af")
        or ("\u1100" <= ch <= "\u11ff")
        or ("\u3130" <= ch <= "\u318f")
    )


def _is_kana(ch: str) -> bool:
    return ("\u3040" <= ch <= "\u30ff") or ("\u31f0" <= ch <= "\u31ff")


def _is_hanzi(ch: str) -> bool:
    return ("\u4e00" <= ch <= "\u9fff") or ("\u3400" <= ch <= "\u4dbf")


def _classify_string_scripts(text: str) -> dict[str, int]:
    """Count script character hits in a single NFC-normalized string."""
    nfc = unicodedata.normalize("NFC", text)
    if not nfc:
        return {"vi": 0, "zh": 0, "ko": 0}

    vi_chars = sum(1 for ch in nfc if _is_vi_unique_char(ch))
    if vi_chars == 0:
        lowered = nfc.lower()
        if any(dg in lowered for dg in _VI_DIGRAPHS):
            vi_chars = 1
        elif not any(ch in _NON_VI_EUROPEAN_CHARS for ch in nfc):
            vi_chars = sum(1 for ch in nfc if ch in _VI_TONE_HINT_CHARS)

    ko_chars = sum(1 for ch in nfc if _is_hangul(ch))
    has_kana = any(_is_kana(ch) for ch in nfc)
    zh_chars = 0 if has_kana else sum(1 for ch in nfc if _is_hanzi(ch))
    return {"vi": vi_chars, "zh": zh_chars, "ko": ko_chars}


def detect_script_language(titles: list[str], artist_name: str) -> str:
    """Detect `"vi" | "zh" | "ko" | "en"` from an artist's song titles and name."""
    title_hits = {"vi": 0, "zh": 0, "ko": 0}
    char_hits = {"vi": 0, "zh": 0, "ko": 0}

    for text in [artist_name, *titles]:
        if not text:
            continue
        counts = _classify_string_scripts(text)
        for lang in ("vi", "zh", "ko"):
            if counts[lang] > 0:
                title_hits[lang] += 1
                char_hits[lang] += counts[lang]

    best_lang = "en"
    best_rank = (0, 0)
    for lang in ("vi", "zh", "ko"):
        rank = (title_hits[lang], char_hits[lang])
        if rank > best_rank:
            best_rank = rank
            best_lang = lang
    return best_lang


def _is_inferred_short_play(ev: PlayEvent, song: LibrarySong | None) -> bool:
    """Return True if a PlayEvent reflects an inferred Android/Desktop skip (<30s and <50%, dur>=40s)."""
    if ev.play_time is None or not (0 < ev.play_time < 30_000):
        return False
    if song is None or song.item.duration is None or song.item.duration < 40:
        return False
    return ev.play_time < song.item.duration * 500


def _song_unique_artists(song: LibrarySong) -> list[str]:
    """Return deduplicated normalized artist names for a song preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for ref in song.item.artists:
        norm = normalize_artist_name(ref.name)
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def infer_all_skips(
    library: LibraryData, now_ms: int, window_days: int = 30
) -> tuple[set[str], dict[str, int]]:
    """Combine Desktop SkipEvents and Android/Desktop short PlayEvents within window_days."""
    cutoff_ms = now_ms - int(window_days) * DAY_MS
    skipped_song_ids: set[str] = set()
    artist_skip_counts: dict[str, int] = {}

    for sk in library.skips:
        if sk.at < cutoff_ms:
            continue
        skipped_song_ids.add(sk.song_id)
        raw_artists = list(sk.artists)
        if not raw_artists and sk.song_id in library.songs:
            raw_artists = [a.name for a in library.songs[sk.song_id].item.artists]
        seen_artists: set[str] = set()
        for raw_name in raw_artists:
            norm = normalize_artist_name(raw_name)
            if norm and norm not in seen_artists:
                seen_artists.add(norm)
                artist_skip_counts[norm] = artist_skip_counts.get(norm, 0) + 1

    for ev in library.events:
        if ev.played_at < cutoff_ms:
            continue
        song = library.songs.get(ev.song_id)
        if not _is_inferred_short_play(ev, song):
            continue
        skipped_song_ids.add(ev.song_id)
        assert song is not None
        for norm in _song_unique_artists(song):
            artist_skip_counts[norm] = artist_skip_counts.get(norm, 0) + 1

    return skipped_song_ids, artist_skip_counts


def _completion_ratio(play_time: int | None, song: LibrarySong | None) -> float:
    """Compute playback completion ratio c using PlayEvent playTime or LibrarySong fallback."""
    if (
        play_time is not None
        and play_time > 0
        and song is not None
        and song.item.duration is not None
        and song.item.duration > 0
    ):
        return min(1.25, play_time / (song.item.duration * 1000.0))

    if (
        song is not None
        and song.play_count > 0
        and song.item.duration is not None
        and song.item.duration > 0
        and song.listened_ms > 0
    ):
        return min(
            1.25,
            song.listened_ms / (song.play_count * song.item.duration * 1000.0),
        )
    return 0.70


def _completion_factor(c: float) -> float:
    """Section 5.1.1 piecewise completion weight curve f(c)."""
    if c < 0.15:
        return 0.0
    if c < 0.35:
        return 0.25
    if c < 0.75:
        return 0.25 + ((c - 0.35) / 0.40) * 0.75
    return 1.20


def _is_completed_play(ev: PlayEvent, song: LibrarySong | None) -> bool:
    """Return True if a PlayEvent counts as a completed play (>= 75% completion)."""
    if ev.play_time is not None and ev.play_time > 0:
        if song is not None and song.item.duration is not None and song.item.duration > 0:
            return (ev.play_time / (song.item.duration * 1000.0)) >= 0.75
        return ev.play_time >= 90_000
    if (
        song is not None
        and song.play_count > 0
        and song.item.duration is not None
        and song.item.duration > 0
        and song.listened_ms > 0
    ):
        return (song.listened_ms / (song.play_count * song.item.duration * 1000.0)) >= 0.75
    return False


def _score_library(
    library: LibraryData,
    cfg: AppConfig,
    now_ms: int,
) -> tuple[
    dict[str, float],
    dict[str, float],
    dict[str, float],
    set[str],
    set[str],
    set[str],
    dict[str, str],
    dict[str, list[str]],
    dict[str, str | None],
    dict[str, list[str]],
]:
    """Compute song/artist scores, heard IDs, skip penalties, bans, and artist metadata."""
    heard_song_ids: set[str] = {
        sid
        for sid, s in library.songs.items()
        if (
            s.liked_at is not None
            or s.last_played_at is not None
            or s.play_count > 0
            or s.listened_ms > 0
        )
    }
    events_by_song: dict[str, list[PlayEvent]] = {}
    for ev in library.events:
        heard_song_ids.add(ev.song_id)
        events_by_song.setdefault(ev.song_id, []).append(ev)

    hard_skip_song_ids, artist_skip_counts = infer_all_skips(
        library, now_ms, window_days=30
    )

    song_scores: dict[str, float] = {}
    artist_scores: dict[str, float] = {}
    artist_display_names: dict[str, str] = {}
    artist_titles: dict[str, list[str]] = {}
    artist_ytm_ids: dict[str, str | None] = {}
    artist_song_ids: dict[str, list[str]] = {}

    for sid in heard_song_ids:
        song = library.songs.get(sid)
        song_events = events_by_song.get(sid, [])
        score = 0.0

        if song_events:
            has_long_tail_play = False
            for ev in song_events:
                age_days = max(0.0, (now_ms - ev.played_at) / DAY_MS)
                if age_days <= MAX_EVENT_AGE_DAYS:
                    c = _completion_ratio(ev.play_time, song)
                    score += _completion_factor(c) * math.exp(
                        -age_days / DEFAULT_DECAY_TAU_DAYS
                    )
                elif age_days <= LONG_TAIL_MAX_DAYS:
                    has_long_tail_play = True
            if (
                song is not None
                and song.play_count >= LONG_TAIL_MIN_PLAY_COUNT
                and (
                    has_long_tail_play
                    or (
                        song.last_played_at is not None
                        and MAX_EVENT_AGE_DAYS
                        < max(0.0, (now_ms - song.last_played_at) / DAY_MS)
                        <= LONG_TAIL_MAX_DAYS
                    )
                )
            ):
                score = max(score, LONG_TAIL_FLOOR)
        elif song is not None and song.play_count > 0 and song.last_played_at is not None:
            age_days = max(0.0, (now_ms - song.last_played_at) / DAY_MS)
            if age_days <= MAX_EVENT_AGE_DAYS:
                c = _completion_ratio(None, song)
                score += _completion_factor(c) * math.exp(
                    -age_days / DEFAULT_DECAY_TAU_DAYS
                )
            elif (
                age_days <= LONG_TAIL_MAX_DAYS
                and song.play_count >= LONG_TAIL_MIN_PLAY_COUNT
            ):
                score = max(score, LONG_TAIL_FLOOR)

        if song is not None and song.liked_at is not None:
            like_age_days = max(0.0, (now_ms - song.liked_at) / DAY_MS)
            score += max(0.6, 1.5 * math.exp(-like_age_days / LIKE_DECAY_TAU_DAYS))

        song_scores[sid] = score

        if song is not None:
            seen_for_song: set[str] = set()
            for ref in song.item.artists:
                norm = normalize_artist_name(ref.name)
                if not norm or norm in seen_for_song:
                    continue
                seen_for_song.add(norm)
                if norm not in artist_display_names:
                    artist_display_names[norm] = " ".join(ref.name.strip().split())
                if ref.id and (
                    norm not in artist_ytm_ids
                    or (
                        artist_ytm_ids[norm] is None
                        or (not str(artist_ytm_ids[norm]).startswith("UC") and ref.id.startswith("UC"))
                    )
                ):
                    artist_ytm_ids[norm] = ref.id
                elif norm not in artist_ytm_ids:
                    artist_ytm_ids[norm] = None
                artist_titles.setdefault(norm, []).append(song.item.title)
                artist_song_ids.setdefault(norm, []).append(sid)
                artist_scores[norm] = artist_scores.get(norm, 0.0) + score

    cutoff_30d = now_ms - 30 * DAY_MS
    completed_30d: dict[str, int] = {}
    for ev in library.events:
        if ev.played_at < cutoff_30d:
            continue
        song = library.songs.get(ev.song_id)
        if song is None or not _is_completed_play(ev, song):
            continue
        for norm in _song_unique_artists(song):
            completed_30d[norm] = completed_30d.get(norm, 0) + 1

    hard_ban_artists: set[str] = {
        normalize_artist_name(name)
        for name in cfg.blocked_artists
        if normalize_artist_name(name)
    }
    artist_penalties: dict[str, float] = {}

    for norm, skips_30d in artist_skip_counts.items():
        if norm in hard_ban_artists:
            continue
        completed = completed_30d.get(norm, 0)
        if skips_30d >= 4 and completed == 0:
            hard_ban_artists.add(norm)
            continue
        net_skips = skips_30d - (completed // 2)
        if net_skips > 0:
            penalty = max(0.15, 1.0 - 0.30 * net_skips)
            artist_penalties[norm] = penalty
            if norm in artist_scores:
                artist_scores[norm] *= penalty

    for banned in hard_ban_artists:
        if banned in artist_scores:
            artist_scores[banned] = 0.0

    return (
        song_scores,
        artist_scores,
        artist_penalties,
        heard_song_ids,
        hard_skip_song_ids,
        hard_ban_artists,
        artist_display_names,
        artist_titles,
        artist_ytm_ids,
        artist_song_ids,
    )


def _extract_coarse_genre(
    album_details: dict[str, Any] | None,
    fallback_album: dict[str, Any] | None = None,
) -> str | None:
    """Map Deezer album genre_id / genres.data to a normalized coarse genre string."""
    for source in (album_details, fallback_album):
        if not isinstance(source, dict):
            continue
        raw_gid = source.get("genre_id")
        if raw_gid is not None:
            try:
                gid = int(raw_gid)
                if gid in DEEZER_GENRE_ID_MAP:
                    return DEEZER_GENRE_ID_MAP[gid]
            except (TypeError, ValueError):
                pass
        genres_obj = source.get("genres")
        if isinstance(genres_obj, dict):
            for entry in genres_obj.get("data") or []:
                if not isinstance(entry, dict):
                    continue
                try:
                    eid = int(entry.get("id"))
                    if eid in DEEZER_GENRE_ID_MAP:
                        return DEEZER_GENRE_ID_MAP[eid]
                except (TypeError, ValueError):
                    pass
                ename = str(entry.get("name") or "").strip().lower()
                if ename in _DEEZER_GENRE_NAME_MAP:
                    return _DEEZER_GENRE_NAME_MAP[ename]
    return None


async def _fetch_artist_meta(
    meta: _ArtistMeta,
    deezer: DeezerClient,
    innertube: InnerTubeClient,
) -> None:
    """Populate Deezer related/genre and YTM similar artists on an _ArtistMeta in place."""
    async def _fetch_deezer() -> None:
        try:
            dz_artist = await deezer.search_artist(meta.display_name)
            if not isinstance(dz_artist, dict) or dz_artist.get("id") is None:
                return
            dz_id = int(dz_artist["id"])
            meta.deezer_id = dz_id
            related_task = deezer.artist_related(dz_id, limit=15)
            albums_task = deezer.artist_albums(dz_id, limit=10)
            related, albums = await asyncio.gather(related_task, albums_task)
            for item in related:
                if not isinstance(item, dict):
                    continue
                rname = item.get("name")
                if isinstance(rname, str) and rname.strip():
                    meta.related_names.add(normalize_artist_name(rname))
                rid = item.get("id")
                if rid is not None:
                    try:
                        meta.related_dz_ids.add(int(rid))
                    except (TypeError, ValueError):
                        pass

            if albums:
                rep = next(
                    (
                        a
                        for a in albums
                        if isinstance(a, dict)
                        and str(a.get("record_type") or "").lower() == "album"
                    ),
                    albums[0],
                )
                rep_id = rep.get("id") if isinstance(rep, dict) else None
                alb_det: dict[str, Any] | None = None
                if rep_id is not None:
                    try:
                        alb_det = await deezer.album_details(int(rep_id))
                    except (TypeError, ValueError):
                        alb_det = None
                meta.coarse_genre = _extract_coarse_genre(alb_det, rep)
        except Exception:
            return

    async def _fetch_ytm() -> None:
        if not meta.ytm_channel_id:
            return
        try:
            page = await innertube.artist_page(meta.ytm_channel_id)
            for sim in page.get("similar_artists") or []:
                sim_name = getattr(sim, "name", "") or ""
                sim_id = getattr(sim, "id", None)
                if sim_name.strip():
                    meta.related_names.add(normalize_artist_name(sim_name))
                if isinstance(sim_id, str) and sim_id.strip():
                    meta.related_ytm_ids.add(sim_id.strip())
        except Exception:
            return

    await asyncio.gather(_fetch_deezer(), _fetch_ytm())


def _add_edge(
    edges: dict[tuple[str, str], float], u: str, v: str, delta: float
) -> None:
    if u == v or delta <= 0.0:
        return
    pair = (u, v) if u < v else (v, u)
    edges[pair] = edges.get(pair, 0.0) + delta


def _are_related(a: _ArtistMeta, b: _ArtistMeta) -> bool:
    if b.norm_name in a.related_names or a.norm_name in b.related_names:
        return True
    if b.deezer_id is not None and b.deezer_id in a.related_dz_ids:
        return True
    if a.deezer_id is not None and a.deezer_id in b.related_dz_ids:
        return True
    if b.ytm_channel_id and b.ytm_channel_id in a.related_ytm_ids:
        return True
    if a.ytm_channel_id and a.ytm_channel_id in b.related_ytm_ids:
        return True
    return False


def _build_similarity_graph(
    top_names: list[str],
    metas: dict[str, _ArtistMeta],
    library: LibraryData,
) -> dict[tuple[str, str], float]:
    """Build weighted undirected artist similarity graph per Spec Section 5.1.3."""
    edges: dict[tuple[str, str], float] = {}
    top_set = set(top_names)

    # 1. Related artists (+3.0)
    for i in range(len(top_names)):
        u = top_names[i]
        mu = metas[u]
        for j in range(i + 1, len(top_names)):
            v = top_names[j]
            if _are_related(mu, metas[v]):
                _add_edge(edges, u, v, 3.0)

    # 2. Co-play sessions within 30 minutes (+1.0 each, capped at +3.0)
    session_events: list[tuple[int, str, list[str]]] = []
    for ev in library.events:
        song = library.songs.get(ev.song_id)
        if song is None or _is_inferred_short_play(ev, song):
            continue
        arts = [a for a in _song_unique_artists(song) if a in top_set]
        if arts:
            session_events.append((ev.played_at, ev.song_id, arts))

    session_events.sort(key=lambda item: (item[0], item[1]))
    coplay_counts: dict[tuple[str, str], int] = {}
    last_credited: dict[tuple[str, str], int] = {}

    n_events = len(session_events)
    for i in range(n_events):
        t_i, _, arts_i = session_events[i]
        for j in range(i + 1, n_events):
            t_j, _, arts_j = session_events[j]
            if t_j - t_i > SESSION_COPLAY_WINDOW_MS:
                break
            for a in arts_i:
                for b in arts_j:
                    if a == b:
                        continue
                    pair = (a, b) if a < b else (b, a)
                    prev = last_credited.get(pair)
                    if prev is None or (t_j - prev) > SESSION_COPLAY_WINDOW_MS:
                        coplay_counts[pair] = min(3, coplay_counts.get(pair, 0) + 1)
                        last_credited[pair] = t_j

    for (u, v), count in coplay_counts.items():
        _add_edge(edges, u, v, float(count))

    # 3. Fill missing coarse_genre via weighted graph neighbor voting before lang+genre edge
    inferred_genres: dict[str, str] = {}
    for name in top_names:
        if metas[name].coarse_genre is not None:
            continue
        votes: dict[str, float] = {}
        for other in top_names:
            if other == name or metas[other].coarse_genre is None:
                continue
            pair = (name, other) if name < other else (other, name)
            w = edges.get(pair, 0.0)
            if w > 0.0:
                g = metas[other].coarse_genre
                assert g is not None
                votes[g] = votes.get(g, 0.0) + w
        if votes:
            inferred_genres[name] = max(votes.items(), key=lambda kv: (kv[1], kv[0]))[0]
    for name, genre in inferred_genres.items():
        metas[name].coarse_genre = genre

    # 4. Same song language + same coarse Deezer genre (+1.5)
    for i in range(len(top_names)):
        u = top_names[i]
        mu = metas[u]
        if mu.coarse_genre is None:
            continue
        for j in range(i + 1, len(top_names)):
            v = top_names[j]
            mv = metas[v]
            if mu.language == mv.language and mu.coarse_genre == mv.coarse_genre:
                _add_edge(edges, u, v, 1.5)

    return edges


def _run_label_propagation(
    ordered_nodes: list[str],
    edges: dict[tuple[str, str], float],
) -> list[list[str]]:
    """Run deterministic seeded weighted label propagation and return grouped artist lists."""
    adj: dict[str, list[tuple[str, float]]] = {n: [] for n in ordered_nodes}
    for (u, v), w in sorted(edges.items()):
        if w > 0.0:
            adj[u].append((v, w))
            adj[v].append((u, w))
    for nbrs in adj.values():
        nbrs.sort(key=lambda item: item[0])

    labels = {node: idx for idx, node in enumerate(ordered_nodes)}

    for _ in range(MAX_LP_ITERATIONS):
        changed = False
        for u in ordered_nodes:
            nbrs = adj[u]
            if not nbrs:
                continue
            weight_by_label: dict[int, float] = {}
            for v, w in nbrs:
                lbl = labels[v]
                weight_by_label[lbl] = weight_by_label.get(lbl, 0.0) + w
            best_w = max(weight_by_label.values())
            best_labels = [
                lbl for lbl, total in weight_by_label.items() if abs(total - best_w) <= 1e-9
            ]
            chosen = labels[u] if labels[u] in best_labels else min(best_labels)
            if chosen != labels[u]:
                labels[u] = chosen
                changed = True
        if not changed:
            break

    groups: dict[int, list[str]] = {}
    for node in ordered_nodes:
        groups.setdefault(labels[node], []).append(node)
    return list(groups.values())


def _cluster_dominant_lang_genre(
    artists: list[str], metas: dict[str, _ArtistMeta]
) -> tuple[str, str | None]:
    lang_weights: dict[str, float] = {}
    genre_weights: dict[str, float] = {}
    for a in artists:
        m = metas[a]
        lang_weights[m.language] = lang_weights.get(m.language, 0.0) + m.score
        if m.coarse_genre:
            genre_weights[m.coarse_genre] = genre_weights.get(m.coarse_genre, 0.0) + m.score
    dom_lang = max(lang_weights.items(), key=lambda kv: (kv[1], kv[0]))[0]
    dom_genre = (
        max(genre_weights.items(), key=lambda kv: (kv[1], kv[0]))[0]
        if genre_weights
        else None
    )
    return dom_lang, dom_genre


def _cluster_similarity(
    src: _RawCluster,
    dst: _RawCluster,
    edges: dict[tuple[str, str], float],
    metas: dict[str, _ArtistMeta],
) -> tuple[float, float, float, str]:
    """Score affinity between two clusters for deterministic nearest-cluster merging."""
    edge_sum = 0.0
    for u in src.artists:
        for v in dst.artists:
            pair = (u, v) if u < v else (v, u)
            edge_sum += edges.get(pair, 0.0)
    avg_edge = edge_sum / max(1, len(src.artists) * len(dst.artists))

    lang_s, genre_s = _cluster_dominant_lang_genre(src.artists, metas)
    lang_d, genre_d = _cluster_dominant_lang_genre(dst.artists, metas)
    meta_affinity = 0.0
    if lang_s == lang_d:
        meta_affinity += 2.0
    elif {lang_s, lang_d} == {"zh", "ko"}:
        meta_affinity += 1.0
    if genre_s is not None and genre_s == genre_d:
        meta_affinity += 1.0

    return (avg_edge, meta_affinity, dst.raw_weight, dst.artists[0])


def _merge_and_cap_clusters(
    groups: list[list[str]],
    edges: dict[tuple[str, str], float],
    metas: dict[str, _ArtistMeta],
    max_mixes: int,
) -> list[_RawCluster]:
    """Merge clusters with <3 artists or <10% weight into nearest cluster, then cap count."""
    clusters = [
        _RawCluster(
            artists=sorted(g, key=lambda n: (-metas[n].score, n)),
            raw_weight=sum(metas[n].score for n in g),
        )
        for g in groups
        if g
    ]
    total_weight = sum(c.raw_weight for c in clusters)
    if total_weight <= 0.0:
        return clusters

    def _merge_idx_into_nearest(idx: int) -> None:
        src = clusters.pop(idx)
        target_idx = max(
            range(len(clusters)),
            key=lambda j: _cluster_similarity(src, clusters[j], edges, metas),
        )
        clusters[target_idx].artists = sorted(
            clusters[target_idx].artists + src.artists,
            key=lambda n: (-metas[n].score, n),
        )
        clusters[target_idx].raw_weight += src.raw_weight

    # Phase 1: merge under-sized (<3 artists) or low-weight (<10%) clusters
    while len(clusters) > 1:
        weak_indices = [
            i
            for i, c in enumerate(clusters)
            if len(c.artists) < MIN_CLUSTER_ARTISTS
            or (c.raw_weight / total_weight) < MIN_CLUSTER_WEIGHT_RATIO
        ]
        if not weak_indices:
            break
        smallest_idx = min(
            weak_indices,
            key=lambda i: (clusters[i].raw_weight, len(clusters[i].artists), clusters[i].artists[0]),
        )
        _merge_idx_into_nearest(smallest_idx)

    # Phase 2: cap at cfg.max_daily_mixes
    cap = max(1, int(max_mixes))
    while len(clusters) > cap:
        smallest_idx = min(
            range(len(clusters)),
            key=lambda i: (clusters[i].raw_weight, len(clusters[i].artists), clusters[i].artists[0]),
        )
        _merge_idx_into_nearest(smallest_idx)

    return clusters


def _map_cluster_fields(
    cluster_idx: int,
    raw: _RawCluster,
    total_weight: float,
    metas: dict[str, _ArtistMeta],
    song_scores: dict[str, float],
    cfg: AppConfig,
) -> TasteCluster:
    """Build a TasteCluster with language, bridge_genres key, display name, and top songs."""
    lang_weights: dict[str, float] = {}
    genre_weights: dict[str, float] = {}
    for norm in raw.artists:
        m = metas[norm]
        lang_weights[m.language] = lang_weights.get(m.language, 0.0) + m.score
        if m.coarse_genre:
            genre_weights[m.coarse_genre] = genre_weights.get(m.coarse_genre, 0.0) + m.score

    dom_lang = max(lang_weights.items(), key=lambda kv: (kv[1], kv[0]))[0]
    dom_genre = (
        max(genre_weights.items(), key=lambda kv: (kv[1], kv[0]))[0]
        if genre_weights
        else None
    )

    if dom_lang == "vi" and dom_genre == "rap/hip hop":
        primary_genre = "rap viet"
    elif dom_lang == "vi":
        primary_genre = "v-pop"
    elif dom_lang == "zh":
        primary_genre = "c-pop"
    elif dom_lang == "ko":
        primary_genre = "k-pop"
    else:
        primary_genre = "intl"

    secondary_asian = "ko" if dom_lang == "zh" else "zh"
    is_ck_mix = (
        dom_lang in {"zh", "ko"}
        and raw.raw_weight > 0.0
        and (lang_weights.get(secondary_asian, 0.0) / raw.raw_weight) >= 0.25
    )

    bridges = list(
        cfg.bridge_genres.get(primary_genre)
        or DEFAULT_BRIDGE_GENRES.get(primary_genre)
        or DEFAULT_BRIDGE_GENRES["intl"]
    )
    if is_ck_mix:
        sec_key = "k-pop" if primary_genre == "c-pop" else "c-pop"
        extra = cfg.bridge_genres.get(sec_key) or DEFAULT_BRIDGE_GENRES[sec_key]
        seen_b = set(bridges)
        for item in extra:
            if item not in seen_b:
                bridges.append(item)
                seen_b.add(item)

    if primary_genre == "rap viet":
        name = "Rap Việt"
    elif primary_genre == "v-pop":
        alt_share = (
            genre_weights.get("alternative", 0.0) / raw.raw_weight
            if raw.raw_weight > 0.0
            else 0.0
        )
        rnb_share = (
            genre_weights.get("r&b", 0.0) / raw.raw_weight
            if raw.raw_weight > 0.0
            else 0.0
        )
        if alt_share >= 0.15:
            name = "V-Pop & Indie"
        elif rnb_share >= 0.15:
            name = "V-Pop & R&B"
        else:
            name = "V-Pop"
    elif is_ck_mix:
        name = "C-Pop & K-Pop"
    elif primary_genre == "c-pop":
        name = "C-Pop"
    elif primary_genre == "k-pop":
        name = "K-Pop"
    else:
        if dom_genre == "rap/hip hop":
            name = "Hip-Hop & R&B"
        elif dom_genre == "jazz":
            name = "Jazz & Acoustic"
        elif dom_genre == "rock":
            name = "Rock & Alt"
        else:
            name = "Pop & Indie"

    artist_names = [metas[n].display_name for n in raw.artists]
    artist_ids: list[str] = []
    seen_ids: set[str] = set()
    for n in raw.artists:
        cid = metas[n].ytm_channel_id
        if cid and cid not in seen_ids:
            seen_ids.add(cid)
            artist_ids.append(cid)

    cluster_songs: list[str] = []
    seen_songs: set[str] = set()
    for n in raw.artists:
        for sid in metas[n].song_ids:
            if sid not in seen_songs:
                seen_songs.add(sid)
                cluster_songs.append(sid)
    cluster_songs.sort(key=lambda sid: (-song_scores.get(sid, 0.0), sid))

    weight = raw.raw_weight / total_weight if total_weight > 0.0 else 0.0
    return TasteCluster(
        id=f"cluster_{cluster_idx}",
        name=name,
        language=dom_lang,
        primary_genre=primary_genre,
        bridge_genres=bridges,
        weight=weight,
        artist_names=artist_names,
        artist_ids=artist_ids,
        top_song_ids=cluster_songs,
    )


async def build_taste_profile(
    library: LibraryData,
    cfg: AppConfig,
    deezer: DeezerClient,
    innertube: InnerTubeClient,
    now_ms: int,
) -> TasteProfile:
    """Build Stage 1 TasteProfile with completion/decay scoring, skip penalties, and clustering."""
    (
        song_scores,
        artist_scores,
        artist_penalties,
        heard_song_ids,
        hard_skip_song_ids,
        hard_ban_artists,
        artist_display_names,
        artist_titles,
        artist_ytm_ids,
        artist_song_ids,
    ) = _score_library(library, cfg, now_ms)

    eligible_artists = [
        norm
        for norm, score in sorted(
            artist_scores.items(), key=lambda kv: (-kv[1], kv[0])
        )
        if norm not in hard_ban_artists and score > 0.0
    ]
    top_artist_names = set(eligible_artists[:TOP_ARTIST_NAMES_CAP])

    if not eligible_artists:
        return TasteProfile(
            song_scores=song_scores,
            artist_scores=artist_scores,
            artist_penalties=artist_penalties,
            heard_song_ids=heard_song_ids,
            hard_skip_song_ids=hard_skip_song_ids,
            hard_ban_artists=hard_ban_artists,
            clusters=[],
            top_artist_names=top_artist_names,
        )

    clustering_artists = eligible_artists[:TOP_CLUSTERING_ARTISTS]
    metas: dict[str, _ArtistMeta] = {}
    for norm in clustering_artists:
        display = artist_display_names.get(norm, norm)
        titles = artist_titles.get(norm, [])
        valid_songs = sorted(
            [
                sid
                for sid in artist_song_ids.get(norm, [])
                if sid not in hard_skip_song_ids and song_scores.get(sid, 0.0) > 0.0
            ],
            key=lambda sid: (-song_scores.get(sid, 0.0), sid),
        )
        metas[norm] = _ArtistMeta(
            norm_name=norm,
            display_name=display,
            score=artist_scores[norm],
            language=detect_script_language(titles, display),
            coarse_genre=None,
            ytm_channel_id=artist_ytm_ids.get(norm),
            song_ids=valid_songs,
        )

    await asyncio.gather(
        *[_fetch_artist_meta(metas[n], deezer, innertube) for n in clustering_artists]
    )

    if len(clustering_artists) < COLD_START_MIN_ARTISTS:
        raw_clusters = [
            _RawCluster(
                artists=list(clustering_artists),
                raw_weight=sum(metas[n].score for n in clustering_artists),
            )
        ]
    else:
        edges = _build_similarity_graph(clustering_artists, metas, library)
        groups = _run_label_propagation(clustering_artists, edges)
        raw_clusters = _merge_and_cap_clusters(
            groups, edges, metas, cfg.max_daily_mixes
        )
        raw_clusters.sort(
            key=lambda c: (-c.raw_weight, c.artists[0] if c.artists else "")
        )

    total_weight = sum(c.raw_weight for c in raw_clusters)
    clusters = [
        _map_cluster_fields(idx, raw, total_weight, metas, song_scores, cfg)
        for idx, raw in enumerate(raw_clusters, start=1)
    ]

    return TasteProfile(
        song_scores=song_scores,
        artist_scores=artist_scores,
        artist_penalties=artist_penalties,
        heard_song_ids=heard_song_ids,
        hard_skip_song_ids=hard_skip_song_ids,
        hard_ban_artists=hard_ban_artists,
        clusters=clusters,
        top_artist_names=top_artist_names,
    )
