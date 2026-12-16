"""CLI entrypoint and subcommand dispatch for mochy-discover."""

from __future__ import annotations

import argparse
import asyncio
import math
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from mochy_discover import __version__
from mochy_discover.config import (
    MANAGED_PLAYLIST_IDS,
    VALID_HUMAN_FILTER_MODES,
    AppConfig,
    load_config,
    resolve_data_dir,
    save_config,
)

_TARGET_TO_ID: dict[str, str] = {
    "daily": MANAGED_PLAYLIST_IDS[0],
    "mix1": MANAGED_PLAYLIST_IDS[1],
    "mix2": MANAGED_PLAYLIST_IDS[2],
    "mix3": MANAGED_PLAYLIST_IDS[3],
}


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI parser with global flags and all subcommands."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--data-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Override runtime data directory (default: %%LOCALAPPDATA%%/mochy-discover)",
    )
    common.add_argument(
        "--ascii",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Use pure ASCII borders and tables",
    )

    parser = argparse.ArgumentParser(
        prog="mochy-discover",
        description="Spotify-style local music discovery engine, CLI, and ASCII TUI for Mochy.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override runtime data directory (default: %%LOCALAPPDATA%%/mochy-discover)",
    )
    parser.add_argument(
        "--ascii",
        action="store_true",
        default=False,
        help="Use pure ASCII borders and tables",
    )

    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser("ui", parents=[common], help="Open interactive ASCII/Unicode terminal dashboard")

    p_refresh = sub.add_parser(
        "refresh",
        parents=[common],
        help="Run the 4-stage discovery pipeline for Discover Daily and Daily Mix 1..3",
    )
    p_refresh.add_argument(
        "--apply-restart",
        action="store_true",
        help="Gracefully close Mochy, apply Library.json, and relaunch if running",
    )
    p_refresh.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate recommendations and print preview without mutating DB or Library.json",
    )
    p_refresh.add_argument(
        "--no-apply",
        action="store_true",
        help="Stage generated playlists in SQLite without writing Library.json",
    )
    p_refresh.add_argument(
        "--if-due",
        action="store_true",
        help="Skip refresh if it already ran today (used by Task Scheduler)",
    )
    p_refresh.add_argument(
        "--force",
        action="store_true",
        help="Force refresh even if --if-due ran today, or force-close on --apply-restart",
    )

    p_apply = sub.add_parser(
        "apply",
        parents=[common],
        help="Apply pending staged playlists into Mochy's Library.json",
    )
    p_apply.add_argument(
        "--restart",
        action="store_true",
        help="Gracefully close Mochy (WM_CLOSE), apply Library.json, and relaunch",
    )
    p_apply.add_argument(
        "--force",
        action="store_true",
        help="Force-terminate Mochy if Close-to-Tray holds instance.lock after --restart",
    )
    p_apply.add_argument(
        "--if-staged",
        action="store_true",
        help="Fast no-op exit if no staged playlists are pending or Mochy is running",
    )

    p_radio = sub.add_parser(
        "radio",
        parents=[common],
        help="Generate Smart Radio tracks and enqueue them in Mochy via MCP",
    )
    p_radio.add_argument(
        "--seed",
        type=str,
        default=None,
        help="Seed song/artist query (defaults to currently playing Mochy track)",
    )
    p_radio.add_argument(
        "--count",
        type=int,
        default=15,
        help="Number of Smart Radio tracks to enqueue (default: 15)",
    )
    p_radio.add_argument(
        "--position",
        choices=("next", "end"),
        default="next",
        help="Queue insertion position (default: next)",
    )

    p_play = sub.add_parser(
        "play",
        parents=[common],
        help="Push a generated playlist to Mochy Desktop via MCP",
    )
    p_play.add_argument(
        "target",
        choices=("daily", "mix1", "mix2", "mix3"),
        help="Managed playlist to play",
    )
    p_play.add_argument(
        "--replace",
        action="store_true",
        help="Start playing immediately and replace the existing queue",
    )

    p_explain = sub.add_parser(
        "explain",
        parents=[common],
        help="Show per-track recommendation sources, scores, and reasons",
    )
    p_explain.add_argument(
        "target",
        nargs="?",
        choices=("daily", "mix1", "mix2", "mix3"),
        default=None,
        help="Optional playlist filter (default: all managed playlists)",
    )

    sub.add_parser(
        "status",
        parents=[common],
        help="Show Mochy, MCP, sync state, clusters, and Bandit arm performance",
    )

    p_config = sub.add_parser(
        "config",
        parents=[common],
        help="View or modify mochy-discover configuration",
    )
    cfg_sub = p_config.add_subparsers(dest="config_action", required=False)
    cfg_sub.add_parser("show", parents=[common], help="Print current configuration")

    p_cfg_set = cfg_sub.add_parser("set", parents=[common], help="Set a configuration value")
    p_cfg_set.add_argument("key", help="Configuration key (e.g. playlist_size, layer_weights.bridge)")
    p_cfg_set.add_argument("value", help="New value")

    p_cfg_bridge = cfg_sub.add_parser(
        "bridge", parents=[common], help="Manage adjacent bridge genre mappings"
    )
    bridge_sub = p_cfg_bridge.add_subparsers(dest="bridge_action", required=True)
    p_bridge_add = bridge_sub.add_parser("add", parents=[common], help="Add a bridge genre")
    p_bridge_add.add_argument("genre", help="Primary genre key (e.g. v-pop)")
    p_bridge_add.add_argument("bridge", help="Bridge genre query (e.g. 'city pop viet')")
    p_bridge_rm = bridge_sub.add_parser("remove", parents=[common], help="Remove a bridge genre")
    p_bridge_rm.add_argument("genre", help="Primary genre key (e.g. v-pop)")
    p_bridge_rm.add_argument("bridge", help="Bridge genre query to remove")

    p_cfg_block = cfg_sub.add_parser(
        "block-artist", parents=[common], help="Add an artist to blocked_artists"
    )
    p_cfg_block.add_argument("name", help="Artist name to block")

    p_cfg_unblock = cfg_sub.add_parser(
        "unblock-artist", parents=[common], help="Remove an artist from blocked_artists"
    )
    p_cfg_unblock.add_argument("name", help="Artist name to unblock")

    p_sched = sub.add_parser(
        "schedule",
        parents=[common],
        help="Manage Windows Task Scheduler jobs for automated discovery",
    )
    sched_sub = p_sched.add_subparsers(dest="schedule_action", required=False)
    p_sched_install = sched_sub.add_parser(
        "install", parents=[common], help="Install MochyDiscoverDaily and MochyDiscoverApplyStaged"
    )
    p_sched_install.add_argument(
        "--time",
        default="07:30",
        help="Daily refresh trigger time in HH:MM format (default: 07:30)",
    )
    sched_sub.add_parser("remove", parents=[common], help="Remove scheduled tasks")
    sched_sub.add_parser("status", parents=[common], help="Show scheduled task status")

    return parser


def _make_console(*, ascii_only: bool) -> Any:
    from rich.console import Console

    is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
    return Console(
        file=sys.stdout,
        width=None if is_tty else 200,
        highlight=False,
        markup=False,
        emoji=False,
        no_color=ascii_only or not is_tty,
        soft_wrap=True,
    )


def _table_box(*, ascii_only: bool) -> Any:
    from rich import box

    return box.ASCII if ascii_only else box.ROUNDED


def _layer_label(layer: str, is_familiar: bool) -> str:
    from mochy_discover.tui import layer_short_tag

    return layer_short_tag(layer, is_familiar).strip()


def _print_playlist_explain(
    console: Any,
    playlists: list[Any],
    *,
    ascii_only: bool,
) -> None:
    from rich.table import Table

    box_style = _table_box(ascii_only=ascii_only)
    for pl in playlists:
        new_cnt = sum(1 for t in pl.tracks if not t.is_familiar)
        pct = round(100.0 * new_cnt / len(pl.tracks)) if pl.tracks else 0
        title_line = f"{pl.name} ({len(pl.tracks)} tracks, {pct}% new)"
        if pl.description:
            title_line = f"{title_line} - {pl.description}" if ascii_only else f"{title_line} · {pl.description}"

        table = Table(title=title_line, box=box_style, show_lines=False)
        table.add_column("#", justify="right", no_wrap=True)
        table.add_column("Track", overflow="fold")
        table.add_column("Artist", overflow="fold")
        table.add_column("Src", no_wrap=True)
        table.add_column("Score", justify="right", no_wrap=True)
        table.add_column("BPM", justify="right", no_wrap=True)
        table.add_column("Reason", overflow="fold")

        for idx, tr in enumerate(pl.tracks, start=1):
            artist = ", ".join(a.name for a in tr.song.artists) or "Unknown"
            bpm_str = f"{int(round(tr.bpm))}" if tr.bpm is not None else "-"
            table.add_row(
                f"{idx:02d}",
                tr.song.title,
                artist,
                _layer_label(tr.layer, tr.is_familiar),
                f"{tr.score:.3f}",
                bpm_str,
                tr.reason or "-",
            )
        console.print(table)


def _cmd_refresh(args: argparse.Namespace, data_dir: Path) -> int:
    from mochy_discover.engine.pipeline import run_refresh

    try:
        res = asyncio.run(
            run_refresh(
                data_dir,
                dry_run=args.dry_run,
                apply_restart=args.apply_restart,
                no_apply=args.no_apply,
                force=args.force,
                only_if_due_today=args.if_due,
            )
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}")
        return 1

    console = _make_console(ascii_only=args.ascii)
    console.print(res.message)

    fb = res.feedback_counts or {}
    if fb.get("evaluated", 0) > 0 or fb.get("decayed", 0) > 0:
        console.print(
            f"Feedback evaluated={fb.get('evaluated', 0)} "
            f"(liked={fb.get('liked', 0)}, completed={fb.get('completed', 0)}, "
            f"skipped={fb.get('skipped', 0)}, decayed={fb.get('decayed', 0)})"
        )

    if res.playlists:
        if args.dry_run:
            _print_playlist_explain(console, res.playlists, ascii_only=args.ascii)
        else:
            from rich.table import Table

            table = Table(title="Generated Playlists", box=_table_box(ascii_only=args.ascii))
            table.add_column("Playlist")
            table.add_column("Tracks", justify="right")
            table.add_column("New%", justify="right")
            table.add_column("Description", overflow="fold")
            for pl in res.playlists:
                new_cnt = sum(1 for t in pl.tracks if not t.is_familiar)
                pct = round(100.0 * new_cnt / len(pl.tracks)) if pl.tracks else 0
                table.add_row(pl.name, str(len(pl.tracks)), f"{pct}%", pl.description)
            console.print(table)

    if res.message.startswith("Aborted refresh:"):
        return 1
    if (
        args.apply_restart
        and not args.dry_run
        and not args.no_apply
        and not res.applied
        and not res.skipped_already_ran
    ):
        return 1
    return 0


def _cmd_apply(args: argparse.Namespace, data_dir: Path) -> int:
    from mochy_discover.engine.pipeline import run_apply_staged

    ok, msg = run_apply_staged(
        data_dir,
        restart=args.restart,
        force=args.force,
        if_staged_only=args.if_staged,
    )
    print(msg)
    return 0 if ok else 1


def _cmd_radio(args: argparse.Namespace, data_dir: Path) -> int:
    from mochy_discover.engine.pipeline import run_smart_radio
    from mochy_discover.mcp_client import McpError, McpUnavailableError

    try:
        tracks, msg = asyncio.run(
            run_smart_radio(
                data_dir,
                seed_query=args.seed,
                count=args.count,
                position=args.position,
            )
        )
    except (McpUnavailableError, McpError, OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1

    console = _make_console(ascii_only=args.ascii)
    console.print(msg)
    if not tracks:
        return 1

    from rich.table import Table

    table = Table(title="Smart Radio Queue", box=_table_box(ascii_only=args.ascii))
    table.add_column("#", justify="right")
    table.add_column("Track")
    table.add_column("Artist")
    table.add_column("Src")
    table.add_column("Reason", overflow="fold")
    for idx, tr in enumerate(tracks, start=1):
        artist = ", ".join(a.name for a in tr.song.artists) or "Unknown"
        table.add_row(
            f"{idx:02d}",
            tr.song.title,
            artist,
            _layer_label(tr.layer, tr.is_familiar),
            tr.reason or "-",
        )
    console.print(table)
    return 0


def _cmd_play(args: argparse.Namespace, data_dir: Path) -> int:
    from mochy_discover.engine.pipeline import run_play_playlist
    from mochy_discover.mcp_client import McpError, McpUnavailableError

    try:
        _, msg = run_play_playlist(data_dir, target=args.target, replace=args.replace)
    except (McpUnavailableError, McpError, OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1

    print(msg)
    return 0


def _cmd_explain(args: argparse.Namespace, data_dir: Path) -> int:
    from mochy_discover.engine.pipeline import load_active_playlists

    cfg = load_config(data_dir)
    try:
        playlists = load_active_playlists(data_dir, cfg)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
        print(f"Error: {exc}")
        return 1
    if args.target is not None:
        target_id = _TARGET_TO_ID[args.target]
        playlists = [pl for pl in playlists if pl.id == target_id]
        if not playlists:
            print(f"Error: Playlist '{args.target}' not found. Run 'mochy-discover refresh' first.")
            return 1
    elif not playlists:
        print("No generated playlists found. Run 'mochy-discover refresh' first.")
        return 0

    console = _make_console(ascii_only=args.ascii)
    _print_playlist_explain(console, playlists, ascii_only=args.ascii)
    return 0


def _cmd_status(args: argparse.Namespace, data_dir: Path) -> int:
    from rich.table import Table

    from mochy_discover.db import read_state_snapshot
    from mochy_discover.mcp_client import MochyMcpClient
    from mochy_discover.mochy_io import load_library, probe_mochy_status

    cfg = load_config(data_dir)
    mochy_status = probe_mochy_status(
        cfg.mochy_library_path.parent, saved_exe=cfg.mochy_exe_path
    )
    mcp_ok = MochyMcpClient().is_available()

    db_path = data_dir / "state.db"
    now_ms = int(time.time() * 1000)
    snapshot = read_state_snapshot(db_path, cfg.novelty_window_days, now_ms)
    pending_staged = snapshot.pending_staged
    last_refresh = snapshot.last_refresh_date
    staged_pls = snapshot.staged_playlists
    arms = snapshot.arms
    novelty_count = snapshot.novelty_count
    injected_count = snapshot.injected_count
    outcomes = snapshot.arm_outcomes

    console = _make_console(ascii_only=args.ascii)
    box_style = _table_box(ascii_only=args.ascii)

    mochy_str = (
        f"RUNNING (PID {mochy_status.pid})"
        if mochy_status.running and mochy_status.pid
        else ("RUNNING" if mochy_status.running else "STOPPED")
    )
    mcp_str = "CONNECTED" if mcp_ok else "OFF"
    sync_str = "STAGED (pending apply)" if pending_staged else "SYNCED"

    summary = Table(title="Mochy Discover Status", box=box_style, show_header=False)
    summary.add_column("Field", no_wrap=True)
    summary.add_column("Value", overflow="fold")
    summary.add_row("Data Dir", str(data_dir))
    summary.add_row("Mochy", mochy_str)
    summary.add_row("MCP", mcp_str)
    summary.add_row("Sync", sync_str)
    summary.add_row("Last Refresh", last_refresh or "never")
    summary.add_row("Novelty Ledger", f"{novelty_count} tracks blocked ({cfg.novelty_window_days}d)")
    summary.add_row("Injected Songs", f"{injected_count} tracked for GC")

    if cfg.mochy_library_path.exists():
        try:
            lib = load_library(cfg.mochy_library_path)
            summary.add_row(
                "Library",
                f"{len(lib.songs)} songs, {len(lib.events)} events, "
                f"{len(lib.skips)} skips, {len(lib.playlists)} playlists",
            )
        except (OSError, ValueError) as exc:
            summary.add_row("Library", f"unreadable ({exc})")
    else:
        summary.add_row("Library", f"missing ({cfg.mochy_library_path})")

    console.print(summary)

    if staged_pls:
        pl_table = Table(title="Managed Playlists & Clusters", box=box_style)
        pl_table.add_column("Playlist")
        pl_table.add_column("Tracks", justify="right")
        pl_table.add_column("New%", justify="right")
        pl_table.add_column("Description", overflow="fold")
        for pl in staged_pls:
            new_cnt = sum(1 for t in pl.tracks if not t.is_familiar)
            pct = round(100.0 * new_cnt / len(pl.tracks)) if pl.tracks else 0
            pl_table.add_row(pl.name, str(len(pl.tracks)), f"{pct}%", pl.description)
        console.print(pl_table)

    if arms:
        arm_table = Table(title="Bandit Arms (Thompson Sampling)", box=box_style)
        arm_table.add_column("Arm ID")
        arm_table.add_column("Alpha", justify="right")
        arm_table.add_column("Beta", justify="right")
        arm_table.add_column("Win%", justify="right")
        arm_table.add_column("Outcomes")
        for arm in arms:
            aid = str(arm["arm_id"])
            alpha = float(arm["alpha"])
            beta = float(arm["beta"])
            win = (100.0 * alpha / (alpha + beta)) if (alpha + beta) > 0 else 50.0
            o = outcomes.get(aid, {})
            out_txt = (
                f"liked={o.get('liked', 0)} completed={o.get('completed', 0)} skipped={o.get('skipped', 0)}"
                if o
                else "-"
            )
            arm_table.add_row(aid, f"{alpha:.2f}", f"{beta:.2f}", f"{win:.1f}%", out_txt)
        console.print(arm_table)

    return 0


def _print_config(cfg: AppConfig, data_dir: Path, *, ascii_only: bool) -> None:
    from rich.table import Table

    console = _make_console(ascii_only=ascii_only)
    box_style = _table_box(ascii_only=ascii_only)

    table = Table(title=f"Configuration ({data_dir / 'config.toml'})", box=box_style)
    table.add_column("Key", no_wrap=True)
    table.add_column("Value", overflow="fold")
    table.add_row("mochy_library_path", str(cfg.mochy_library_path))
    table.add_row("mochy_exe_path", str(cfg.mochy_exe_path) if cfg.mochy_exe_path else "(auto)")
    table.add_row("playlist_size", str(cfg.playlist_size))
    table.add_row("max_daily_mixes", str(cfg.max_daily_mixes))
    table.add_row("mix_novelty_ratio", f"{cfg.mix_novelty_ratio:.2f}")
    table.add_row("novelty_window_days", str(cfg.novelty_window_days))
    table.add_row("human_filter_mode", cfg.human_filter_mode)
    table.add_row("min_artist_fans", str(cfg.min_artist_fans))
    table.add_row("daily_archive_keep", str(cfg.daily_archive_keep))
    table.add_row(
        "layer_weights",
        ", ".join(f"{k}={v:.2f}" for k, v in cfg.layer_weights.items()),
    )
    table.add_row(
        "blocked_artists",
        ", ".join(cfg.blocked_artists) if cfg.blocked_artists else "(none)",
    )
    table.add_row("exclude_keywords", ", ".join(cfg.exclude_keywords))
    console.print(table)

    bridge_table = Table(title="Bridge Genres", box=box_style)
    bridge_table.add_column("Genre", no_wrap=True)
    bridge_table.add_column("Bridges", overflow="fold")
    for genre, bridges in cfg.bridge_genres.items():
        bridge_table.add_row(genre, ", ".join(bridges))
    console.print(bridge_table)


def _apply_config_set(cfg: AppConfig, key: str, value: str) -> None:
    norm_key = key.strip().lower()
    raw_val = value.strip()

    if norm_key == "playlist_size":
        val = int(raw_val)
        if val < 1:
            raise ValueError("playlist_size must be >= 1")
        cfg.playlist_size = val
        return

    if norm_key == "max_daily_mixes":
        val = int(raw_val)
        if not (0 <= val <= 3):
            raise ValueError("max_daily_mixes must be between 0 and 3")
        cfg.max_daily_mixes = val
        return

    if norm_key == "mix_novelty_ratio":
        val = float(raw_val)
        if not math.isfinite(val) or not (0.0 <= val <= 1.0):
            raise ValueError("mix_novelty_ratio must be between 0.0 and 1.0")
        cfg.mix_novelty_ratio = val
        return

    if norm_key == "novelty_window_days":
        val = int(raw_val)
        if val < 0:
            raise ValueError("novelty_window_days must be >= 0")
        cfg.novelty_window_days = val
        return

    if norm_key == "human_filter_mode":
        mode = raw_val.lower()
        if mode not in VALID_HUMAN_FILTER_MODES:
            opts = ", ".join(VALID_HUMAN_FILTER_MODES)
            raise ValueError(f"human_filter_mode must be one of: {opts}")
        cfg.human_filter_mode = mode
        return

    if norm_key == "min_artist_fans":
        val = int(raw_val)
        if val < 0:
            raise ValueError("min_artist_fans must be >= 0")
        cfg.min_artist_fans = val
        return

    if norm_key == "daily_archive_keep":
        val = int(raw_val)
        if val < 0:
            raise ValueError("daily_archive_keep must be >= 0")
        cfg.daily_archive_keep = val
        return

    if norm_key == "mochy_library_path":
        if not raw_val:
            raise ValueError("mochy_library_path must not be empty")
        cfg.mochy_library_path = Path(raw_val)
        return

    if norm_key == "mochy_exe_path":
        if raw_val.lower() in ("", "none", "null"):
            cfg.mochy_exe_path = None
        else:
            cfg.mochy_exe_path = Path(raw_val)
        return

    if norm_key.startswith("layer_weights."):
        layer_name = norm_key.split(".", 1)[1]
        if layer_name not in ("same_eco", "bridge", "fresh"):
            raise ValueError(
                f"Unknown layer weight {layer_name!r}; expected same_eco, bridge, or fresh"
            )
        val = float(raw_val)
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(f"{norm_key} must be a non-negative finite number")
        cfg.layer_weights[layer_name] = val
        return

    raise ValueError(f"Unknown configuration key: {key!r}")


def _find_genre_key(bridge_genres: dict[str, list[str]], genre: str) -> str:
    target = genre.strip().lower()
    for existing in bridge_genres:
        if existing.lower() == target:
            return existing
    return target


def _cmd_config(args: argparse.Namespace, data_dir: Path) -> int:
    cfg = load_config(data_dir)
    action = args.config_action or "show"

    if action == "show":
        _print_config(cfg, data_dir, ascii_only=args.ascii)
        return 0

    if action == "set":
        try:
            _apply_config_set(cfg, args.key, args.value)
        except ValueError as exc:
            print(f"Error: {exc}")
            return 1
        save_config(data_dir, cfg)
        print(f"Updated {args.key} = {args.value}")
        return 0

    if action == "bridge":
        genre_key = _find_genre_key(cfg.bridge_genres, args.genre)
        bridge_val = " ".join(args.bridge.strip().split())
        if not genre_key or not bridge_val:
            print("Error: genre and bridge must not be empty.")
            return 1

        if args.bridge_action == "add":
            items = cfg.bridge_genres.setdefault(genre_key, [])
            if any(item.lower() == bridge_val.lower() for item in items):
                print(f"Bridge '{bridge_val}' already present under '{genre_key}'.")
                return 0
            items.append(bridge_val)
            save_config(data_dir, cfg)
            print(f"Added bridge '{bridge_val}' to '{genre_key}'.")
            return 0

        if args.bridge_action == "remove":
            if genre_key not in cfg.bridge_genres:
                print(f"Error: genre '{genre_key}' not found in bridge_genres.")
                return 1
            before = cfg.bridge_genres[genre_key]
            remaining = [item for item in before if item.lower() != bridge_val.lower()]
            if len(remaining) == len(before):
                print(f"Error: bridge '{bridge_val}' not found under '{genre_key}'.")
                return 1
            cfg.bridge_genres[genre_key] = remaining
            save_config(data_dir, cfg)
            print(f"Removed bridge '{bridge_val}' from '{genre_key}'.")
            return 0

    if action == "block-artist":
        name = " ".join(args.name.strip().split())
        if not name:
            print("Error: artist name must not be empty.")
            return 1
        if any(a.lower() == name.lower() for a in cfg.blocked_artists):
            print(f"Artist '{name}' is already blocked.")
            return 0
        cfg.blocked_artists.append(name)
        save_config(data_dir, cfg)
        print(f"Blocked artist '{name}'.")
        return 0

    if action == "unblock-artist":
        name = " ".join(args.name.strip().split())
        remaining = [a for a in cfg.blocked_artists if a.lower() != name.lower()]
        if len(remaining) == len(cfg.blocked_artists):
            print(f"Error: artist '{name}' is not in blocked_artists.")
            return 1
        cfg.blocked_artists = remaining
        save_config(data_dir, cfg)
        print(f"Unblocked artist '{name}'.")
        return 0

    print(f"Error: Unknown config action: {action}")
    return 1


def _cmd_schedule(args: argparse.Namespace, data_dir: Path) -> int:
    from mochy_discover.scheduler import install_tasks, remove_tasks, tasks_status

    action = args.schedule_action or "status"
    if action == "install":
        try:
            ok, msg = install_tasks(data_dir, daily_time=args.time)
        except ValueError as exc:
            print(f"Error: {exc}")
            return 1
        print(msg)
        return 0 if ok else 1

    if action == "remove":
        ok, msg = remove_tasks()
        print(msg)
        return 0 if ok else 1

    from rich.table import Table

    statuses = tasks_status()
    console = _make_console(ascii_only=args.ascii)
    table = Table(title="Windows Task Scheduler", box=_table_box(ascii_only=args.ascii))
    table.add_column("Task", no_wrap=True)
    table.add_column("Installed", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Next Run", no_wrap=True)
    table.add_column("Last Run", no_wrap=True)
    table.add_column("Last Result", no_wrap=True)
    for task_name, info in statuses.items():
        table.add_row(
            task_name,
            "Yes" if info.get("installed") else "No",
            str(info.get("status") or "-"),
            str(info.get("next_run") or "-"),
            str(info.get("last_run") or "-"),
            str(info.get("last_result") if info.get("last_result") is not None else "-"),
        )
    console.print(table)
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI main entrypoint returning integer exit status."""
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = resolve_data_dir(args.data_dir)
    cmd = args.command

    if cmd is None or cmd == "ui":
        from mochy_discover.tui import run_tui

        if args.ascii:
            return run_tui(data_dir, ascii_only=True)
        return run_tui(data_dir)

    if cmd == "refresh":
        return _cmd_refresh(args, data_dir)
    if cmd == "apply":
        return _cmd_apply(args, data_dir)
    if cmd == "radio":
        return _cmd_radio(args, data_dir)
    if cmd == "play":
        return _cmd_play(args, data_dir)
    if cmd == "explain":
        return _cmd_explain(args, data_dir)
    if cmd == "status":
        return _cmd_status(args, data_dir)
    if cmd == "config":
        return _cmd_config(args, data_dir)
    if cmd == "schedule":
        return _cmd_schedule(args, data_dir)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
