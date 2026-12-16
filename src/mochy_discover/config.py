"""Configuration, defaults, TOML persistence, and path resolution."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

MANAGED_PLAYLIST_IDS: tuple[str, ...] = (
    "mochy-discover-daily",
    "mochy-discover-mix-1",
    "mochy-discover-mix-2",
    "mochy-discover-mix-3",
)

DEFAULT_BRIDGE_GENRES: dict[str, list[str]] = {
    "v-pop": ["v-ballad", "indie viet", "r&b viet", "acoustic viet", "lo-fi pop viet"],
    "rap viet": ["melodic rap viet", "r&b viet", "lo-fi hip-hop", "chill rap viet"],
    "c-pop": ["mandopop ballad", "chinese acoustic", "chinese drama ost", "c-indie"],
    "k-pop": ["k-r&b", "k-indie", "k-ballad", "korean acoustic"],
    "intl": ["indie pop", "bedroom pop", "neo-soul", "soft ballad"],
}

DEFAULT_EXCLUDE_KEYWORDS: list[str] = [
    "sped up",
    "slowed",
    "reverb",
    "nightcore",
    "8d",
    "karaoke",
    "instrumental",
    "acapella",
    "mashup",
    "remix",
    "cover",
    "fancam",
    "teaser",
    "trailer",
    "shorts",
    "behind the scenes",
    "live at",
    "live session",
    "concert",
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
]

VALID_HUMAN_FILTER_MODES: tuple[str, ...] = ("strict", "standard", "off")

DEFAULT_LAYER_WEIGHTS: dict[str, float] = {
    "same_eco": 0.60,
    "bridge": 0.30,
    "fresh": 0.10,
}


def default_mochy_library_path() -> Path:
    """Resolve the default Mochy Desktop Library.json path on Windows."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Mochy" / "Library.json"
    return Path.home() / "AppData" / "Roaming" / "Mochy" / "Library.json"


def resolve_data_dir(override: Path | None = None) -> Path:
    """Resolve the runtime data directory from override, MOCHY_DISCOVER_HOME, or LOCALAPPDATA."""
    if override is not None:
        return Path(override)
    env_home = os.environ.get("MOCHY_DISCOVER_HOME")
    if env_home:
        return Path(env_home)
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "mochy-discover"
    return Path.home() / ".local" / "share" / "mochy-discover"


@dataclass(slots=True)
class AppConfig:
    """Runtime configuration persisted in config.toml."""

    mochy_library_path: Path = field(default_factory=default_mochy_library_path)
    mochy_exe_path: Path | None = None
    playlist_size: int = 25
    max_daily_mixes: int = 3
    mix_novelty_ratio: float = 0.70
    novelty_window_days: int = 30
    layer_weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_LAYER_WEIGHTS))
    bridge_genres: dict[str, list[str]] = field(
        default_factory=lambda: {k: list(v) for k, v in DEFAULT_BRIDGE_GENRES.items()}
    )
    blocked_artists: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_KEYWORDS))
    human_filter_mode: str = "strict"
    min_artist_fans: int = 50
    daily_archive_keep: int = 14


def load_config(data_dir: Path) -> AppConfig:
    """Load AppConfig from data_dir/config.toml, falling back to defaults."""
    cfg_path = Path(data_dir) / "config.toml"
    if not cfg_path.exists():
        return AppConfig()

    raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    cfg = AppConfig()

    if raw.get("mochy_library_path"):
        cfg.mochy_library_path = Path(str(raw["mochy_library_path"]))
    if raw.get("mochy_exe_path"):
        cfg.mochy_exe_path = Path(str(raw["mochy_exe_path"]))
    if "playlist_size" in raw:
        cfg.playlist_size = int(raw["playlist_size"])
    if "max_daily_mixes" in raw:
        cfg.max_daily_mixes = int(raw["max_daily_mixes"])
    if "mix_novelty_ratio" in raw:
        cfg.mix_novelty_ratio = float(raw["mix_novelty_ratio"])
    if "novelty_window_days" in raw:
        cfg.novelty_window_days = int(raw["novelty_window_days"])

    if isinstance(raw.get("layer_weights"), dict):
        merged_weights = dict(DEFAULT_LAYER_WEIGHTS)
        for k, v in raw["layer_weights"].items():
            merged_weights[str(k)] = float(v)
        cfg.layer_weights = merged_weights

    if isinstance(raw.get("bridge_genres"), dict):
        merged_bridges = {k: list(v) for k, v in DEFAULT_BRIDGE_GENRES.items()}
        for k, v in raw["bridge_genres"].items():
            if isinstance(v, list):
                merged_bridges[str(k)] = [str(item) for item in v]
        cfg.bridge_genres = merged_bridges

    if isinstance(raw.get("blocked_artists"), list):
        cfg.blocked_artists = [str(a) for a in raw["blocked_artists"]]

    if isinstance(raw.get("exclude_keywords"), list):
        cfg.exclude_keywords = [str(kw) for kw in raw["exclude_keywords"]]

    if "human_filter_mode" in raw:
        mode = str(raw["human_filter_mode"]).strip().lower()
        if mode in VALID_HUMAN_FILTER_MODES:
            cfg.human_filter_mode = mode
    if "min_artist_fans" in raw:
        cfg.min_artist_fans = max(0, int(raw["min_artist_fans"]))
    if "daily_archive_keep" in raw:
        cfg.daily_archive_keep = max(0, int(raw["daily_archive_keep"]))

    return cfg


def save_config(data_dir: Path, cfg: AppConfig) -> Path:
    """Persist AppConfig atomically to data_dir/config.toml."""
    target_dir = Path(data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = target_dir / "config.toml"
    tmp_path = target_dir / "config.toml.tmp"

    payload: dict[str, Any] = {
        "mochy_library_path": str(cfg.mochy_library_path),
        "playlist_size": int(cfg.playlist_size),
        "max_daily_mixes": int(cfg.max_daily_mixes),
        "mix_novelty_ratio": float(cfg.mix_novelty_ratio),
        "novelty_window_days": int(cfg.novelty_window_days),
        "human_filter_mode": str(cfg.human_filter_mode),
        "min_artist_fans": int(cfg.min_artist_fans),
        "daily_archive_keep": int(cfg.daily_archive_keep),
        "blocked_artists": list(cfg.blocked_artists),
        "exclude_keywords": list(cfg.exclude_keywords),
        "layer_weights": {str(k): float(v) for k, v in cfg.layer_weights.items()},
        "bridge_genres": {str(k): list(v) for k, v in cfg.bridge_genres.items()},
    }
    if cfg.mochy_exe_path is not None:
        payload["mochy_exe_path"] = str(cfg.mochy_exe_path)

    tmp_path.write_text(tomli_w.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    return cfg_path
