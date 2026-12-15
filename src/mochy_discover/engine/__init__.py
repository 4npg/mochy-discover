"""Recommendation engine stages for mochy-discover."""

from mochy_discover.engine.taste import (
    TasteProfile,
    build_taste_profile,
    detect_script_language,
    infer_all_skips,
    normalize_artist_name,
)

__all__ = [
    "TasteProfile",
    "build_taste_profile",
    "detect_script_language",
    "infer_all_skips",
    "normalize_artist_name",
]
