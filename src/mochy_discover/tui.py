"""Lightweight interactive ASCII/Unicode terminal dashboard for mochy-discover."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.cells import cell_len, chop_cells, set_cell_size
from rich.console import Console

from mochy_discover import __version__
from mochy_discover.config import MANAGED_PLAYLIST_IDS, AppConfig, load_config
from mochy_discover.db import read_state_snapshot
from mochy_discover.mcp_client import McpError, McpUnavailableError, MochyMcpClient
from mochy_discover.mochy_io import load_library, probe_mochy_status
from mochy_discover.models import (
    ManagedPlaylist,
    RankedTrack,
    TasteCluster,
)

TAB_LABELS: tuple[tuple[int, str], ...] = (
    (1, "Playlists"),
    (2, "Clusters & Bandit"),
    (3, "Explain"),
    (4, "Bridges & Config"),
)

_ASCII_PUNCT_MAP = str.maketrans(
    {
        "·": "-",
        "•": "*",
        "—": "-",
        "–": "-",
        "→": "->",
        "▶": ">",
        "…": "...",
    }
)


@dataclass(frozen=True, slots=True)
class _BoxPalette:
    tl: str
    tr: str
    bl: str
    br: str
    dh: str
    sh: str
    dv: str
    sv: str
    ml: str
    mr: str
    mt: str
    mb: str
    cursor: str
    dot: str
    arrow: str


_ASCII_BOX = _BoxPalette(
    tl="+",
    tr="+",
    bl="+",
    br="+",
    dh="=",
    sh="-",
    dv="|",
    sv="|",
    ml="+",
    mr="+",
    mt="+",
    mb="+",
    cursor=">",
    dot="-",
    arrow="->",
)

_UNICODE_BOX = _BoxPalette(
    tl="╔",
    tr="╗",
    bl="╚",
    br="╝",
    dh="═",
    sh="─",
    dv="║",
    sv="│",
    ml="╠",
    mr="╣",
    mt="┬",
    mb="┴",
    cursor="▶",
    dot="·",
    arrow="→",
)


@dataclass(slots=True)
class TuiState:
    """In-memory snapshot rendered by `render_dashboard` and mutated by `run_tui`."""

    data_dir: Path = field(default_factory=lambda: Path("."))
    config: AppConfig = field(default_factory=AppConfig)
    mochy_running: bool = False
    mcp_connected: bool = False
    sync_staged: bool = False
    last_refresh_date: str | None = None
    playlists: list[ManagedPlaylist] = field(default_factory=list)
    clusters: list[TasteCluster] = field(default_factory=list)
    bandit_arms: list[dict[str, Any]] = field(default_factory=list)
    novelty_count: int = 0
    library_stats: dict[str, int] = field(default_factory=dict)
    active_tab: int = 1
    selected_playlist_idx: int = 0
    selected_track_idx: int = 0
    scroll_offset: int = 0
    status_message: str = ""


def _clean_text(text: str, *, ascii_only: bool) -> str:
    nfc = unicodedata.normalize("NFC", str(text))
    flattened = " ".join(nfc.splitlines()).strip()
    if ascii_only:
        flattened = flattened.translate(_ASCII_PUNCT_MAP)
    return flattened


def _fit_cell(text: str, target: int, *, ascii_only: bool = False, ellipsis: str = "...") -> str:
    """Pad or truncate `text` so both `cell_len` and `len` fit strictly within `target`."""
    if target <= 0:
        return ""
    cleaned = _clean_text(text, ascii_only=ascii_only)
    if cell_len(cleaned) <= target and len(cleaned) <= target:
        return cleaned + " " * (target - cell_len(cleaned))

    if target <= len(ellipsis):
        cropped = set_cell_size(cleaned, target)
        while len(cropped) > target:
            cropped = cropped[:-1]
        return cropped + " " * max(0, target - cell_len(cropped))

    ell_w = cell_len(ellipsis)
    trimmed = set_cell_size(cleaned, max(0, target - ell_w)).rstrip()
    candidate = f"{trimmed}{ellipsis}"
    if cell_len(candidate) > target:
        candidate = set_cell_size(candidate, target)
    while len(candidate) > target:
        candidate = candidate[:-1]
    return candidate + " " * max(0, target - cell_len(candidate))


def _wrap_cell(
    text: str,
    line_width: int,
    max_lines: int,
    *,
    ascii_only: bool = False,
) -> list[str]:
    """Word-wrap `text` into at most `max_lines` lines, each fitted to `line_width`."""
    if max_lines <= 0 or line_width <= 0:
        return []
    cleaned = _clean_text(text, ascii_only=ascii_only)
    if not cleaned:
        return [_fit_cell("", line_width, ascii_only=ascii_only) for _ in range(max_lines)]

    words = cleaned.split(" ")
    lines: list[str] = []
    current = ""
    idx = 0
    while idx < len(words):
        word = words[idx]
        candidate = word if not current else f"{current} {word}"
        if cell_len(candidate) <= line_width and len(candidate) <= line_width:
            current = candidate
            idx += 1
            continue
        if not current:
            # Single long word on empty line: hard-fit if last line, else split on cell boundaries.
            if len(lines) == max_lines - 1:
                lines.append(_fit_cell(" ".join(words[idx:]), line_width, ascii_only=ascii_only))
                current = ""
                break
            pieces = chop_cells(word, line_width)
            chunk = pieces[0] if pieces else ""
            if not chunk:
                chunk = word[:1]
            lines.append(_fit_cell(chunk, line_width, ascii_only=ascii_only))
            rest = word[len(chunk) :]
            words[idx] = rest if rest else ""
            if not words[idx]:
                idx += 1
            continue

        if len(lines) == max_lines - 1:
            remainder = " ".join([current, *words[idx:]])
            lines.append(_fit_cell(remainder, line_width, ascii_only=ascii_only))
            current = ""
            break
        lines.append(_fit_cell(current, line_width, ascii_only=ascii_only))
        current = ""

    if current and len(lines) < max_lines:
        lines.append(_fit_cell(current, line_width, ascii_only=ascii_only))
    while len(lines) < max_lines:
        lines.append(_fit_cell("", line_width, ascii_only=ascii_only))
    return lines[:max_lines]


def layer_short_tag(layer: str, is_familiar: bool) -> str:
    """Return compact 4-char source badge for TUI/CLI tables."""
    if is_familiar or layer == "familiar":
        return "fam "
    if layer == "bridge":
        return "brdg"
    if layer == "fresh":
        return "new "
    if layer == "same_eco":
        return "2hop"
    return (layer or "unk ")[:4].ljust(4)


def _playlist_new_pct(playlist: ManagedPlaylist) -> int:
    if not playlist.tracks:
        return 0
    new_count = sum(1 for t in playlist.tracks if not t.is_familiar)
    return round(100.0 * new_count / len(playlist.tracks))


def _selected_playlist(state: TuiState) -> ManagedPlaylist | None:
    if not state.playlists:
        return None
    idx = max(0, min(state.selected_playlist_idx, len(state.playlists) - 1))
    return state.playlists[idx]


def _selected_track_index(state: TuiState, playlist: ManagedPlaylist | None) -> int:
    if playlist is None or not playlist.tracks:
        return 0
    return max(0, min(state.selected_track_idx, len(playlist.tracks) - 1))


def _derive_clusters_from_playlists(
    playlists: list[ManagedPlaylist], cfg: AppConfig
) -> list[TasteCluster]:
    """Synthesize lightweight cluster summaries from staged Daily Mix playlists (zero network)."""
    mix_pls = [pl for pl in playlists if pl.id != MANAGED_PLAYLIST_IDS[0]]
    if not mix_pls:
        return []
    total_tracks = sum(max(1, len(pl.tracks)) for pl in mix_pls)
    clusters: list[TasteCluster] = []
    for idx, pl in enumerate(mix_pls, start=1):
        name = pl.name
        if "·" in name:
            name = name.split("·", 1)[1].strip()
        elif "-" in name and name.lower().startswith("daily mix"):
            name = name.split("-", 1)[1].strip()

        lowered = name.lower()
        if "rap" in lowered:
            primary_genre = "rap viet"
            lang = "vi"
        elif "v-pop" in lowered or "viet" in lowered:
            primary_genre = "v-pop"
            lang = "vi"
        elif "c-pop" in lowered:
            primary_genre = "c-pop"
            lang = "zh"
        elif "k-pop" in lowered:
            primary_genre = "k-pop"
            lang = "ko"
        else:
            primary_genre = "intl"
            lang = "en"

        artists: list[str] = []
        seen_a: set[str] = set()
        for t in pl.tracks:
            if t.is_familiar and t.song.artists:
                aname = t.song.artists[0].name
                if aname and aname not in seen_a:
                    seen_a.add(aname)
                    artists.append(aname)
        if not artists and pl.description and "và các nghệ sĩ" in pl.description:
            raw_part = pl.description.split("và các nghệ sĩ", 1)[0]
            artists = [a.strip() for a in raw_part.split(",") if a.strip()]

        cid = f"cluster_{idx}"
        for t in pl.tracks:
            if t.cluster_id and t.cluster_id != "library":
                cid = t.cluster_id
                break

        clusters.append(
            TasteCluster(
                id=cid,
                name=name,
                language=lang,
                primary_genre=primary_genre,
                bridge_genres=list(cfg.bridge_genres.get(primary_genre, [])),
                weight=max(1, len(pl.tracks)) / total_tracks,
                artist_names=artists[:5],
                artist_ids=[],
                top_song_ids=[t.song.id for t in pl.tracks[:5]],
            )
        )
    return clusters


def read_arm_outcome_counts(db_path: Path) -> dict[str, dict[str, int]]:
    """Read-only summary of Bandit outcome counts from recommended_history."""
    try:
        return read_state_snapshot(Path(db_path)).arm_outcomes
    except (OSError, sqlite3.Error, ValueError):
        return {}


def _flush_pending_keys() -> None:
    """Drain queued keypresses buffered during blocking TUI operations."""
    if sys.platform == "win32":
        try:
            import msvcrt
        except ImportError:
            return
        kbhit = getattr(msvcrt, "kbhit", None)
        getwch = getattr(msvcrt, "getwch", None)
        if not callable(kbhit) or not callable(getwch):
            return
        for _ in range(256):
            try:
                if not kbhit():
                    break
                getwch()
            except OSError:
                break
        return
    try:
        import termios

        if sys.stdin.isatty():
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except (ImportError, OSError, ValueError, AttributeError):
        pass


def load_tui_state(
    data_dir: Path,
    *,
    prev: TuiState | None = None,
) -> TuiState:
    """Assemble local runtime state for the TUI/status view without network calls."""
    base_dir = Path(data_dir)
    cfg = load_config(base_dir)
    mochy_status = probe_mochy_status(
        cfg.mochy_library_path.parent, saved_exe=cfg.mochy_exe_path
    )
    mcp_connected = MochyMcpClient().is_available()

    db_path = base_dir / "state.db"
    now_ms = int(time.time() * 1000)
    snapshot = read_state_snapshot(db_path, cfg.novelty_window_days, now_ms)
    sync_staged = snapshot.pending_staged
    last_refresh = snapshot.last_refresh_date
    staged_playlists = snapshot.staged_playlists
    arms = snapshot.arms
    novelty_count = snapshot.novelty_count

    arm_outcomes = snapshot.arm_outcomes
    for arm in arms:
        arm["outcomes"] = arm_outcomes.get(str(arm["arm_id"]), {})

    from mochy_discover.engine.pipeline import load_active_playlists

    library_stats: dict[str, int] = {}
    playlists = list(staged_playlists)
    if cfg.mochy_library_path.exists():
        try:
            library = load_library(cfg.mochy_library_path)
            library_stats = {
                "songs": len(library.songs),
                "events": len(library.events),
                "skips": len(library.skips),
                "playlists": len(library.playlists),
            }
            playlists = load_active_playlists(
                base_dir,
                cfg,
                staged_playlists=staged_playlists,
                library=library,
            )
        except (OSError, ValueError):
            library_stats = {}

    clusters = _derive_clusters_from_playlists(playlists, cfg)

    active_tab = prev.active_tab if prev is not None else 1
    sel_pl = prev.selected_playlist_idx if prev is not None else 0
    sel_tr = prev.selected_track_idx if prev is not None else 0
    scroll = prev.scroll_offset if prev is not None else 0
    msg = prev.status_message if prev is not None else ""

    if playlists:
        sel_pl = max(0, min(sel_pl, len(playlists) - 1))
        tracks = playlists[sel_pl].tracks
        sel_tr = max(0, min(sel_tr, len(tracks) - 1)) if tracks else 0
    else:
        sel_pl = 0
        sel_tr = 0

    return TuiState(
        data_dir=base_dir,
        config=cfg,
        mochy_running=mochy_status.running,
        mcp_connected=mcp_connected,
        sync_staged=sync_staged,
        last_refresh_date=last_refresh,
        playlists=playlists,
        clusters=clusters,
        bandit_arms=arms,
        novelty_count=novelty_count,
        library_stats=library_stats,
        active_tab=active_tab,
        selected_playlist_idx=sel_pl,
        selected_track_idx=sel_tr,
        scroll_offset=scroll,
        status_message=msg,
    )


def _render_tab1_playlists(
    state: TuiState,
    width: int,
    box: _BoxPalette,
    *,
    ascii_only: bool,
) -> list[str]:
    """Render 12-row two-column Playlists & Selected Tracks view."""
    left_w = max(10, (width - 3) // 2)
    right_w = max(10, (width - 3) - left_w)
    left_in = max(6, left_w - 2)
    right_in = max(6, right_w - 2)

    date_str = state.last_refresh_date or "none"
    left_rows: list[str] = [
        f"TODAY'S PLAYLISTS ({date_str})",
        "",
    ]

    if state.playlists:
        sel_pl_idx = max(0, min(state.selected_playlist_idx, len(state.playlists) - 1))
        for idx, pl in enumerate(state.playlists[:4]):
            cur = box.cursor if idx == sel_pl_idx else " "
            pct = _playlist_new_pct(pl)
            suffix = f"{len(pl.tracks):2d} trk ({pct:3d}%)"
            name_w = max(6, left_in - 2 - 1 - len(suffix))
            short_name = _fit_cell(pl.name, name_w, ascii_only=ascii_only)
            left_rows.append(f"{cur} {short_name} {suffix}")
    else:
        left_rows.append("  (no playlists yet; press [r])")

    while len(left_rows) < 7:
        left_rows.append("")

    if state.clusters:
        cl_summary = " ".join(
            f"{c.name.split()[0]}({round(c.weight * 100)}%)" for c in state.clusters[:3]
        )
        left_rows.extend(
            _wrap_cell(f"CLUSTERS: {cl_summary}", left_in, 2, ascii_only=ascii_only)
        )
    else:
        left_rows.append("CLUSTERS: (run [r] Refresh)")
        left_rows.append("")

    left_rows.append(
        f"NOVELTY: {state.novelty_count} blocked ({state.config.novelty_window_days}d)"
    )
    if state.library_stats:
        left_rows.append(
            f"LIBRARY: {state.library_stats.get('songs', 0)} songs, "
            f"{state.library_stats.get('events', 0)} plays"
        )
    else:
        left_rows.append("LIBRARY: (not loaded)")

    while len(left_rows) < 12:
        left_rows.append("")
    left_rows = left_rows[:12]

    selected_pl = _selected_playlist(state)
    right_rows: list[str] = []
    if selected_pl is None:
        right_rows.append("SELECTED: (none)")
        right_rows.append("#  Track - Artist               Src")
        right_rows.append("   No tracks available.")
        while len(right_rows) < 12:
            right_rows.append("")
    else:
        right_rows.append(f"SELECTED: {selected_pl.name} ({len(selected_pl.tracks)})")
        tag_len = 6
        title_col = max(8, right_in - 4 - 1 - tag_len)
        right_rows.append(
            f" #  {_fit_cell('Track - Artist', title_col, ascii_only=ascii_only)} Src   "
        )
        tracks = selected_pl.tracks
        sel_tr_idx = _selected_track_index(state, selected_pl)
        visible_slots = 8
        if not tracks:
            right_rows.append("   (playlist is empty)")
            while len(right_rows) < 10:
                right_rows.append("")
            why_lines = ["Why: (no track selected)", ""]
        else:
            start = max(0, min(sel_tr_idx - visible_slots // 2, max(0, len(tracks) - visible_slots)))
            end = min(len(tracks), start + visible_slots)
            for idx in range(start, end):
                tr = tracks[idx]
                artist = tr.song.artists[0].name if tr.song.artists else "Unknown"
                marker = box.cursor if idx == sel_tr_idx else " "
                num = f"{idx + 1:02d}"
                label = _fit_cell(f"{tr.song.title} - {artist}", title_col, ascii_only=ascii_only)
                tag = f"[{layer_short_tag(tr.layer, tr.is_familiar)}]"
                right_rows.append(f"{marker}{num} {label} {tag}")
            while len(right_rows) < 10:
                right_rows.append("")

            sel_tr = tracks[sel_tr_idx]
            why_lines = _wrap_cell(
                f"Why #{sel_tr_idx + 1:02d}: {sel_tr.reason or sel_tr.layer}",
                right_in,
                2,
                ascii_only=ascii_only,
            )
        right_rows.extend(why_lines)

    right_rows = right_rows[:12]
    top_div = f"{box.ml}{box.sh * left_w}{box.mt}{box.sh * right_w}{box.mr}"
    bot_div = f"{box.ml}{box.sh * left_w}{box.mb}{box.sh * right_w}{box.mr}"

    lines = [top_div]
    for l_raw, r_raw in zip(left_rows, right_rows):
        l_cell = _fit_cell(l_raw, left_in, ascii_only=ascii_only)
        r_cell = _fit_cell(r_raw, right_in, ascii_only=ascii_only)
        lines.append(f"{box.dv} {l_cell} {box.sv} {r_cell} {box.dv}")
    lines.append(bot_div)
    return lines


def _render_tab2_clusters_bandit(
    state: TuiState,
    width: int,
    box: _BoxPalette,
    *,
    ascii_only: bool,
) -> list[str]:
    """Render 12-row Clusters & Bandit Arms view."""
    inner = max(10, width - 4)
    rows: list[str] = [
        f"TASTE CLUSTERS ({len(state.clusters)})",
        "Cluster              Weight  Lang  Genre      Top Artists",
    ]
    if state.clusters:
        for cl in state.clusters[:3]:
            cname = _fit_cell(cl.name, 20, ascii_only=ascii_only)
            wt = f"{cl.weight * 100:5.1f}%"
            lang = _fit_cell(cl.language, 4, ascii_only=ascii_only)
            genre = _fit_cell(cl.primary_genre, 9, ascii_only=ascii_only)
            artists = ", ".join(cl.artist_names[:3]) or "-"
            rem_w = max(6, inner - 20 - 1 - 6 - 2 - 4 - 2 - 9 - 2)
            rows.append(
                f"{cname} {wt}  {lang}  {genre}  {_fit_cell(artists, rem_w, ascii_only=ascii_only)}"
            )
    else:
        rows.append("  (no taste clusters available yet - run [r] Refresh)")

    while len(rows) < 5:
        rows.append("")

    rows.append("")
    rows.append("THOMPSON SAMPLING BANDIT ARMS (Prior Beta 2.0/2.0)")
    rows.append(f"{'Arm ID':<31}  {'Alpha':>5}  {'Beta':>6}  {'Win%':>6}  Outcomes")
    if state.bandit_arms:
        arms = state.bandit_arms
        offset = max(0, min(state.scroll_offset, max(0, len(arms) - 4)))
        for arm in arms[offset : offset + 4]:
            aid = _fit_cell(str(arm["arm_id"]), 31, ascii_only=ascii_only)
            alpha = float(arm["alpha"])
            beta = float(arm["beta"])
            win_pct = (100.0 * alpha / (alpha + beta)) if (alpha + beta) > 0 else 50.0
            outcomes = arm.get("outcomes") or {}
            if outcomes:
                out_str = (
                    f"L:{outcomes.get('liked', 0)} C:{outcomes.get('completed', 0)} "
                    f"S:{outcomes.get('skipped', 0)}"
                )
            else:
                out_str = f"+{max(0.0, alpha - 2.0):.1f}/-{max(0.0, beta - 2.0):.1f}"
            rows.append(f"{aid}  {alpha:5.2f}  {beta:6.2f}  {win_pct:5.1f}%  {out_str}")
    else:
        rows.append("  (no bandit observations yet)")

    while len(rows) < 12:
        rows.append("")

    top_div = f"{box.ml}{box.sh * (width - 2)}{box.mr}"
    lines = [top_div]
    for r in rows[:12]:
        lines.append(f"{box.dv} {_fit_cell(r, inner, ascii_only=ascii_only)} {box.dv}")
    lines.append(top_div)
    return lines


def _render_tab3_explain(
    state: TuiState,
    width: int,
    box: _BoxPalette,
    *,
    ascii_only: bool,
) -> list[str]:
    """Render 12-row Explain Track Reasons view."""
    inner = max(10, width - 4)
    pl = _selected_playlist(state)
    rows: list[str] = []

    if pl is None:
        rows.append("EXPLAIN: (no playlist available - run [r] Refresh)")
        rows.append(" #  Track - Artist               Src   Score  BPM   Reason")
        while len(rows) < 12:
            rows.append("")
    else:
        rows.append(
            f"EXPLAIN: {pl.name} ({len(pl.tracks)} tracks) [j/k: track, h/l: list]"
        )
        rows.append(f" #  {_fit_cell('Track - Artist', 27, ascii_only=ascii_only)} Src   Score  BPM   Reason")
        tracks = pl.tracks
        sel_idx = _selected_track_index(state, pl)
        visible = 7
        if not tracks:
            rows.append("    (playlist is empty)")
            while len(rows) < 12:
                rows.append("")
        else:
            start = max(0, min(sel_idx - visible // 2, max(0, len(tracks) - visible)))
            end = min(len(tracks), start + visible)
            reason_w = max(8, inner - (1 + 2 + 1 + 27 + 1 + 4 + 2 + 5 + 2 + 4 + 2))
            for idx in range(start, end):
                tr = tracks[idx]
                cur = box.cursor if idx == sel_idx else " "
                artist = tr.song.artists[0].name if tr.song.artists else "Unknown"
                ta = _fit_cell(f"{tr.song.title} - {artist}", 27, ascii_only=ascii_only)
                tag = layer_short_tag(tr.layer, tr.is_familiar)
                bpm_s = f"{int(round(tr.bpm)):>4d}" if tr.bpm is not None else "   -"
                rsn = _fit_cell(tr.reason or "-", reason_w, ascii_only=ascii_only)
                rows.append(f"{cur}{idx + 1:02d} {ta} {tag}  {tr.score:5.3f}  {bpm_s}  {rsn}")
            while len(rows) < 9:
                rows.append("")
            rows.append("")
            sel = tracks[sel_idx]
            sel_artist = ", ".join(a.name for a in sel.song.artists) or "Unknown"
            rows.append(
                f"#{sel_idx + 1:02d}: {sel.song.title} - {sel_artist} | arm={sel.arm_id} | score={sel.score:.3f}"
            )
            rows.append(f"Reason: {sel.reason or sel.layer}")

    top_div = f"{box.ml}{box.sh * (width - 2)}{box.mr}"
    lines = [top_div]
    for r in rows[:12]:
        lines.append(f"{box.dv} {_fit_cell(r, inner, ascii_only=ascii_only)} {box.dv}")
    lines.append(top_div)
    return lines


def _build_tab4_rows(
    state: TuiState,
    width: int,
    box: _BoxPalette,
    *,
    ascii_only: bool,
) -> list[str]:
    """Build full list of unwrapped/wrapped content rows for Tab 4 (Bridges & Config)."""
    inner = max(10, width - 4)
    cfg = state.config
    lw = cfg.layer_weights
    exe_str = str(cfg.mochy_exe_path.name) if cfg.mochy_exe_path is not None else "auto"
    all_rows: list[str] = [
        f"DATA DIR : {state.data_dir}",
        f"LIBRARY  : {cfg.mochy_library_path} (exe: {exe_str})",
        (
            f"TUNING   : size={cfg.playlist_size} mixes={cfg.max_daily_mixes} "
            f"new={cfg.mix_novelty_ratio:.0%} win={cfg.novelty_window_days}d | "
            f"W={lw.get('same_eco', 0.60):.2f}/{lw.get('bridge', 0.30):.2f}/{lw.get('fresh', 0.10):.2f}"
        ),
        f"BLOCKED  : {', '.join(cfg.blocked_artists) if cfg.blocked_artists else '(none)'}",
        "BRIDGE GENRES:",
    ]
    indent_w = 13 + len(box.arrow) + 1
    cont_prefix = " " * indent_w
    for genre, bridges in cfg.bridge_genres.items():
        first_prefix = f"  {genre:<10} {box.arrow} "
        body = ", ".join(bridges) if bridges else "(none)"
        wrapped = _wrap_cell(body, max(10, inner - len(first_prefix)), 4, ascii_only=ascii_only)
        # Keep only non-empty wrapped lines (at least 1)
        non_empty = [ln.rstrip() for ln in wrapped if ln.strip()] or [""]
        all_rows.append(f"{first_prefix}{non_empty[0]}")
        for cont in non_empty[1:]:
            all_rows.append(f"{cont_prefix}{cont}")

    all_rows.append(
        f"EXCLUDE KW ({len(cfg.exclude_keywords)}): {', '.join(cfg.exclude_keywords[:8])}"
    )
    return all_rows


def _max_scroll_offset(state: TuiState, width: int, *, ascii_only: bool) -> int:
    """Return the maximum valid vertical `scroll_offset` for the active tab."""
    if state.active_tab == 2:
        return max(0, len(state.bandit_arms) - 4)
    if state.active_tab == 4:
        w = max(24, int(width))
        box = _ASCII_BOX if ascii_only else _UNICODE_BOX
        all_rows = _build_tab4_rows(state, w, box, ascii_only=ascii_only)
        return max(0, len(all_rows) - 12)
    return 0


def _render_tab4_config(
    state: TuiState,
    width: int,
    box: _BoxPalette,
    *,
    ascii_only: bool,
) -> list[str]:
    """Render 12-row Bridges & Config view with wrapped bridge lists."""
    inner = max(10, width - 4)
    all_rows = _build_tab4_rows(state, width, box, ascii_only=ascii_only)

    max_scroll = max(0, len(all_rows) - 12)
    offset = max(0, min(state.scroll_offset, max_scroll))
    visible = all_rows[offset : offset + 12]
    while len(visible) < 12:
        visible.append("")

    top_div = f"{box.ml}{box.sh * (width - 2)}{box.mr}"
    lines = [top_div]
    for r in visible:
        lines.append(f"{box.dv} {_fit_cell(r, inner, ascii_only=ascii_only)} {box.dv}")
    lines.append(top_div)
    return lines


def render_dashboard(state: TuiState, width: int = 80, ascii_only: bool = False) -> str:
    """Render the full 4-tab terminal dashboard strictly fitting within `width` cells/chars."""
    w = max(24, int(width))
    box = _ASCII_BOX if ascii_only else _UNICODE_BOX
    inner = w - 4

    mochy_badge = "RUNNING" if state.mochy_running else "STOPPED"
    mcp_badge = "CONNECTED" if state.mcp_connected else "OFF"
    sync_badge = "STAGED" if state.sync_staged else "SYNCED"
    header_text = (
        f"MOCHY DISCOVER v{__version__}  "
        f"Mochy: [{mochy_badge}]  MCP: [{mcp_badge}]  Sync: [{sync_badge}]"
    )

    active_tab = state.active_tab if state.active_tab in (1, 2, 3, 4) else 1
    tab_parts: list[str] = []
    for num, label in TAB_LABELS:
        if num == active_tab:
            tab_parts.append(f"{box.cursor}[{num}] {label}<")
        else:
            tab_parts.append(f"[{num}] {label}")
    tab_line = "  ".join(tab_parts)

    top_border = f"{box.tl}{box.dh * (w - 2)}{box.tr}"
    hdr_sep = f"{box.ml}{box.dh * (w - 2)}{box.mr}"
    bot_border = f"{box.bl}{box.dh * (w - 2)}{box.br}"

    lines: list[str] = [
        top_border,
        f"{box.dv} {_fit_cell(header_text, inner, ascii_only=ascii_only)} {box.dv}",
        hdr_sep,
        f"{box.dv} {_fit_cell(tab_line, inner, ascii_only=ascii_only)} {box.dv}",
    ]

    if active_tab == 1:
        lines.extend(_render_tab1_playlists(state, w, box, ascii_only=ascii_only))
    elif active_tab == 2:
        lines.extend(_render_tab2_clusters_bandit(state, w, box, ascii_only=ascii_only))
    elif active_tab == 3:
        lines.extend(_render_tab3_explain(state, w, box, ascii_only=ascii_only))
    else:
        lines.extend(_render_tab4_config(state, w, box, ascii_only=ascii_only))

    toast = state.status_message or "Ready. Keys: [1-4] tabs, [j/k] move, [h/l] switch, [q] quit."
    hotkeys = "[r] Refresh  [a] Apply+Restart  [p] Play(MCP)  [m] Smart Radio  [q] Quit"
    lines.append(f"{box.dv} {_fit_cell(f'Status: {toast}', inner, ascii_only=ascii_only)} {box.dv}")
    lines.append(f"{box.dv} {_fit_cell(hotkeys, inner, ascii_only=ascii_only)} {box.dv}")
    lines.append(bot_border)
    return "\n".join(lines)


def _read_key() -> str:
    """Read a single keypress synchronously, handling Windows arrow escape prefixes."""
    if sys.platform == "win32":
        import msvcrt

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            ext = msvcrt.getwch()
            return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT"}.get(ext, "")
        if ch == "\x1b":
            return "ESC"
        return ch

    if not sys.stdin.isatty():
        line = sys.stdin.readline()
        return line[:1] if line else "q"

    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x1b":
            next1 = sys.stdin.read(1)
            if next1 == "[":
                next2 = sys.stdin.read(1)
                return {"A": "UP", "B": "DOWN", "D": "LEFT", "C": "RIGHT"}.get(next2, "")
            return "ESC"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _present_frame(console: Console, frame: str) -> None:
    """Clear terminal and print the rendered dashboard frame."""
    console.clear()
    console.print(frame, markup=False, highlight=False, soft_wrap=True)


def _should_use_ascii(ascii_only: bool) -> bool:
    if ascii_only:
        return True
    encoding = (getattr(sys.stdout, "encoding", None) or "").lower()
    return "utf" not in encoding


def run_tui(data_dir: Path, ascii_only: bool = False) -> int:
    """Run the interactive 4-tab terminal dashboard until the user quits."""
    from mochy_discover.engine.pipeline import (
        run_apply_staged,
        run_play_playlist,
        run_refresh,
        run_smart_radio,
    )

    base_dir = Path(data_dir)
    use_ascii = _should_use_ascii(ascii_only)
    console = Console(
        file=sys.stdout,
        highlight=False,
        markup=False,
        emoji=False,
        no_color=use_ascii,
    )
    state = load_tui_state(base_dir)

    while True:
        term_cols = shutil.get_terminal_size((80, 24)).columns
        render_w = max(60, min(term_cols, 120)) if term_cols >= 60 else max(40, term_cols)
        max_scroll = _max_scroll_offset(state, render_w, ascii_only=use_ascii)
        state.scroll_offset = max(0, min(state.scroll_offset, max_scroll))
        frame = render_dashboard(state, width=render_w, ascii_only=use_ascii)
        _present_frame(console, frame)

        key = _read_key()
        if not key:
            continue
        low = key.lower() if len(key) == 1 else key

        if low in ("q", "\x03", "\x1b", "ESC"):
            return 0
        if key in ("1", "2", "3", "4"):
            state.active_tab = int(key)
            state.scroll_offset = 0
            continue
        if key == "\t":
            state.active_tab = (state.active_tab % 4) + 1
            state.scroll_offset = 0
            continue

        if key in ("UP", "k"):
            if state.active_tab == 1 and state.playlists:
                state.selected_playlist_idx = (state.selected_playlist_idx - 1) % len(state.playlists)
                state.selected_track_idx = 0
            elif state.active_tab == 3:
                pl = _selected_playlist(state)
                if pl and pl.tracks:
                    state.selected_track_idx = (state.selected_track_idx - 1) % len(pl.tracks)
            else:
                state.scroll_offset = max(0, min(state.scroll_offset, max_scroll) - 1)
            continue

        if key in ("DOWN", "j"):
            if state.active_tab == 1 and state.playlists:
                state.selected_playlist_idx = (state.selected_playlist_idx + 1) % len(state.playlists)
                state.selected_track_idx = 0
            elif state.active_tab == 3:
                pl = _selected_playlist(state)
                if pl and pl.tracks:
                    state.selected_track_idx = (state.selected_track_idx + 1) % len(pl.tracks)
            else:
                state.scroll_offset = min(max_scroll, state.scroll_offset + 1)
            continue

        if key in ("LEFT", "h", "["):
            if state.active_tab == 1:
                pl = _selected_playlist(state)
                if pl and pl.tracks:
                    state.selected_track_idx = (state.selected_track_idx - 1) % len(pl.tracks)
            elif state.playlists:
                state.selected_playlist_idx = (state.selected_playlist_idx - 1) % len(state.playlists)
                state.selected_track_idx = 0
            continue

        if key in ("RIGHT", "l", "]"):
            if state.active_tab == 1:
                pl = _selected_playlist(state)
                if pl and pl.tracks:
                    state.selected_track_idx = (state.selected_track_idx + 1) % len(pl.tracks)
            elif state.playlists:
                state.selected_playlist_idx = (state.selected_playlist_idx + 1) % len(state.playlists)
                state.selected_track_idx = 0
            continue

        if low == "r":
            state.status_message = "Running discovery refresh..."
            _present_frame(console, render_dashboard(state, width=render_w, ascii_only=use_ascii))
            try:
                res = asyncio.run(run_refresh(base_dir))
                state.status_message = res.message
            except Exception as exc:
                state.status_message = f"Error: {exc}"
            finally:
                _flush_pending_keys()
            state = load_tui_state(base_dir, prev=state)
            continue

        if low == "a":
            state.status_message = "Applying staged playlists..."
            _present_frame(console, render_dashboard(state, width=render_w, ascii_only=use_ascii))
            try:
                _, msg = run_apply_staged(base_dir, restart=True)
                state.status_message = msg
            except Exception as exc:
                state.status_message = f"Error: {exc}"
            finally:
                _flush_pending_keys()
            state = load_tui_state(base_dir, prev=state)
            continue

        if low == "p":
            pl = _selected_playlist(state)
            target = pl.id if pl is not None else "daily"
            try:
                _, msg = run_play_playlist(base_dir, target=target)
                state.status_message = msg
            except (McpUnavailableError, McpError, OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
                state.status_message = f"Error: {exc}"
            finally:
                _flush_pending_keys()
            state = load_tui_state(base_dir, prev=state)
            continue

        if low == "m":
            state.status_message = "Generating Smart Radio via MCP..."
            _present_frame(console, render_dashboard(state, width=render_w, ascii_only=use_ascii))
            try:
                _, msg = asyncio.run(run_smart_radio(base_dir))
                state.status_message = msg
            except (McpUnavailableError, McpError, FileNotFoundError, RuntimeError, ValueError) as exc:
                state.status_message = f"Error: {exc}"
            except Exception as exc:
                state.status_message = f"Error: {exc}"
            finally:
                _flush_pending_keys()
            state = load_tui_state(base_dir, prev=state)
            continue
