"""Strict 3-tier human-artist verification gate for ranked recommendation tracks."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from mochy_discover.clients.deezer import DeezerClient
from mochy_discover.clients.itunes import ITunesClient, ITunesSearchResult
from mochy_discover.config import VALID_HUMAN_FILTER_MODES, AppConfig
from mochy_discover.engine.matcher import (
    blended_similarity,
    is_junk_track,
    strip_benign_editions,
    track_artist_similarity,
)
from mochy_discover.engine.taste import (
    TasteProfile,
    detect_script_language,
    normalize_artist_name,
)
from mochy_discover.models import RankedTrack

TITLE_MATCH_THRESHOLD = 0.80
ARTIST_MATCH_THRESHOLD = 0.85
GENRE_SUFFIX_FAN_FLOOR = 200
STANDARD_RELAXED_FAN_CAP = 10

BUILTIN_AI_KEYWORDS: tuple[str, ...] = (
    "suno",
    "udio",
    "ai cover",
    "ai version",
    "ai generated",
    "ai music",
    "ai song",
    "ai vocal",
    "ai remix",
    "made with ai",
    "nhạc ai",
    "nhac ai",
)

EXACT_GENRE_ARTIST_NAMES: frozenset[str] = frozenset(
    {
        "v-ballad",
        "v-pop",
        "r&b viet",
        "rap viet",
        "c-pop",
        "k-pop",
        "indie viet",
        "acoustic viet",
        "lo-fi pop viet",
        "chill rap viet",
        "lofi chill",
        "chill beats",
        "melodic rap viet",
        "lofi hip-hop",
        "lo-fi hip-hop",
    }
)

GENRE_SUFFIX_TOKENS: tuple[str, ...] = (
    " r&b",
    " ballad",
    " lofi",
    " lo-fi",
    " acoustic",
    " beats",
    " chill",
)


def _normalize_for_keyword(text: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFKC", text)).lower()


def _compile_ai_keyword_pattern(keyword: str) -> re.Pattern[str]:
    kw_norm = " ".join(_normalize_for_keyword(keyword).split())
    parts = [re.escape(part) for part in kw_norm.split(" ")]
    return re.compile(r"(?<!\w)" + r"[\s-]+".join(parts) + r"(?!\w)", re.IGNORECASE)


_BUILTIN_AI_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    _compile_ai_keyword_pattern(kw) for kw in BUILTIN_AI_KEYWORDS
)
_ITUNES_ARTIST_SPLIT_RE = re.compile(
    r",\s*|\s+(?:&|feat\.?|ft\.?|featuring|with|x)\s+",
    re.IGNORECASE,
)


@dataclass(slots=True)
class VerificationReport:
    """Outcome summary returned by :func:`verify_ranked_tracks`."""

    verified: list[RankedTrack]
    dropped_counts: dict[str, int]
    itunes_circuit_broken: bool
    verified_unheard_count: int


def _matches_builtin_ai_keyword(text: str) -> bool:
    if not text:
        return False
    norm = _normalize_for_keyword(text)
    return any(pattern.search(norm) is not None for pattern in _BUILTIN_AI_PATTERNS)


def _has_ai_signal(track: RankedTrack) -> bool:
    song = track.song
    if _matches_builtin_ai_keyword(song.title):
        return True
    if song.album is not None and _matches_builtin_ai_keyword(song.album.name):
        return True
    for ref in song.artists:
        if _matches_builtin_ai_keyword(ref.name):
            return True
        if normalize_artist_name(ref.name) in EXACT_GENRE_ARTIST_NAMES:
            return True
    return False


def _safe_nonneg_int(value: Any) -> int:
    """Coerce Deezer numeric stat fields safely, treating None/bool/invalid values as 0."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _split_itunes_artists(raw_artist: str) -> list[str]:
    """Split an iTunes artistName collaboration string without breaking 'R&B'."""
    parts = [part.strip() for part in _ITUNES_ARTIST_SPLIT_RE.split(raw_artist) if part.strip()]
    return parts or [raw_artist]


def _is_spam_farm_profile(profile: dict[str, Any]) -> bool:
    nb_fan = _safe_nonneg_int(profile.get("nb_fan"))
    nb_album = _safe_nonneg_int(profile.get("nb_album"))
    if nb_fan == 0 and nb_album >= 5:
        return True
    return nb_album >= 40 and nb_album > max(20, nb_fan * 2)


def _deezer_item_artists(item: dict[str, Any]) -> list[str]:
    names: list[str] = []
    artist_obj = item.get("artist")
    if isinstance(artist_obj, dict):
        lead = str(artist_obj.get("name") or "").strip()
        if lead:
            names.append(lead)
    for contrib in item.get("contributors") or []:
        if isinstance(contrib, dict):
            cname = str(contrib.get("name") or "").strip()
            if cname and cname not in names:
                names.append(cname)
    return names


def _itunes_matches_track(
    result: ITunesSearchResult, artist_names: list[str], clean_title: str
) -> bool:
    if result.status != "hit":
        return False
    clean_artists = [name.strip() for name in artist_names if name and name.strip()]
    if not clean_artists:
        return False
    lead_artist = clean_artists[0]
    joined_artists = " ".join(clean_artists)
    for item in result.results:
        if not isinstance(item, dict):
            continue
        raw_title = str(item.get("trackName") or item.get("trackCensoredName") or "").strip()
        raw_artist = str(item.get("artistName") or "").strip()
        if not raw_title or not raw_artist:
            continue
        title_sim = blended_similarity(clean_title, strip_benign_editions(raw_title))
        if title_sim < TITLE_MATCH_THRESHOLD:
            continue
        parsed_itunes_artists = _split_itunes_artists(raw_artist)
        artist_sim = max(
            track_artist_similarity(lead_artist, parsed_itunes_artists),
            track_artist_similarity(joined_artists, [raw_artist]),
        )
        if artist_sim >= ARTIST_MATCH_THRESHOLD:
            return True
    return False


def _merge_profile_stats(
    details: dict[str, Any] | None, fallback: dict[str, Any]
) -> dict[str, Any] | None:
    if isinstance(details, dict):
        merged = dict(details)
        if "nb_fan" not in merged and "nb_fan" in fallback:
            merged["nb_fan"] = fallback["nb_fan"]
        if "nb_album" not in merged and "nb_album" in fallback:
            merged["nb_album"] = fallback["nb_album"]
        return merged
    if "nb_fan" in fallback and "nb_album" in fallback:
        return fallback
    return None


async def _resolve_deezer_artist_profile(
    lead_artist: str,
    norm_lead: str,
    clean_title: str,
    deezer: DeezerClient,
    *,
    resolved_cache: dict[str, dict[str, Any]],
    details_cache: dict[int, dict[str, Any] | None],
    search_artist_cache: dict[str, dict[str, Any] | None],
) -> dict[str, Any] | None:
    if norm_lead in resolved_cache:
        return resolved_cache[norm_lead]

    async def _fetch_details(artist_id: int) -> dict[str, Any] | None:
        if artist_id not in details_cache:
            details_cache[artist_id] = await deezer.artist_details(artist_id)
        return details_cache[artist_id]

    query = f"{lead_artist} {clean_title}".strip()
    if query:
        tracks = await deezer.search_tracks(query, limit=5)
        best_score = -1.0
        best_artist_obj: dict[str, Any] | None = None
        best_artist_id: int | None = None

        for item in tracks:
            if not isinstance(item, dict):
                continue
            item_title = str(item.get("title") or item.get("title_short") or "").strip()
            item_artists = _deezer_item_artists(item)
            if not item_title or not item_artists:
                continue
            title_sim = blended_similarity(clean_title, strip_benign_editions(item_title))
            artist_sim = track_artist_similarity(lead_artist, item_artists)
            if title_sim < TITLE_MATCH_THRESHOLD or artist_sim < ARTIST_MATCH_THRESHOLD:
                continue
            artist_obj = item.get("artist")
            if not isinstance(artist_obj, dict) or artist_obj.get("id") is None:
                continue
            try:
                aid = int(artist_obj["id"])
            except (TypeError, ValueError):
                continue
            combined = title_sim + artist_sim
            if combined > best_score:
                best_score = combined
                best_artist_obj = artist_obj
                best_artist_id = aid

        if best_artist_id is not None and best_artist_obj is not None:
            details = await _fetch_details(best_artist_id)
            profile = _merge_profile_stats(details, best_artist_obj)
            if profile is not None:
                resolved_cache[norm_lead] = profile
                return profile

    if norm_lead not in search_artist_cache:
        search_artist_cache[norm_lead] = await deezer.search_artist(lead_artist)
    found = search_artist_cache[norm_lead]
    if not isinstance(found, dict):
        return None
    if normalize_artist_name(str(found.get("name") or "")) != norm_lead:
        return None

    found_id = found.get("id")
    if found_id is None:
        profile = found if ("nb_fan" in found and "nb_album" in found) else None
    else:
        try:
            details = await _fetch_details(int(found_id))
        except (TypeError, ValueError):
            details = None
        profile = _merge_profile_stats(details, found)

    if profile is not None:
        resolved_cache[norm_lead] = profile
    return profile


def _record_drop(dropped_counts: dict[str, int], reason: str) -> None:
    dropped_counts[reason] = dropped_counts.get(reason, 0) + 1


async def verify_ranked_tracks(
    ranked: list[RankedTrack],
    taste: TasteProfile,
    cfg: AppConfig,
    deezer: DeezerClient,
    itunes: ITunesClient,
    *,
    target_unheard_count: int,
    max_consecutive_itunes_errors: int = 3,
) -> VerificationReport:
    """Filter ranked tracks through the 3-tier human-artist verification pipeline."""
    mode = str(cfg.human_filter_mode or "strict").strip().lower()
    if mode not in VALID_HUMAN_FILTER_MODES:
        mode = "strict"

    blocked: set[str] = set(taste.hard_ban_artists) | {
        normalize_artist_name(a) for a in cfg.blocked_artists if normalize_artist_name(a)
    }

    verified: list[RankedTrack] = []
    dropped_counts: dict[str, int] = {}
    verified_unheard_count = 0

    resolved_artist_cache: dict[str, dict[str, Any]] = {}
    artist_details_cache: dict[int, dict[str, Any] | None] = {}
    search_artist_cache: dict[str, dict[str, Any] | None] = {}

    error_threshold = max(1, int(max_consecutive_itunes_errors))
    consecutive_itunes_errors = 0
    itunes_circuit_broken = False

    async def _verify_itunes(
        artist_names_for_track: list[str], song_title: str, clean_title: str
    ) -> tuple[bool, str]:
        nonlocal consecutive_itunes_errors, itunes_circuit_broken

        lead = artist_names_for_track[0]
        term = f"{lead} {clean_title}".strip()
        if not term:
            return False, "itunes_unverified"

        lang = detect_script_language([song_title], lead)
        primary_country, secondary_country = ("VN", "US") if lang == "vi" else ("US", "VN")

        async def _query(country: str) -> ITunesSearchResult:
            nonlocal consecutive_itunes_errors, itunes_circuit_broken
            was_broken = itunes_circuit_broken
            res = await itunes.search_songs(
                term,
                country=country,
                limit=5,
                cache_only=was_broken,
            )
            if not was_broken:
                if res.status == "error":
                    consecutive_itunes_errors += 1
                    if consecutive_itunes_errors >= error_threshold:
                        itunes_circuit_broken = True
                else:
                    consecutive_itunes_errors = 0
            return res

        for country in (primary_country, secondary_country):
            res = await _query(country)
            if res.status == "hit":
                if _itunes_matches_track(res, artist_names_for_track, clean_title):
                    return True, ""
                return False, "itunes_unverified"
            if res.status == "error":
                return (
                    False,
                    "itunes_circuit_breaker" if itunes_circuit_broken else "itunes_unverified",
                )
            # res.status == "miss": continue to secondary storefront once.
        return False, "itunes_unverified"

    for track in ranked:
        song = track.song
        artist_names = [a.name.strip() for a in song.artists if a.name and a.name.strip()]
        norm_artists = [normalize_artist_name(n) for n in artist_names if normalize_artist_name(n)]

        # Tier 1 baseline: blocked artists + junk/exclude keywords (runs in all modes).
        if set(norm_artists) & blocked:
            _record_drop(dropped_counts, "blocked_artist")
            continue
        if is_junk_track(song.title, song.music_video_type, cfg.exclude_keywords):
            _record_drop(dropped_counts, "junk_track")
            continue

        is_familiar = bool(track.is_familiar or (song.id in taste.heard_song_ids))

        if mode == "off":
            verified.append(track)
            if not is_familiar:
                verified_unheard_count += 1
            continue

        # Tier 1 AI & exact-genre-artist rules (independent of user's config.exclude_keywords).
        if _has_ai_signal(track):
            _record_drop(dropped_counts, "ai_keyword")
            continue

        # Familiar tracks pass after Tier 1 without hitting Deezer or iTunes.
        if is_familiar:
            verified.append(track)
            continue

        # Stop verifying excess unheard tracks once quota is met.
        if verified_unheard_count >= max(0, int(target_unheard_count)):
            continue

        if not artist_names or not norm_artists:
            _record_drop(dropped_counts, "deezer_unverified")
            continue

        lead_artist = artist_names[0]
        norm_lead = norm_artists[0]
        clean_title = strip_benign_editions(song.title)
        is_positive_library = (
            taste.artist_scores.get(norm_lead, 0.0) > 0.0 and norm_lead not in blocked
        )
        has_genre_suffix = any(norm_lead.endswith(suffix) for suffix in GENRE_SUFFIX_TOKENS)

        # Tier 2: Deezer profile & spam-farm check.
        profile = await _resolve_deezer_artist_profile(
            lead_artist,
            norm_lead,
            clean_title,
            deezer,
            resolved_cache=resolved_artist_cache,
            details_cache=artist_details_cache,
            search_artist_cache=search_artist_cache,
        )

        if profile is not None:
            if _is_spam_farm_profile(profile):
                _record_drop(dropped_counts, "deezer_spam_farm")
                continue

            nb_fan = _safe_nonneg_int(profile.get("nb_fan"))
            if has_genre_suffix:
                suffix_floor = max(int(cfg.min_artist_fans), GENRE_SUFFIX_FAN_FLOOR)
                if nb_fan < suffix_floor:
                    _record_drop(dropped_counts, "deezer_unverified")
                    continue

            if mode == "strict":
                if not is_positive_library and nb_fan < int(cfg.min_artist_fans):
                    _record_drop(dropped_counts, "deezer_unverified")
                    continue
            else:
                # "standard" mode: short-circuit Tier 3 when Deezer passes non-farm & relaxed floor.
                relaxed_fans = min(STANDARD_RELAXED_FAN_CAP, int(cfg.min_artist_fans))
                if has_genre_suffix or is_positive_library or nb_fan >= relaxed_fans:
                    verified.append(track)
                    verified_unheard_count += 1
                    continue
        elif mode == "strict":
            _record_drop(dropped_counts, "deezer_unverified")
            continue

        # Tier 3: Apple iTunes cross-verification.
        ok, drop_reason = await _verify_itunes(
            artist_names or [lead_artist], song.title, clean_title
        )
        if ok:
            verified.append(track)
            verified_unheard_count += 1
        else:
            _record_drop(dropped_counts, drop_reason)

    return VerificationReport(
        verified=verified,
        dropped_counts=dropped_counts,
        itunes_circuit_broken=itunes_circuit_broken,
        verified_unheard_count=verified_unheard_count,
    )
