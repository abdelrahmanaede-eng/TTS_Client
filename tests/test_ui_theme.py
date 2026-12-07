"""The native windows must follow the same palette as the dashboard."""

from __future__ import annotations

from types import SimpleNamespace

from time_tracker.ui import theme as theme_module
from time_tracker.ui.theme import (
    PALETTES,
    UI,
    active_theme,
    normalize_theme,
    palette_for,
    set_active_theme,
)


def _reset() -> None:
    set_active_theme("light")


def test_three_palettes_match_the_dashboard_choices() -> None:
    assert set(PALETTES) == {"light", "dark", "warm"}


def test_unknown_theme_falls_back_to_light() -> None:
    assert normalize_theme("neon") == "light"
    assert normalize_theme(None) == "light"
    assert normalize_theme("  DARK ") == "dark"


def test_set_active_theme_switches_the_proxy() -> None:
    try:
        set_active_theme("dark")
        assert active_theme() == "dark"
        assert UI.card == PALETTES["dark"].card
        assert UI.navy == PALETTES["dark"].navy

        set_active_theme("warm")
        assert UI.bg == PALETTES["warm"].bg
    finally:
        _reset()


def test_palette_for_reads_the_config_value() -> None:
    assert palette_for(SimpleNamespace(dashboard_theme="warm")) is PALETTES["warm"]
    assert palette_for(SimpleNamespace(dashboard_theme="bogus")) is PALETTES["light"]


def test_dark_palette_is_actually_dark() -> None:
    dark = PALETTES["dark"]
    assert dark.text != dark.bg
    # A dark window must not carry a white card or a white body.
    assert dark.card != "#ffffff"
    assert dark.bg != "#f4f5f7"


def test_every_palette_defines_the_same_tokens() -> None:
    fields = set(PALETTES["light"].__dataclass_fields__)
    for name, pal in PALETTES.items():
        assert set(pal.__dataclass_fields__) == fields, name
        for field in fields:
            value = getattr(pal, field)
            assert isinstance(value, str) and value.startswith("#"), (name, field)


def test_ttk_restyle_is_skipped_on_the_light_theme() -> None:
    # Light keeps the native Windows widgets exactly as before.
    try:
        set_active_theme("light")
        assert theme_module.apply_ttk_theme(None) is False
    finally:
        _reset()
