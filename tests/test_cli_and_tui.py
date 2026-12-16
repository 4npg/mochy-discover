"""Tests for CLI entrypoint and lightweight interactive ASCII TUI (Task 9)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from rich.cells import cell_len

from mochy_discover.cli import build_parser, main
from mochy_discover.config import AppConfig, load_config, save_config
from mochy_discover.db import StateStore
from mochy_discover.mcp_client import McpError, McpUnavailableError
from mochy_discover.mochy_io import MochyStatus
from mochy_discover.models import (
    AlbumRef,
    ArtistRef,
    ManagedPlaylist,
    RankedTrack,
    SongItem,
    TasteCluster,
)
from mochy_discover.engine.pipeline import RefreshResult
from mochy_discover.tui import TuiState, render_dashboard, run_tui


def _make_ranked(
    video_id: str,
    title: str,
    artist: str,
    *,
    score: float = 0.875,
    arm_id: str = "cluster_1:2hop_deezer",
    layer: str = "same_eco",
    cluster_id: str = "cluster_1",
    reason: str = "2-hop via Wren Evans · Deezer radio (consensus 2x)",
    bpm: float | None = 108.0,
    is_familiar: bool = False,
) -> RankedTrack:
    return RankedTrack(
        song=SongItem(
            id=video_id,
            title=title,
            artists=[ArtistRef(name=artist, id=f"UC{video_id[:6]}")],
            album=AlbumRef(name=f"{title} EP", id=f"MPREb_{video_id}"),
            duration=215,
            thumbnail=f"https://img.example/{video_id}.jpg",
            explicit=False,
            music_video_type="MUSIC_VIDEO_TYPE_ATV",
        ),
        score=score,
        arm_id=arm_id,
        layer=layer,
        cluster_id=cluster_id,
        reason=reason,
        bpm=bpm,
        is_familiar=is_familiar,
    )


def _seed_sample_store(data_dir: Path) -> list[ManagedPlaylist]:
    now_ms = 1_797_300_000_000
    daily = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 bài hoàn toàn mới · cập nhật 15/12",
        cover="bl",
        tracks=[
            _make_ranked(
                "vid00000001",
                "Đôi Mình (Extremely Long Track Title For Terminal Wrapping Verification)",
                "Chuột Sấm Sét & Friends",
                layer="same_eco",
                reason="2-hop via Wren Evans · Deezer radio · consensus: 2 sources with extra explanation detail",
                bpm=108.0,
            ),
            _make_ranked(
                "vid00000002",
                "晴天 (Sunny Day Acoustic)",
                "周杰倫 Jay Chou",
                layer="bridge",
                cluster_id="cluster_2",
                arm_id="cluster_2:bridge:mandopop_ballad",
                reason="bridge: mandopop ballad · consensus: 2 sources",
                bpm=92.0,
            ),
            _make_ranked(
                "vid00000003",
                "Fresh Night",
                "VSTRA",
                layer="fresh",
                cluster_id="cluster_1",
                arm_id="cluster_1:fresh",
                reason="fresh release (14d) via GREY D",
                bpm=116.0,
            ),
        ],
        generated_at_ms=now_ms,
    )
    mix1 = ManagedPlaylist(
        id="mochy-discover-mix-1",
        name="Daily Mix 1 · V-Pop & Indie",
        description="Wren Evans, GREY D, Obito và các nghệ sĩ cùng gu",
        cover="gt",
        tracks=[
            _make_ranked(
                "vid00000004",
                "Tò Te",
                "Wren Evans",
                layer="familiar",
                reason="familiar anchor · V-Pop & Indie",
                is_familiar=True,
                bpm=120.0,
            ),
            _make_ranked(
                "vid00000005",
                "Chiều Hôm Ấy",
                "Ngọt",
                layer="bridge",
                arm_id="cluster_1:bridge:indie_viet",
                reason="bridge: indie viet · seed: GREY D",
                bpm=98.0,
            ),
        ],
        generated_at_ms=now_ms,
    )
    playlists = [daily, mix1]
    with StateStore(data_dir / "state.db") as store:
        store.save_staged_playlists(playlists, now_ms)
        store.set_last_refresh_date("2026-12-15")
        store.update_arm("cluster_1:2hop_deezer", 6.5, 2.0, now_ms)
        store.update_arm("cluster_1:bridge:indie_viet", 3.5, 3.0, now_ms)
        store.record_recommendations("mochy-discover-daily", daily.tracks, now_ms)
    return playlists


def test_cli_status_explain_and_config_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(mochy_library_path=tmp_path / "Mochy" / "Library.json")
    save_config(tmp_path, cfg)
    _seed_sample_store(tmp_path)

    # config bridge add + show
    rc = main(["--data-dir", str(tmp_path), "config", "bridge", "add", "v-pop", "city pop viet"])
    assert rc == 0
    _ = capsys.readouterr()

    rc = main(["--data-dir", str(tmp_path), "config", "show"])
    assert rc == 0
    out_show = capsys.readouterr().out
    assert "city pop viet" in out_show

    # config set + block-artist + bridge remove
    assert main(["--data-dir", str(tmp_path), "config", "set", "playlist_size", "20"]) == 0
    assert main(["--data-dir", str(tmp_path), "config", "set", "mix_novelty_ratio", "0.8"]) == 0
    assert main(["--data-dir", str(tmp_path), "config", "set", "layer_weights.bridge", "0.35"]) == 0
    assert main(["--data-dir", str(tmp_path), "config", "block-artist", "Spam Artist"]) == 0
    assert main(["--data-dir", str(tmp_path), "config", "bridge", "remove", "v-pop", "city pop viet"]) == 0
    _ = capsys.readouterr()

    updated = load_config(tmp_path)
    assert updated.playlist_size == 20
    assert updated.mix_novelty_ratio == pytest.approx(0.8)
    assert updated.layer_weights["bridge"] == pytest.approx(0.35)
    assert "Spam Artist" in updated.blocked_artists
    assert "city pop viet" not in updated.bridge_genres["v-pop"]

    # Invalid config key or value returns exit code 1
    assert main(["--data-dir", str(tmp_path), "config", "set", "unknown_key", "1"]) == 1
    assert main(["--data-dir", str(tmp_path), "config", "set", "playlist_size", "0"]) == 1
    _ = capsys.readouterr()

    # status command
    monkeypatch.setattr(
        "mochy_discover.mochy_io.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=True, pid=4321, exe_path=None, lock_held=True),
    )
    monkeypatch.setattr("mochy_discover.mcp_client.MochyMcpClient.is_available", lambda _self: True)

    rc = main(["--data-dir", str(tmp_path), "--ascii", "status"])
    assert rc == 0
    out_status = capsys.readouterr().out
    assert "Mochy" in out_status
    assert "RUNNING" in out_status
    assert "MCP" in out_status
    assert "CONNECTED" in out_status
    assert "STAGED" in out_status
    assert "cluster_1:2hop_deezer" in out_status

    # explain all & explain daily
    rc = main(["--data-dir", str(tmp_path), "--ascii", "explain"])
    assert rc == 0
    out_explain = capsys.readouterr().out
    assert "Discover Daily" in out_explain
    assert "Daily Mix 1" in out_explain
    assert "Wren Evans" in out_explain

    rc = main(["--data-dir", str(tmp_path), "explain", "daily"])
    assert rc == 0
    out_daily = capsys.readouterr().out
    assert "Discover Daily" in out_daily
    assert "Daily Mix 1" not in out_daily

    # missing mix target returns exit code 1
    assert main(["--data-dir", str(tmp_path), "explain", "mix3"]) == 1
    _ = capsys.readouterr()


def test_cli_refresh_apply_radio_play_schedule_and_ui_dispatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = build_parser()
    parsed = parser.parse_args(["--data-dir", str(tmp_path), "--ascii", "refresh", "--dry-run"])
    assert parsed.data_dir == tmp_path
    assert parsed.ascii is True
    assert parsed.dry_run is True

    calls: list[tuple[str, Any]] = []
    sample_pl = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="25 new tracks",
        cover="bl",
        tracks=[_make_ranked("vid00000011", "Song One", "Artist One")],
        generated_at_ms=1_797_300_000_000,
    )

    async def fake_refresh(data_dir: Path, **kwargs: Any) -> RefreshResult:
        calls.append(("refresh", (data_dir, kwargs)))
        return RefreshResult(
            playlists=[sample_pl],
            applied=False,
            staged=False,
            skipped_already_ran=False,
            feedback_counts={"evaluated": 0, "liked": 0, "completed": 0, "skipped": 0, "decayed": 0},
            message="Dry run complete: generated 1 playlist(s).",
        )

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_refresh", fake_refresh)
    rc = main(
        [
            "--data-dir",
            str(tmp_path),
            "refresh",
            "--dry-run",
            "--no-apply",
            "--if-due",
            "--force",
            "--apply-restart",
        ]
    )
    assert rc == 0
    out_refresh = capsys.readouterr().out
    assert "Discover Daily" in out_refresh
    assert "Song One" in out_refresh
    assert calls[-1] == (
        "refresh",
        (
            tmp_path,
            {
                "dry_run": True,
                "apply_restart": True,
                "no_apply": True,
                "force": True,
                "only_if_due_today": True,
            },
        ),
    )

    # Aborted refresh exits 1
    async def fake_aborted_refresh(_data_dir: Path, **_kwargs: Any) -> RefreshResult:
        return RefreshResult(
            playlists=[],
            applied=False,
            staged=False,
            skipped_already_ran=False,
            feedback_counts={},
            message="Aborted refresh: Discover Daily yielded 0 track(s) (< 4).",
        )

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_refresh", fake_aborted_refresh)
    assert main(["--data-dir", str(tmp_path), "refresh"]) == 1
    _ = capsys.readouterr()

    # apply
    def fake_apply(data_dir: Path, **kwargs: Any) -> tuple[bool, str]:
        calls.append(("apply", (data_dir, kwargs)))
        return (True, "Applied 2 playlist(s).")

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_apply_staged", fake_apply)
    assert main(["--data-dir", str(tmp_path), "apply", "--restart", "--force", "--if-staged"]) == 0
    assert calls[-1] == (
        "apply",
        (tmp_path, {"restart": True, "force": True, "if_staged_only": True}),
    )
    monkeypatch.setattr("mochy_discover.engine.pipeline.run_apply_staged", lambda *_a, **_kw: (False, "Close-to-Tray"))
    assert main(["--data-dir", str(tmp_path), "apply", "--restart"]) == 1
    _ = capsys.readouterr()

    # radio
    async def fake_radio(data_dir: Path, **kwargs: Any) -> tuple[list[RankedTrack], str]:
        calls.append(("radio", (data_dir, kwargs)))
        return ([_make_ranked("vid00000012", "Radio Song", "Radio Artist")], "Queued 1 track(s).")

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_smart_radio", fake_radio)
    assert main(["--data-dir", str(tmp_path), "radio", "--seed", "Wren Evans", "--count", "10", "--position", "end"]) == 0
    assert calls[-1] == (
        "radio",
        (tmp_path, {"seed_query": "Wren Evans", "count": 10, "position": "end"}),
    )

    async def failing_radio(*_a: Any, **_kw: Any) -> tuple[list[RankedTrack], str]:
        raise McpUnavailableError("MCP disabled")

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_smart_radio", failing_radio)
    assert main(["--data-dir", str(tmp_path), "radio"]) == 1
    _ = capsys.readouterr()

    # play
    def fake_play(data_dir: Path, **kwargs: Any) -> tuple[ManagedPlaylist, str]:
        calls.append(("play", (data_dir, kwargs)))
        return (sample_pl, "Started 'Discover Daily'.")

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_play_playlist", fake_play)
    assert main(["--data-dir", str(tmp_path), "play", "mix1", "--replace"]) == 0
    assert calls[-1] == ("play", (tmp_path, {"target": "mix1", "replace": True}))

    monkeypatch.setattr(
        "mochy_discover.engine.pipeline.run_play_playlist",
        lambda *_a, **_kw: (_ for _ in ()).throw(McpError("Cannot clear phone queue")),
    )
    assert main(["--data-dir", str(tmp_path), "play", "daily"]) == 1
    _ = capsys.readouterr()

    # schedule
    monkeypatch.setattr(
        "mochy_discover.scheduler.install_tasks",
        lambda data_dir, daily_time="07:30": (True, f"Installed at {daily_time} for {data_dir}"),
    )
    monkeypatch.setattr("mochy_discover.scheduler.remove_tasks", lambda: (True, "Removed"))
    monkeypatch.setattr(
        "mochy_discover.scheduler.tasks_status",
        lambda: {
            "MochyDiscoverDaily": {
                "installed": True,
                "status": "Ready",
                "next_run": "07:30",
                "last_run": "N/A",
                "last_result": "0",
                "raw": "",
            },
            "MochyDiscoverApplyStaged": {
                "installed": False,
                "status": "Not Installed",
                "next_run": None,
                "last_run": None,
                "last_result": None,
                "raw": "",
            },
        },
    )
    assert main(["--data-dir", str(tmp_path), "schedule", "install", "--time", "08:15"]) == 0
    assert "08:15" in capsys.readouterr().out
    assert main(["--data-dir", str(tmp_path), "schedule", "status"]) == 0
    assert "MochyDiscoverDaily" in capsys.readouterr().out
    assert main(["--data-dir", str(tmp_path), "schedule", "remove"]) == 0
    _ = capsys.readouterr()

    # no-args and ui dispatch to run_tui
    tui_calls: list[tuple[Path, dict[str, Any]]] = []

    def fake_run_tui(data_dir: Path, **kwargs: Any) -> int:
        tui_calls.append((data_dir, kwargs))
        return 0

    monkeypatch.setattr("mochy_discover.tui.run_tui", fake_run_tui)
    assert main(["--data-dir", str(tmp_path)]) == 0
    assert main(["--data-dir", str(tmp_path), "--ascii", "ui"]) == 0
    assert tui_calls[0][0] == tmp_path
    assert tui_calls[1] == (tmp_path, {"ascii_only": True})

    # Verify `python -m mochy_discover.cli --help` entrypoint works cleanly
    proc = subprocess.run(
        [sys.executable, "-m", "mochy_discover.cli", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "mochy-discover" in proc.stdout.lower()


def test_tui_renders_all_4_tabs_within_80_columns_in_ascii_mode(tmp_path: Path) -> None:
    playlists = _seed_sample_store(tmp_path)
    cfg = load_config(tmp_path)
    cfg.blocked_artists = ["Spam Artist", "Other Noise"]
    cfg.bridge_genres["v-pop"].append("city pop viet")

    clusters = [
        TasteCluster(
            id="cluster_1",
            name="V-Pop & Indie",
            language="vi",
            primary_genre="v-pop",
            bridge_genres=["v-ballad", "indie viet"],
            weight=0.62,
            artist_names=["Wren Evans", "GREY D", "Obito"],
            artist_ids=["UC1", "UC2", "UC3"],
            top_song_ids=["vid00000001"],
        ),
        TasteCluster(
            id="cluster_2",
            name="C-Pop & K-Pop",
            language="zh",
            primary_genre="c-pop",
            bridge_genres=["mandopop ballad"],
            weight=0.38,
            artist_names=["Jay Chou", "IU"],
            artist_ids=["UC4", "UC5"],
            top_song_ids=["vid00000002"],
        ),
    ]
    arms = [
        {"arm_id": "cluster_1:2hop_deezer", "alpha": 6.5, "beta": 2.0, "updated_at": 1_797_300_000_000},
        {"arm_id": "cluster_2:bridge:mandopop_ballad", "alpha": 3.0, "beta": 2.5, "updated_at": 1_797_300_000_000},
    ]

    def state_with_tab(tab: int) -> TuiState:
        return TuiState(
            data_dir=tmp_path,
            config=cfg,
            mochy_running=True,
            mcp_connected=True,
            sync_staged=True,
            last_refresh_date="2026-12-15",
            playlists=playlists,
            clusters=clusters,
            bandit_arms=arms,
            novelty_count=142,
            library_stats={"songs": 1148, "events": 642, "skips": 62, "playlists": 12},
            active_tab=tab,
            selected_playlist_idx=0,
            selected_track_idx=0,
            status_message="Ready for action toast test",
        )

    unicode_chrome = {"┌", "─", "┐", "│", "└", "┘", "├", "┤", "╔", "═", "╗", "║", "╚", "╝", "▶", "·"}

    for tab in (1, 2, 3, 4):
        out = render_dashboard(state_with_tab(tab), width=80, ascii_only=True)
        lines = out.splitlines()
        assert "MOCHY DISCOVER" in out
        assert "Mochy: [RUNNING]" in out
        assert "MCP: [CONNECTED]" in out
        assert "Sync: [STAGED]" in out
        assert "[r] Refresh" in out
        assert "[q] Quit" in out
        assert max(len(line) for line in lines) <= 80
        assert max(cell_len(line) for line in lines) <= 80
        assert not (unicode_chrome & set(out))

        out_unicode = render_dashboard(state_with_tab(tab), width=80, ascii_only=False)
        u_lines = out_unicode.splitlines()
        assert max(len(line) for line in u_lines) <= 80
        assert max(cell_len(line) for line in u_lines) <= 80

    tab1 = render_dashboard(state_with_tab(1), width=80, ascii_only=True)
    assert "Discover Daily" in tab1
    assert "Why #01" in tab1

    tab2 = render_dashboard(state_with_tab(2), width=80, ascii_only=True)
    assert "V-Pop & Indie" in tab2
    assert "cluster_1:2hop_deezer" in tab2

    tab3 = render_dashboard(state_with_tab(3), width=80, ascii_only=True)
    assert "EXPLAIN" in tab3
    assert "consensus" in tab3

    tab4 = render_dashboard(state_with_tab(4), width=80, ascii_only=True)
    assert "city pop viet" in tab4
    assert "Spam Artist" in tab4


def test_tui_interactive_loop_handles_tabs_navigation_and_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(mochy_library_path=tmp_path / "Mochy" / "Library.json")
    save_config(tmp_path, cfg)
    playlists = _seed_sample_store(tmp_path)

    monkeypatch.setattr(
        "mochy_discover.tui.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=True, pid=1111, exe_path=None, lock_held=True),
    )
    monkeypatch.setattr("mochy_discover.tui.MochyMcpClient.is_available", lambda _self: True)

    action_log: list[str] = []

    async def fake_refresh(_data_dir: Path, **_kwargs: Any) -> RefreshResult:
        action_log.append("refresh")
        return RefreshResult(
            playlists=playlists,
            applied=False,
            staged=True,
            skipped_already_ran=False,
            feedback_counts={},
            message="Refreshed and staged.",
        )

    def fake_apply(_data_dir: Path, **kwargs: Any) -> tuple[bool, str]:
        action_log.append(f"apply:{kwargs.get('restart')}")
        return (True, "Applied and restarted.")

    def fake_play(_data_dir: Path, **kwargs: Any) -> tuple[ManagedPlaylist, str]:
        action_log.append(f"play:{kwargs.get('target')}")
        raise McpUnavailableError("MCP turned off")

    async def fake_radio(_data_dir: Path, **_kwargs: Any) -> tuple[list[RankedTrack], str]:
        action_log.append("radio")
        return ([playlists[0].tracks[0]], "Queued 1 radio track.")

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_refresh", fake_refresh)
    monkeypatch.setattr("mochy_discover.engine.pipeline.run_apply_staged", fake_apply)
    monkeypatch.setattr("mochy_discover.engine.pipeline.run_play_playlist", fake_play)
    monkeypatch.setattr("mochy_discover.engine.pipeline.run_smart_radio", fake_radio)

    keys = iter(["2", "3", "j", "1", "r", "a", "p", "m", "q"])
    monkeypatch.setattr("mochy_discover.tui._read_key", lambda: next(keys, "q"))
    rendered_frames: list[str] = []
    monkeypatch.setattr(
        "mochy_discover.tui._present_frame",
        lambda _console, frame: rendered_frames.append(frame),
    )

    rc = run_tui(tmp_path, ascii_only=True)
    assert rc == 0
    assert action_log == ["refresh", "apply:True", "play:mochy-discover-daily", "radio"]
    assert len(rendered_frames) >= 9
    assert any("Error:" in frame or "MCP turned off" in frame for frame in rendered_frames)
    assert any("Queued 1 radio track." in frame for frame in rendered_frames)


def test_tui_empty_scrolled_and_library_fallback_plus_cli_edge_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from mochy_discover.tui import load_tui_state

    # Empty TuiState renders cleanly at width=80 and narrow width=60 across all 4 tabs
    empty = TuiState(data_dir=tmp_path)
    for w in (80, 60):
        for tab in (1, 2, 3, 4):
            empty.active_tab = tab
            out = render_dashboard(empty, width=w, ascii_only=True)
            assert max(len(line) for line in out.splitlines()) <= w
            assert max(cell_len(line) for line in out.splitlines()) <= w

    # Scrolled 25-track playlist renders Why #13 cleanly
    many_tracks = [
        _make_ranked(f"vid000000{i:02d}", f"Track {i:02d}", f"Artist {i:02d}", reason=f"reason-{i:02d}")
        for i in range(1, 26)
    ]
    scrolled = TuiState(
        data_dir=tmp_path,
        playlists=[
            ManagedPlaylist(
                id="mochy-discover-daily",
                name="Discover Daily",
                description="25 new",
                cover="bl",
                tracks=many_tracks,
                generated_at_ms=1_797_300_000_000,
            )
        ],
        active_tab=1,
        selected_track_idx=12,
    )
    scrolled_out = render_dashboard(scrolled, width=80, ascii_only=True)
    assert "Why #13" in scrolled_out
    assert "reason-13" in scrolled_out
    assert max(len(line) for line in scrolled_out.splitlines()) <= 80

    # load_tui_state falls back to Library.json when staged_playlists is empty and aggregates outcomes
    lib_path = tmp_path / "Mochy" / "Library.json"
    lib_path.parent.mkdir(parents=True, exist_ok=True)
    lib_path.write_text(
        json.dumps(
            {
                "songs": {
                    "vid00000099": {
                        "id": "vid00000099",
                        "item": {
                            "id": "vid00000099",
                            "title": "Fallback Track",
                            "artists": [{"name": "Fallback Artist", "id": "UCfb"}],
                            "album": None,
                            "duration": 200,
                            "thumbnail": "",
                            "explicit": False,
                            "musicVideoType": "MUSIC_VIDEO_TYPE_ATV",
                        },
                        "likedAt": None,
                        "lastPlayedAt": None,
                        "playCount": 0,
                        "listenedMs": 0,
                    }
                },
                "events": [],
                "skips": [],
                "playlists": [
                    {
                        "id": "mochy-discover-daily",
                        "name": "Discover Daily",
                        "createdAt": 1_797_300_000_000,
                        "songIds": ["vid00000099"],
                        "isPinned": True,
                        "cover": "bl",
                        "description": "from library",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    save_config(tmp_path, AppConfig(mochy_library_path=lib_path))
    with StateStore(tmp_path / "state.db") as store:
        store.update_arm("cluster_1:2hop_ytm", 4.5, 2.0, 1_797_300_000_000)
        store.record_recommendations(
            "mochy-discover-daily",
            [_make_ranked("vid00000099", "Fallback Track", "Fallback Artist", arm_id="cluster_1:2hop_ytm")],
            1_797_300_000_000,
        )
        rows = store.unevaluated_recommendations(14, 1_797_300_010_000)
        store.mark_recommendation_evaluated(rows[0]["id"], "liked+completed", 1_797_300_020_000)

    monkeypatch.setattr(
        "mochy_discover.tui.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=False, pid=None, exe_path=None, lock_held=False),
    )
    monkeypatch.setattr("mochy_discover.tui.MochyMcpClient.is_available", lambda _self: False)
    loaded_state = load_tui_state(tmp_path)
    assert len(loaded_state.playlists) == 1
    assert loaded_state.playlists[0].tracks[0].song.title == "Fallback Track"
    assert loaded_state.bandit_arms[0]["outcomes"] == {"liked": 1, "completed": 1, "skipped": 0}

    # CLI edge cases: config default show, unblock-artist, --data-dir after subcommand, bad schedule time
    assert main(["--data-dir", str(tmp_path), "config"]) == 0
    assert main(["--data-dir", str(tmp_path), "config", "block-artist", "Noisy"]) == 0
    assert main(["--data-dir", str(tmp_path), "config", "unblock-artist", "Noisy"]) == 0
    assert "Noisy" not in load_config(tmp_path).blocked_artists
    assert main(["--data-dir", str(tmp_path), "schedule", "install", "--time", "99:99"]) == 1
    assert main(["status", "--data-dir", str(tmp_path), "--ascii"]) == 0
    _ = capsys.readouterr()


def test_cli_preserves_rich_markup_brackets_and_closing_tags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(mochy_library_path=tmp_path / "Mochy [dev]" / "Library [/].json")
    save_config(tmp_path, cfg)

    now_ms = 1_797_300_000_000
    tr = _make_ranked(
        "vid00000077",
        "Song [feat. X] [remix] [/]",
        "Artist [/bold]",
        reason="Match [2hop] [/tag] :smile:",
    )
    pl = ManagedPlaylist(
        id="mochy-discover-daily",
        name="Discover Daily",
        description="Mix [feat. Y] [/]",
        cover="bl",
        tracks=[tr],
        generated_at_ms=now_ms,
    )
    with StateStore(tmp_path / "state.db") as store:
        store.save_staged_playlists([pl], now_ms)

    monkeypatch.setattr(
        "mochy_discover.mochy_io.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=False, pid=None, exe_path=None, lock_held=False),
    )
    monkeypatch.setattr("mochy_discover.mcp_client.MochyMcpClient.is_available", lambda _self: False)

    assert main(["--data-dir", str(tmp_path), "--ascii", "explain"]) == 0
    out_explain = capsys.readouterr().out
    assert "Song [feat. X] [remix] [/]" in out_explain
    assert "Artist [/bold]" in out_explain
    assert "Match [2hop] [/tag] :smile:" in out_explain

    assert main(["--data-dir", str(tmp_path), "--ascii", "status"]) == 0
    out_status = capsys.readouterr().out
    assert "Mix [feat. Y] [/]" in out_status

    async def fake_refresh(_data_dir: Path, **_kwargs: Any) -> RefreshResult:
        return RefreshResult(
            playlists=[pl],
            applied=False,
            staged=False,
            skipped_already_ran=False,
            feedback_counts={},
            message="Done [feat. Z] [/]",
        )

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_refresh", fake_refresh)
    assert main(["--data-dir", str(tmp_path), "--ascii", "refresh", "--dry-run"]) == 0
    out_refresh = capsys.readouterr().out
    assert "Done [feat. Z] [/]" in out_refresh
    assert "Song [feat. X] [remix] [/]" in out_refresh


def test_tui_esc_key_quits_on_windows_raw_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types
    from mochy_discover import tui

    cfg = AppConfig(mochy_library_path=tmp_path / "Mochy" / "Library.json")
    save_config(tmp_path, cfg)
    monkeypatch.setattr(
        "mochy_discover.tui.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=False, pid=None, exe_path=None, lock_held=False),
    )
    monkeypatch.setattr("mochy_discover.tui.MochyMcpClient.is_available", lambda _self: False)
    monkeypatch.setattr("mochy_discover.tui._present_frame", lambda _c, _f: None)

    # Verify _read_key handles Windows Escape ("\x1b") cleanly
    fake_keys = iter(["\x1b", "\xe0", "H"])
    fake_msvcrt = types.SimpleNamespace(getwch=lambda: next(fake_keys))
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)
    monkeypatch.setattr(tui.sys, "platform", "win32")

    assert tui._read_key() == "ESC"
    assert tui._read_key() == "UP"

    # Verify run_tui quits on both raw "\x1b" and "ESC"
    for esc_token in ("\x1b", "ESC"):
        seq = iter([esc_token])
        monkeypatch.setattr("mochy_discover.tui._read_key", lambda s=seq: next(s, "q"))
        assert run_tui(tmp_path, ascii_only=True) == 0


def test_tui_tab2_and_tab4_clamp_scroll_offset_so_first_k_scrolls_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AppConfig(mochy_library_path=tmp_path / "Mochy" / "Library.json")
    for i in range(1, 10):
        cfg.bridge_genres[f"genre_{i:02d}"] = [f"bridge_{i:02d}_a", f"bridge_{i:02d}_b"]
    save_config(tmp_path, cfg)

    now_ms = 1_797_300_000_000
    with StateStore(tmp_path / "state.db") as store:
        for i in range(6):
            store.update_arm(f"arm_{i:02d}", 3.0 + i, 2.0, now_ms)

    monkeypatch.setattr(
        "mochy_discover.tui.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=False, pid=None, exe_path=None, lock_held=False),
    )
    monkeypatch.setattr("mochy_discover.tui.MochyMcpClient.is_available", lambda _self: False)
    monkeypatch.setattr(
        "mochy_discover.tui.shutil.get_terminal_size",
        lambda *_a, **_kw: os.terminal_size((80, 24)),
    )

    # Direct render_dashboard with oversized scroll_offset stays clamped cleanly
    from mochy_discover.tui import load_tui_state

    st = load_tui_state(tmp_path)
    st.active_tab = 2
    st.scroll_offset = 999
    direct_tab2 = render_dashboard(st, width=80, ascii_only=True)
    assert "arm_05" in direct_tab2
    assert "arm_02" in direct_tab2
    assert "arm_01" not in direct_tab2

    st.active_tab = 4
    st.scroll_offset = 999
    direct_tab4 = render_dashboard(st, width=80, ascii_only=True)
    assert "EXCLUDE KW" in direct_tab4

    # Tab 2: press j 6 times (max_scroll = 2), then press k ONCE -> must scroll up immediately
    frames_tab2: list[str] = []
    monkeypatch.setattr("mochy_discover.tui._present_frame", lambda _c, f: frames_tab2.append(f))
    keys_tab2 = iter(["2", "j", "j", "j", "j", "j", "j", "k", "q"])
    monkeypatch.setattr("mochy_discover.tui._read_key", lambda: next(keys_tab2, "q"))
    assert run_tui(tmp_path, ascii_only=True) == 0

    # Frame before 'k' is at bottom (arms 02..05); frame after single 'k' must show arm_01..arm_04
    bottom_tab2 = frames_tab2[-2]
    after_k_tab2 = frames_tab2[-1]
    assert "arm_05" in bottom_tab2
    assert "arm_01" not in bottom_tab2
    assert "arm_01" in after_k_tab2
    assert "arm_05" not in after_k_tab2

    # Tab 4: press DOWN 25 times past bottom, then press UP ONCE -> EXCLUDE KW must scroll off immediately
    frames_tab4: list[str] = []
    monkeypatch.setattr("mochy_discover.tui._present_frame", lambda _c, f: frames_tab4.append(f))
    keys_tab4 = iter(["4", *(["DOWN"] * 25), "UP", "q"])
    monkeypatch.setattr("mochy_discover.tui._read_key", lambda: next(keys_tab4, "q"))
    assert run_tui(tmp_path, ascii_only=True) == 0

    bottom_tab4 = frames_tab4[-2]
    after_up_tab4 = frames_tab4[-1]
    assert "EXCLUDE KW" in bottom_tab4
    assert "EXCLUDE KW" not in after_up_tab4


def test_cli_refresh_if_due_apply_restart_exits_zero_when_skipped_same_day(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_skipped_refresh(_data_dir: Path, **_kwargs: Any) -> RefreshResult:
        return RefreshResult(
            playlists=[],
            applied=False,
            staged=False,
            skipped_already_ran=True,
            feedback_counts={},
            message="Already refreshed today (2026-12-16); skipping.",
        )

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_refresh", fake_skipped_refresh)
    rc = main(["--data-dir", str(tmp_path), "refresh", "--if-due", "--apply-restart"])
    assert rc == 0
    _ = capsys.readouterr()

    # Non-skipped unapplied refresh with --apply-restart still returns 1
    async def fake_unapplied_refresh(_data_dir: Path, **_kwargs: Any) -> RefreshResult:
        return RefreshResult(
            playlists=[],
            applied=False,
            staged=True,
            skipped_already_ran=False,
            feedback_counts={},
            message="Staged playlists for later apply.",
        )

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_refresh", fake_unapplied_refresh)
    rc_fail = main(["--data-dir", str(tmp_path), "refresh", "--if-due", "--apply-restart"])
    assert rc_fail == 1
    _ = capsys.readouterr()


def test_readonly_commands_do_not_create_state_db_and_handle_p_oserror(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from mochy_discover import tui
    from mochy_discover.tui import load_tui_state

    ro_dir = tmp_path / "readonly_fresh"
    ro_dir.mkdir()
    save_config(ro_dir, AppConfig(mochy_library_path=tmp_path / "Mochy" / "Library.json"))

    monkeypatch.setattr(
        "mochy_discover.mochy_io.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=False, pid=None, exe_path=None, lock_held=False),
    )
    monkeypatch.setattr(
        "mochy_discover.tui.probe_mochy_status",
        lambda *_a, **_kw: MochyStatus(running=False, pid=None, exe_path=None, lock_held=False),
    )
    monkeypatch.setattr("mochy_discover.mcp_client.MochyMcpClient.is_available", lambda _self: False)
    monkeypatch.setattr("mochy_discover.tui.MochyMcpClient.is_available", lambda _self: False)

    assert main(["--data-dir", str(ro_dir), "--ascii", "status"]) == 0
    _ = capsys.readouterr()
    assert {p.name for p in ro_dir.iterdir()} == {"config.toml"}

    assert main(["--data-dir", str(ro_dir), "--ascii", "explain"]) == 0
    _ = capsys.readouterr()
    assert {p.name for p in ro_dir.iterdir()} == {"config.toml"}

    _ = load_tui_state(ro_dir)
    assert {p.name for p in ro_dir.iterdir()} == {"config.toml"}

    # Corrupt state.db degrades cleanly to empty defaults in read_state_snapshot consumers
    corrupt_dir = tmp_path / "corrupt_state"
    corrupt_dir.mkdir()
    save_config(corrupt_dir, AppConfig(mochy_library_path=tmp_path / "Mochy" / "Library.json"))
    (corrupt_dir / "state.db").write_bytes(b"not-a-valid-sqlite-database")

    assert main(["--data-dir", str(corrupt_dir), "--ascii", "status"]) == 0
    _ = capsys.readouterr()

    st_corrupt = load_tui_state(corrupt_dir)
    assert st_corrupt.playlists == []
    assert st_corrupt.bandit_arms == []

    assert main(["--data-dir", str(corrupt_dir), "--ascii", "explain"]) == 0
    _ = capsys.readouterr()

    assert main(["--data-dir", str(corrupt_dir), "--ascii", "explain", "daily"]) == 1
    out_exp_err = capsys.readouterr().out
    assert "Error:" in out_exp_err

    # Corrupt Library.json on explain / missing Library on play / sqlite3.Error on radio fail cleanly
    bad_lib_dir = tmp_path / "bad_lib"
    bad_lib_dir.mkdir()
    bad_lib = tmp_path / "MochyBad" / "Library.json"
    bad_lib.parent.mkdir()
    bad_lib.write_text("{not-json", encoding="utf-8")
    save_config(bad_lib_dir, AppConfig(mochy_library_path=bad_lib))
    assert main(["--data-dir", str(bad_lib_dir), "--ascii", "explain"]) == 1
    assert "Error:" in capsys.readouterr().out

    assert main(["--data-dir", str(corrupt_dir), "--ascii", "play", "daily"]) == 1
    out_play_err = capsys.readouterr().out
    assert "Error:" in out_play_err

    async def _fail_radio_sqlite(*_a: Any, **_kw: Any) -> Any:
        raise sqlite3.DatabaseError("corrupt radio db")

    monkeypatch.setattr("mochy_discover.engine.pipeline.run_smart_radio", _fail_radio_sqlite)
    assert main(["--data-dir", str(corrupt_dir), "--ascii", "radio", "--seed", "test"]) == 1
    out_radio_err = capsys.readouterr().out
    assert "Error:" in out_radio_err

    # Direct _flush_pending_keys drain test on fake Windows msvcrt buffer
    import types

    buffered = ["j", "k", "r"]
    drain_msvcrt = types.SimpleNamespace(
        kbhit=lambda: bool(buffered),
        getwch=lambda: buffered.pop(0),
    )
    monkeypatch.setitem(sys.modules, "msvcrt", drain_msvcrt)
    monkeypatch.setattr(tui.sys, "platform", "win32")
    tui._flush_pending_keys()
    assert buffered == []

    # TUI [p] must catch OSError & sqlite3.Error cleanly and flush buffered keypresses after blocking actions
    for raised_exc, expected_msg in (
        (PermissionError("Library file locked by host"), "Error: Library file locked by host"),
        (sqlite3.DatabaseError("corrupt db during play"), "Error: corrupt db during play"),
    ):
        frames: list[str] = []
        monkeypatch.setattr("mochy_discover.tui._present_frame", lambda _c, f: frames.append(f))

        def _raise_err(*_a: Any, exc: Exception = raised_exc, **_kw: Any) -> Any:
            raise exc

        monkeypatch.setattr("mochy_discover.engine.pipeline.run_play_playlist", _raise_err)
        if hasattr(tui, "run_play_playlist"):
            monkeypatch.setattr("mochy_discover.tui.run_play_playlist", _raise_err)

        flushed: list[str] = []
        monkeypatch.setattr("mochy_discover.tui._flush_pending_keys", lambda: flushed.append("flushed"))

        keys = iter(["p", "q"])
        monkeypatch.setattr("mochy_discover.tui._read_key", lambda: next(keys, "q"))
        assert run_tui(corrupt_dir, ascii_only=True) == 0
        assert any(expected_msg in f for f in frames)
        assert flushed == ["flushed"]


def test_wrap_cell_preserves_every_wide_cjk_char_on_odd_width() -> None:
    from mochy_discover.tui import _wrap_cell

    word = "日本語日本語日本語"
    wrapped = _wrap_cell(word, 7, 4, ascii_only=False)
    reconstructed = "".join(line.strip() for line in wrapped)
    assert reconstructed == word
    assert all(cell_len(line) == 7 for line in wrapped)


def test_cli_config_set_validates_and_prints_human_filter_and_archive_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    assert main(["--data-dir", str(data_dir), "config", "set", "human_filter_mode", "standard"]) == 0
    assert main(["--data-dir", str(data_dir), "config", "set", "min_artist_fans", "75"]) == 0
    assert main(["--data-dir", str(data_dir), "config", "set", "daily_archive_keep", "10"]) == 0
    assert main(["--data-dir", str(data_dir), "config", "set", "human_filter_mode", "invalid"]) == 1
    assert main(["--data-dir", str(data_dir), "config", "set", "min_artist_fans", "-1"]) == 1
    assert main(["--data-dir", str(data_dir), "config", "set", "daily_archive_keep", "-2"]) == 1

    capsys.readouterr()
    assert main(["--data-dir", str(data_dir), "--ascii", "config", "show"]) == 0
    out = capsys.readouterr().out
    assert "human_filter_mode" in out and "standard" in out
    assert "min_artist_fans" in out and "75" in out
    assert "daily_archive_keep" in out and "10" in out



