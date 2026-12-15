"""Stage 3 Thompson Sampling bandit feedback evaluation and arm sampling."""

from __future__ import annotations

import random

from mochy_discover.db import StateStore
from mochy_discover.engine.taste import _is_inferred_short_play, infer_all_skips
from mochy_discover.mochy_io import LibraryData
from mochy_discover.models import LibrarySong, PlayEvent, SkipEvent

FEEDBACK_WINDOW_DAYS = 14
COMPLETED_PLAY_RATIO = 0.60
COMPLETED_PLAY_MIN_MS = 90_000
ALPHA_COMPLETED_BONUS = 1.0
ALPHA_LIKED_BONUS = 1.5
BETA_SKIP_PENALTY = 1.0


def _is_bandit_completed_play(ev: PlayEvent, song: LibrarySong | None) -> bool:
    """Return True if a PlayEvent qualifies as completed (>=60% or >=90s)."""
    if ev.play_time is not None and ev.play_time > 0:
        if ev.play_time >= COMPLETED_PLAY_MIN_MS:
            return True
        if song is not None and song.item.duration is not None and song.item.duration > 0:
            return (ev.play_time / (song.item.duration * 1000.0)) >= COMPLETED_PLAY_RATIO
        return False

    if (
        ev.play_time is None
        and song is not None
        and song.play_count > 0
        and song.item.duration is not None
        and song.item.duration > 0
        and song.listened_ms > 0
    ):
        avg_ms = song.listened_ms / song.play_count
        return (
            avg_ms >= COMPLETED_PLAY_MIN_MS
            or (avg_ms / (song.item.duration * 1000.0)) >= COMPLETED_PLAY_RATIO
        )
    return False


def evaluate_feedback(
    library: LibraryData, store: StateStore, now_ms: int
) -> dict[str, int]:
    """Apply weekly decay and idempotently evaluate 14d recommendation feedback."""
    decayed = store.decay_arms_if_due(now_ms)
    rows = store.unevaluated_recommendations(
        window_days=FEEDBACK_WINDOW_DAYS, now_ms=now_ms
    )
    if not rows:
        return {
            "evaluated": 0,
            "liked": 0,
            "completed": 0,
            "skipped": 0,
            "decayed": int(decayed),
        }

    events_by_song: dict[str, list[PlayEvent]] = {}
    for ev in library.events:
        events_by_song.setdefault(ev.song_id, []).append(ev)

    skips_by_song: dict[str, list[SkipEvent]] = {}
    for sk in library.skips:
        skips_by_song.setdefault(sk.song_id, []).append(sk)

    skipped_song_ids_14d, _ = infer_all_skips(
        library, now_ms, window_days=FEEDBACK_WINDOW_DAYS
    )

    arm_cache: dict[str, tuple[float, float]] = {}
    dirty_arms: set[str] = set()
    evaluated_rows: list[tuple[int, str]] = []
    evaluated_count = 0
    liked_count = 0
    completed_count = 0
    skipped_count = 0

    for row in rows:
        row_id = int(row["id"])
        video_id = str(row["video_id"])
        arm_id = str(row["arm"])
        recommended_at = int(row["recommended_at"])
        song = library.songs.get(video_id)

        liked = (
            song is not None
            and song.liked_at is not None
            and song.liked_at >= recommended_at
        )
        completed = any(
            ev.played_at >= recommended_at and _is_bandit_completed_play(ev, song)
            for ev in events_by_song.get(video_id, ())
        )
        skipped = False
        if not (liked or completed) and video_id in skipped_song_ids_14d:
            has_desktop_skip = any(
                sk.at >= recommended_at for sk in skips_by_song.get(video_id, ())
            )
            has_short_play = any(
                ev.played_at >= recommended_at and _is_inferred_short_play(ev, song)
                for ev in events_by_song.get(video_id, ())
            )
            skipped = has_desktop_skip or has_short_play

        if not (liked or completed or skipped):
            continue

        if arm_id not in arm_cache:
            arm_cache[arm_id] = store.get_arm(arm_id)
        alpha, beta = arm_cache[arm_id]

        if liked or completed:
            if completed:
                alpha += ALPHA_COMPLETED_BONUS
                completed_count += 1
            if liked:
                alpha += ALPHA_LIKED_BONUS
                liked_count += 1
            if liked and completed:
                outcome = "liked+completed"
            elif liked:
                outcome = "liked"
            else:
                outcome = "completed"
        else:
            beta += BETA_SKIP_PENALTY
            skipped_count += 1
            outcome = "skipped"

        arm_cache[arm_id] = (alpha, beta)
        dirty_arms.add(arm_id)
        evaluated_rows.append((row_id, outcome))
        evaluated_count += 1

    arm_updates = {arm_id: arm_cache[arm_id] for arm_id in dirty_arms}
    store.apply_feedback_updates(evaluated_rows, arm_updates, now_ms)

    return {
        "evaluated": evaluated_count,
        "liked": liked_count,
        "completed": completed_count,
        "skipped": skipped_count,
        "decayed": int(decayed),
    }


def sample_arm(store: StateStore, arm_id: str, rng: random.Random) -> float:
    """Draw a Thompson Sampling score from Beta(alpha, beta) for arm_id."""
    alpha, beta = store.get_arm(arm_id)
    return rng.betavariate(max(0.01, alpha), max(0.01, beta))
