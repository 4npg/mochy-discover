"""Stage 2/3 track normalization, quality filtering, fuzzy matching, and YTM resolution."""

from __future__ import annotations

import difflib
import re
import unicodedata

from mochy_discover.clients.innertube import InnerTubeClient
from mochy_discover.config import AppConfig
from mochy_discover.db import StateStore
from mochy_discover.models import CandidateTrack, SongItem

MATCH_SCORE_THRESHOLD = 0.72
MISSING_DURATION_SCORE_THRESHOLD = 0.85
DURATION_TOLERANCE_SECS = 5
TRACK_MATCH_CACHE_TTL_DAYS = 30

_NON_WORD_RE = re.compile(r"[^\w\s]|_", re.UNICODE)
_BENIGN_PAREN_RE = re.compile(
    r"[\(\[]\s*(?:"
    r"official\s+(?:music\s+)?(?:audio|video|mv|lyric(?:\s+video)?|visualizer)"
    r"|official"
    r"|music\s+video|mv|audio|lyric(?:\s+video)?|lyrics|visualizer"
    r"|remaster(?:ed)?(?:\s*\d{4})?|\d{4}\s*remaster(?:ed)?"
    r"|explicit|clean|radio\s+edit|single\s+version|album\s+version"
    r"|hd|hq|4k"
    r"|(?:feat\.?|ft\.?|featuring|with)\s+[^)\]]+"
    r")\s*[\)\]]",
    re.IGNORECASE,
)
_BENIGN_TRAILING_RE = re.compile(
    r"\s*[-–—]\s*(?:"
    r"official\s+(?:music\s+)?(?:audio|video|mv|lyric(?:\s+video)?|visualizer)"
    r"|audio|lyric\s+video|remaster(?:ed)?(?:\s*\d{4})?"
    r")\s*$",
    re.IGNORECASE,
)


def normalize_text(s: str, strip_diacritics: bool = False) -> str:
    """Normalize track/artist text using Unicode NFKD/NFKC cleanup and punctuation folding."""
    if not s:
        return ""
    if strip_diacritics:
        decomposed = unicodedata.normalize("NFKD", s)
        no_marks = "".join(
            ch for ch in decomposed if unicodedata.category(ch) != "Mn"
        )
        # Vietnamese đ/Đ does not decompose under NFKD.
        folded = no_marks.replace("đ", "d").replace("Đ", "D")
        text = unicodedata.normalize("NFC", folded).lower()
    else:
        text = unicodedata.normalize("NFKC", s).lower()
    cleaned = _NON_WORD_RE.sub(" ", text)
    return " ".join(cleaned.split())


def strip_benign_editions(title: str) -> str:
    """Remove benign edition tags such as '(Official Audio)' without touching junk keywords."""
    cleaned = unicodedata.normalize("NFKC", title)
    cleaned = _BENIGN_PAREN_RE.sub(" ", cleaned)
    cleaned = _BENIGN_TRAILING_RE.sub("", cleaned)
    return " ".join(cleaned.split())


_strip_benign_editions = strip_benign_editions


def canonical_track_key(title: str, primary_artist: str) -> str:
    """Build a normalized `(title, primary_artist)` deduplication key across videoIds."""
    norm_title = normalize_text(strip_benign_editions(title), strip_diacritics=False)
    norm_artist = normalize_text(primary_artist, strip_diacritics=False)
    return f"{norm_title}::{norm_artist}"


def _compile_keyword_pattern(keyword: str) -> re.Pattern[str] | None:
    kw_norm = " ".join(unicodedata.normalize("NFKC", keyword).lower().split())
    if not kw_norm:
        return None
    parts = [re.escape(part) for part in kw_norm.split(" ")]
    return re.compile(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)", re.IGNORECASE)


def is_junk_track(
    title: str,
    music_video_type: str | None,
    exclude_keywords: list[str],
    seed_title: str | None = None,
) -> bool:
    """Return True if a candidate is UGC video or contains excluded edition keywords."""
    if music_video_type == "MUSIC_VIDEO_TYPE_UGC":
        return True

    title_norm = unicodedata.normalize("NFKC", title).lower()
    seed_norm = unicodedata.normalize("NFKC", seed_title).lower() if seed_title else ""

    for kw in exclude_keywords:
        pattern = _compile_keyword_pattern(kw)
        if pattern is None:
            continue
        if pattern.search(title_norm):
            if seed_norm and pattern.search(seed_norm):
                continue
            return True
    return False


def _pair_similarity(a: str, b: str) -> float:
    """Blend token F1 and difflib.SequenceMatcher ratio for two normalized strings."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    tokens_a = set(a.split())
    tokens_b = set(b.split())
    if not tokens_a or not tokens_b:
        return 0.0
    overlap = len(tokens_a & tokens_b)
    precision = overlap / len(tokens_b)
    recall = overlap / len(tokens_a)
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0
    seq = difflib.SequenceMatcher(None, a, b).ratio()
    return 0.5 * f1 + 0.5 * seq


def blended_similarity(a: str, b: str) -> float:
    """Compare strings preserving diacritics with a diacritics-stripped fallback."""
    exact_a = normalize_text(a, strip_diacritics=False)
    exact_b = normalize_text(b, strip_diacritics=False)
    exact_sim = _pair_similarity(exact_a, exact_b)

    folded_a = normalize_text(a, strip_diacritics=True)
    folded_b = normalize_text(b, strip_diacritics=True)
    folded_sim = _pair_similarity(folded_a, folded_b)
    return max(exact_sim, 0.92 * folded_sim)


_blended_similarity = blended_similarity


def track_artist_similarity(query_artist: str, artist_names: list[str]) -> float:
    """Score query artist against lead artist, individual credits, and joined string."""
    if not query_artist.strip() or not artist_names:
        return 0.0
    lead_sim = blended_similarity(query_artist, artist_names[0])
    other_best = max(
        (blended_similarity(query_artist, name) for name in artist_names[1:]),
        default=0.0,
    )
    joined_sim = (
        blended_similarity(query_artist, " ".join(artist_names))
        if len(artist_names) > 1
        else 0.0
    )
    return max(lead_sim, 0.95 * other_best, 0.95 * joined_sim)


def _artist_similarity(query_artist: str, candidate: SongItem) -> float:
    """Score query artist against candidate's lead artist, individual credits, and joined string."""
    return track_artist_similarity(
        query_artist, [ref.name for ref in candidate.artists]
    )


def score_match(
    query_title: str,
    query_artist: str,
    query_duration: int | None,
    candidate: SongItem,
) -> float:
    """Score title/artist similarity and enforce strict ±5s duration tolerance."""
    if (
        query_duration is not None
        and query_duration > 0
        and candidate.duration is not None
        and candidate.duration > 0
        and abs(query_duration - candidate.duration) > DURATION_TOLERANCE_SECS
    ):
        return 0.0

    clean_q_title = strip_benign_editions(query_title)
    clean_c_title = strip_benign_editions(candidate.title)
    title_sim = blended_similarity(clean_q_title, clean_c_title)
    artist_sim = _artist_similarity(query_artist, candidate)
    return 0.60 * title_sim + 0.40 * artist_sim


def _source_cache_key(candidate: CandidateTrack) -> str:
    if candidate.deezer_track_id is not None:
        return f"dz:{candidate.deezer_track_id}"
    return f"track:{canonical_track_key(candidate.title, candidate.artist)}"


def _passes_resolution_threshold(
    candidate: CandidateTrack, song: SongItem, score: float
) -> bool:
    has_both_durations = (
        candidate.duration_secs is not None
        and candidate.duration_secs > 0
        and song.duration is not None
        and song.duration > 0
    )
    min_score = (
        MATCH_SCORE_THRESHOLD
        if has_both_durations
        else MISSING_DURATION_SCORE_THRESHOLD
    )
    return score >= min_score


async def resolve_to_ytm(
    candidate: CandidateTrack,
    innertube: InnerTubeClient,
    store: StateStore,
    cfg: AppConfig,
    now_ms: int,
) -> SongItem | None:
    """Resolve a retrieval CandidateTrack to a clean, duration-matched YTM SongItem."""
    if candidate.song_item is not None:
        if is_junk_track(
            candidate.song_item.title,
            candidate.song_item.music_video_type,
            cfg.exclude_keywords,
            seed_title=candidate.seed_song_title,
        ):
            return None
        return candidate.song_item

    source_key = _source_cache_key(candidate)
    cached = store.get_track_match(
        source_key, now_ms, ttl_days=TRACK_MATCH_CACHE_TTL_DAYS
    )
    if cached is not None:
        cached_song = cached["song"]
        if not is_junk_track(
            cached_song.title,
            cached_song.music_video_type,
            cfg.exclude_keywords,
            seed_title=candidate.seed_song_title,
        ):
            cached_score = score_match(
                candidate.title,
                candidate.artist,
                candidate.duration_secs,
                cached_song,
            )
            if _passes_resolution_threshold(candidate, cached_song, cached_score):
                return cached_song

    query = f"{candidate.artist} {candidate.title}".strip()
    if not query:
        return None
    results = await innertube.search_songs(query, limit=10)

    best_song: SongItem | None = None
    best_rank: tuple[float, int, int] = (-1.0, -1, -1)
    best_score = 0.0

    for song in results:
        if is_junk_track(
            song.title,
            song.music_video_type,
            cfg.exclude_keywords,
            seed_title=candidate.seed_song_title,
        ):
            continue
        score = score_match(
            candidate.title, candidate.artist, candidate.duration_secs, song
        )
        if not _passes_resolution_threshold(candidate, song, score):
            continue
        rank = (
            score,
            1 if song.music_video_type == "MUSIC_VIDEO_TYPE_ATV" else 0,
            1 if song.album is not None else 0,
        )
        if rank > best_rank:
            best_rank = rank
            best_song = song
            best_score = score

    if best_song is None:
        return None

    store.set_track_match(source_key, best_song.id, best_song, best_score, now_ms)
    return best_song
