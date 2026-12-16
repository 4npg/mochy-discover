"""SQLite StateStore for API caches, track matches, novelty ledger, bandit arms, and staging."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mochy_discover.models import ManagedPlaylist, RankedTrack, SongItem

DAY_MS = 86_400_000
WEEK_MS = 7 * DAY_MS
DEFAULT_ALPHA = 2.0
DEFAULT_BETA = 2.0
WEEKLY_DECAY = 0.95


@dataclass(frozen=True, slots=True)
class StateSnapshot:
    """Read-only snapshot of persisted discovery state without creating or mutating state.db."""

    exists: bool
    pending_staged: bool
    last_refresh_date: str | None
    staged_playlists: list[ManagedPlaylist]
    arms: list[dict[str, Any]]
    arm_outcomes: dict[str, dict[str, int]]
    novelty_count: int
    injected_count: int


def _decode_staged_rows(rows: Iterable[sqlite3.Row]) -> list[ManagedPlaylist]:
    playlists: list[ManagedPlaylist] = []
    for r in rows:
        raw_tracks = json.loads(r["song_items_json"])
        tracks = [RankedTrack.from_dict(item) for item in raw_tracks]
        playlists.append(
            ManagedPlaylist(
                id=str(r["playlist_id"]),
                name=str(r["name"]),
                description=str(r["description"]),
                cover=str(r["cover"]),
                tracks=tracks,
                generated_at_ms=int(r["generated_at"]),
            )
        )
    return playlists


def _empty_state_snapshot() -> StateSnapshot:
    return StateSnapshot(
        exists=False,
        pending_staged=False,
        last_refresh_date=None,
        staged_playlists=[],
        arms=[],
        arm_outcomes={},
        novelty_count=0,
        injected_count=0,
    )


def read_state_snapshot(
    db_path: Path,
    novelty_window_days: int = 30,
    now_ms: int | None = None,
) -> StateSnapshot:
    """Read discovery state via SQLite ?mode=ro without creating state.db when absent."""
    effective_now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    db_file = Path(db_path)
    if not db_file.is_file():
        return _empty_state_snapshot()

    conn: sqlite3.Connection | None = None
    try:
        uri = f"{db_file.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }

        staged_playlists: list[ManagedPlaylist] = []
        pending_staged = False
        if "staged_playlists" in tables:
            staged_rows = conn.execute(
                """
                SELECT playlist_id, name, description, cover, song_items_json, generated_at, applied_at
                FROM staged_playlists
                ORDER BY sort_order ASC, playlist_id ASC
                """
            ).fetchall()
            staged_playlists = _decode_staged_rows(staged_rows)
            pending_staged = any(r["applied_at"] is None for r in staged_rows)

        last_refresh_date: str | None = None
        if "meta" in tables:
            meta_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_refresh_date'"
            ).fetchone()
            if meta_row is not None and meta_row["value"] is not None:
                last_refresh_date = str(meta_row["value"])

        arms: list[dict[str, Any]] = []
        if "bandit_arms" in tables:
            arm_rows = conn.execute(
                "SELECT arm_id, alpha, beta, updated_at FROM bandit_arms ORDER BY arm_id ASC"
            ).fetchall()
            arms = [
                {
                    "arm_id": str(r["arm_id"]),
                    "alpha": float(r["alpha"]),
                    "beta": float(r["beta"]),
                    "updated_at": int(r["updated_at"]),
                }
                for r in arm_rows
            ]

        arm_outcomes: dict[str, dict[str, int]] = {}
        novelty_count = 0
        if "recommended_history" in tables:
            out_rows = conn.execute(
                """
                SELECT arm, outcome, COUNT(*) AS cnt
                FROM recommended_history
                WHERE outcome IS NOT NULL
                GROUP BY arm, outcome
                """
            ).fetchall()
            for arm, outcome, cnt in out_rows:
                bucket = arm_outcomes.setdefault(
                    str(arm), {"liked": 0, "completed": 0, "skipped": 0}
                )
                out_str = str(outcome)
                count_val = int(cnt)
                if "liked" in out_str:
                    bucket["liked"] += count_val
                if "completed" in out_str:
                    bucket["completed"] += count_val
                if "skipped" in out_str:
                    bucket["skipped"] += count_val

            cutoff_ms = effective_now - int(novelty_window_days) * DAY_MS
            nov_row = conn.execute(
                "SELECT COUNT(DISTINCT video_id) AS cnt FROM recommended_history WHERE recommended_at >= ?",
                (cutoff_ms,),
            ).fetchone()
            if nov_row is not None:
                novelty_count = int(nov_row["cnt"])

        injected_count = 0
        if "injected_songs" in tables:
            inj_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM injected_songs"
            ).fetchone()
            if inj_row is not None:
                injected_count = int(inj_row["cnt"])

        return StateSnapshot(
            exists=True,
            pending_staged=pending_staged,
            last_refresh_date=last_refresh_date,
            staged_playlists=staged_playlists,
            arms=arms,
            arm_outcomes=arm_outcomes,
            novelty_count=novelty_count,
            injected_count=injected_count,
        )
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
        return _empty_state_snapshot()
    finally:
        if conn is not None:
            conn.close()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS api_cache (
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS track_matches (
    source_key TEXT PRIMARY KEY,
    video_id TEXT NOT NULL,
    song_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS recommended_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id TEXT NOT NULL,
    playlist_id TEXT NOT NULL,
    arm TEXT NOT NULL,
    reason TEXT NOT NULL,
    score REAL NOT NULL,
    recommended_at INTEGER NOT NULL,
    evaluated_at INTEGER,
    outcome TEXT
);

CREATE INDEX IF NOT EXISTS idx_recommended_history_vid_time
    ON recommended_history (video_id, recommended_at);

CREATE INDEX IF NOT EXISTS idx_recommended_history_eval_time
    ON recommended_history (evaluated_at, recommended_at);

CREATE TABLE IF NOT EXISTS bandit_arms (
    arm_id TEXT PRIMARY KEY,
    alpha REAL NOT NULL,
    beta REAL NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS staged_playlists (
    playlist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    cover TEXT NOT NULL,
    song_items_json TEXT NOT NULL,
    generated_at INTEGER NOT NULL,
    applied_at INTEGER,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS injected_songs (
    video_id TEXT PRIMARY KEY,
    first_injected_at INTEGER NOT NULL,
    last_referenced_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class StateStore:
    """SQLite-backed state store with WAL mode enabled."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.executescript(_SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # API Cache
    # ------------------------------------------------------------------

    def get_cache(self, key: str, now_ms: int) -> Any | None:
        row = self._conn.execute(
            "SELECT payload_json, expires_at FROM api_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if row is None or int(row["expires_at"]) <= now_ms:
            return None
        return json.loads(row["payload_json"])

    def set_cache(self, key: str, payload: Any, ttl_secs: int, now_ms: int) -> None:
        expires_at = now_ms + int(ttl_secs * 1000)
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO api_cache (cache_key, payload_json, fetched_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at
                """,
                (key, payload_json, now_ms, expires_at),
            )

    # ------------------------------------------------------------------
    # Track Matches
    # ------------------------------------------------------------------

    def get_track_match(
        self, source_key: str, now_ms: int, ttl_days: int = 30
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT video_id, song_json, confidence, updated_at
            FROM track_matches
            WHERE source_key = ?
            """,
            (source_key,),
        ).fetchone()
        if row is None:
            return None
        if int(row["updated_at"]) + ttl_days * DAY_MS <= now_ms:
            return None
        return {
            "video_id": str(row["video_id"]),
            "song": SongItem.from_mochy_dict(json.loads(row["song_json"])),
            "confidence": float(row["confidence"]),
            "updated_at": int(row["updated_at"]),
        }

    def set_track_match(
        self,
        source_key: str,
        video_id: str,
        song: SongItem,
        confidence: float,
        now_ms: int,
    ) -> None:
        song_json = json.dumps(song.to_mochy_dict(), ensure_ascii=False)
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO track_matches (source_key, video_id, song_json, confidence, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_key) DO UPDATE SET
                    video_id = excluded.video_id,
                    song_json = excluded.song_json,
                    confidence = excluded.confidence,
                    updated_at = excluded.updated_at
                """,
                (source_key, video_id, song_json, float(confidence), now_ms),
            )

    # ------------------------------------------------------------------
    # Recommendation History & Novelty Ledger
    # ------------------------------------------------------------------

    def record_recommendations(
        self, playlist_id: str, tracks: Iterable[RankedTrack], now_ms: int
    ) -> None:
        rows = [
            (
                t.song.id,
                playlist_id,
                t.arm_id,
                t.reason,
                float(t.score),
                now_ms,
            )
            for t in tracks
        ]
        if not rows:
            return
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO recommended_history
                    (video_id, playlist_id, arm, reason, score, recommended_at, evaluated_at, outcome)
                VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)
                """,
                rows,
            )

    def recent_recommended_ids(self, window_days: int, now_ms: int) -> set[str]:
        cutoff = now_ms - int(window_days) * DAY_MS
        rows = self._conn.execute(
            "SELECT DISTINCT video_id FROM recommended_history WHERE recommended_at >= ?",
            (cutoff,),
        ).fetchall()
        return {str(r["video_id"]) for r in rows}

    def unevaluated_recommendations(self, window_days: int, now_ms: int) -> list[dict[str, Any]]:
        cutoff = now_ms - int(window_days) * DAY_MS
        rows = self._conn.execute(
            """
            SELECT id, video_id, playlist_id, arm, reason, score, recommended_at
            FROM recommended_history
            WHERE evaluated_at IS NULL AND recommended_at >= ?
            ORDER BY id ASC
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_recommendation_evaluated(
        self, row_id: int, outcome: str, now_ms: int
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE recommended_history
                SET evaluated_at = ?, outcome = ?
                WHERE id = ?
                """,
                (now_ms, outcome, row_id),
            )

    # ------------------------------------------------------------------
    # Thompson Sampling Bandit Arms
    # ------------------------------------------------------------------

    def get_arm(self, arm_id: str) -> tuple[float, float]:
        row = self._conn.execute(
            "SELECT alpha, beta FROM bandit_arms WHERE arm_id = ?",
            (arm_id,),
        ).fetchone()
        if row is None:
            return (DEFAULT_ALPHA, DEFAULT_BETA)
        return (float(row["alpha"]), float(row["beta"]))

    def update_arm(self, arm_id: str, alpha: float, beta: float, now_ms: int) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO bandit_arms (arm_id, alpha, beta, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(arm_id) DO UPDATE SET
                    alpha = excluded.alpha,
                    beta = excluded.beta,
                    updated_at = excluded.updated_at
                """,
                (arm_id, float(alpha), float(beta), now_ms),
            )

    def apply_feedback_updates(
        self,
        evaluated_rows: Iterable[tuple[int, str]],
        arm_updates: dict[str, tuple[float, float]],
        now_ms: int,
    ) -> None:
        """Atomically mark evaluated recommendations and persist updated bandit arms."""
        eval_params = [(now_ms, outcome, int(row_id)) for row_id, outcome in evaluated_rows]
        arm_params = [
            (arm_id, float(alpha), float(beta), now_ms)
            for arm_id, (alpha, beta) in arm_updates.items()
        ]
        if not eval_params and not arm_params:
            return
        with self._conn:
            if eval_params:
                self._conn.executemany(
                    """
                    UPDATE recommended_history
                    SET evaluated_at = ?, outcome = ?
                    WHERE id = ?
                    """,
                    eval_params,
                )
            if arm_params:
                self._conn.executemany(
                    """
                    INSERT INTO bandit_arms (arm_id, alpha, beta, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(arm_id) DO UPDATE SET
                        alpha = excluded.alpha,
                        beta = excluded.beta,
                        updated_at = excluded.updated_at
                    """,
                    arm_params,
                )

    def all_arms(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT arm_id, alpha, beta, updated_at FROM bandit_arms ORDER BY arm_id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def decay_arms_if_due(self, now_ms: int) -> bool:
        """Apply weekly 0.95 decay toward Beta(2, 2) prior when 7 days have elapsed."""
        last_raw = self._get_meta("last_bandit_decay_ms")
        if last_raw is None:
            self._set_meta("last_bandit_decay_ms", str(now_ms))
            return False

        last_ms = int(last_raw)
        if now_ms - last_ms < WEEK_MS:
            return False

        with self._conn:
            self._conn.execute(
                """
                UPDATE bandit_arms
                SET alpha = ? + (alpha - ?) * ?,
                    beta = ? + (beta - ?) * ?,
                    updated_at = ?
                """,
                (
                    DEFAULT_ALPHA,
                    DEFAULT_ALPHA,
                    WEEKLY_DECAY,
                    DEFAULT_BETA,
                    DEFAULT_BETA,
                    WEEKLY_DECAY,
                    now_ms,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO meta (key, value) VALUES ('last_bandit_decay_ms', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(now_ms),),
            )
        return True

    # ------------------------------------------------------------------
    # Staged Playlists
    # ------------------------------------------------------------------

    def save_staged_playlists(
        self, playlists: list[ManagedPlaylist], now_ms: int
    ) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM staged_playlists")
            for idx, pl in enumerate(playlists):
                tracks_json = json.dumps(
                    [t.to_dict() for t in pl.tracks], ensure_ascii=False
                )
                gen_at = pl.generated_at_ms or now_ms
                self._conn.execute(
                    """
                    INSERT INTO staged_playlists
                        (playlist_id, name, description, cover, song_items_json, generated_at, applied_at, sort_order)
                    VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        pl.id,
                        pl.name,
                        pl.description,
                        pl.cover,
                        tracks_json,
                        gen_at,
                        idx,
                    ),
                )

    def load_staged_playlists(self) -> list[ManagedPlaylist]:
        rows = self._conn.execute(
            """
            SELECT playlist_id, name, description, cover, song_items_json, generated_at
            FROM staged_playlists
            ORDER BY sort_order ASC, playlist_id ASC
            """
        ).fetchall()
        return _decode_staged_rows(rows)

    def has_pending_staged(self) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM staged_playlists WHERE applied_at IS NULL LIMIT 1"
        ).fetchone()
        return row is not None

    def mark_staged_applied(self, now_ms: int) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE staged_playlists SET applied_at = ? WHERE applied_at IS NULL",
                (now_ms,),
            )

    # ------------------------------------------------------------------
    # Injected Songs Ledger (for Reference-Safe GC)
    # ------------------------------------------------------------------

    def record_injected_songs(self, video_ids: Iterable[str], now_ms: int) -> None:
        rows = [(vid, now_ms, now_ms) for vid in video_ids]
        if not rows:
            return
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO injected_songs (video_id, first_injected_at, last_referenced_at)
                VALUES (?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    last_referenced_at = excluded.last_referenced_at
                """,
                rows,
            )

    def all_injected_song_ids(self) -> set[str]:
        rows = self._conn.execute("SELECT video_id FROM injected_songs").fetchall()
        return {str(r["video_id"]) for r in rows}

    def remove_injected_songs(self, video_ids: Iterable[str]) -> None:
        ids = [(vid,) for vid in video_ids]
        if not ids:
            return
        with self._conn:
            self._conn.executemany(
                "DELETE FROM injected_songs WHERE video_id = ?",
                ids,
            )

    # ------------------------------------------------------------------
    # Meta helpers
    # ------------------------------------------------------------------

    def _get_meta(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else None

    def _set_meta(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def last_refresh_date(self) -> str | None:
        return self._get_meta("last_refresh_date")

    def set_last_refresh_date(self, date_str: str) -> None:
        self._set_meta("last_refresh_date", date_str)
