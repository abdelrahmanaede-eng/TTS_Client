"""The tray icon answers one question: is my time being recorded right now?

The owner asked for it in as many words (2026-12-13): *"as long as TTS is not
recording, the red corner is the one showing, so I know whether it is recording
or not"*. The icon used to follow ``tracker.current_status`` alone, so a session
that stopped being counted — the shift ended, the phone clocked out, the device
went offline, tracking switched off — kept a green badge while the status string
still read "Active". Nothing else in the app is always on screen, so that badge
is the only answer the employee gets without opening the menu.
"""

from __future__ import annotations

import colorsys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from time_tracker.core.config import Config
from time_tracker.core.database import Database
from time_tracker.core.tracker import ActivityTracker
from time_tracker.ui import tray as tray_module
from time_tracker.ui.tray import NOT_RECORDING_STATE, TrayApp


class _Tracker:
    """The three things the icon reads, and nothing else."""

    def __init__(self, *, status: str = "Active", capture: bool = True, paused: bool = False) -> None:
        self.current_status = status
        self.capture_allowed = capture
        self._paused = paused

    def is_paused(self) -> bool:
        return self._paused


def _app(*, status: str = "Active", capture: bool = True, paused: bool = False) -> TrayApp:
    app = object.__new__(TrayApp)
    app.config = SimpleNamespace(language="en")
    app.tracker = _Tracker(status=status, capture=capture, paused=paused)
    app._icons = {}
    app._load_icons()
    app._icon = MagicMock()
    app._current_icon_state = "Active"
    app._capture_policy = None
    return app


# ----------------------------------------------------------------------
# The mapping: red means "not recording", green/yellow mean "recording"
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "kwargs, expected",
    [
        # Recording.
        ({"status": "Active"}, "Active"),
        ({"status": "Idle"}, "Idle"),
        ({"status": "In Meeting"}, "In Meeting"),
        ({"status": "Overtime"}, "Overtime"),
        # Not recording, whatever the status string still says.
        ({"status": "Active", "capture": False}, NOT_RECORDING_STATE),
        ({"status": "Idle", "capture": False}, NOT_RECORDING_STATE),
        ({"status": "In Meeting", "capture": False}, NOT_RECORDING_STATE),
        ({"status": "Active", "paused": True}, NOT_RECORDING_STATE),
        # A crashed tick is red too — it is not counting anything either.
        ({"status": "Error", "capture": False}, NOT_RECORDING_STATE),
    ],
)
def test_display_state_follows_recording_not_status(kwargs: dict, expected: str) -> None:
    assert _app(**kwargs)._display_icon_state() == expected


def test_a_broken_tick_under_a_live_session_keeps_its_own_badge() -> None:
    """Grey survives for "should be recording but the tick crashed"."""
    assert _app(status="Error", capture=True)._display_icon_state() == "Error"


# ----------------------------------------------------------------------
# Applying it to the tray
# ----------------------------------------------------------------------
def test_the_red_image_is_applied_when_recording_stops() -> None:
    app = _app(status="Active", capture=False)

    app._refresh_tray_icon()

    assert app._current_icon_state == NOT_RECORDING_STATE
    assert app._icon.icon is app._icons[NOT_RECORDING_STATE]


def test_the_green_image_returns_when_recording_resumes() -> None:
    app = _app(status="Active", capture=False)
    app._refresh_tray_icon()

    app.tracker.capture_allowed = True
    app._refresh_tray_icon()

    assert app._current_icon_state == "Active"
    assert app._icon.icon is app._icons["Active"]


def test_an_unchanged_state_does_not_touch_the_icon() -> None:
    app = _app(status="Active")
    app._refresh_tray_icon()

    app._icon.reset_mock()
    app._refresh_tray_icon()

    app._icon.icon.assert_not_called()
    # The tooltip is still refreshed: the worked total moves every tick.
    assert app._icon.title is not None


def test_refresh_without_a_tray_icon_is_silent() -> None:
    app = _app(status="Active", capture=False)
    app._icon = None

    app._refresh_tray_icon()  # must not raise


# ----------------------------------------------------------------------
# The asset itself: red, not the old orange
# ----------------------------------------------------------------------
def _badge_hue(path: Path) -> float:
    from PIL import Image

    image = Image.open(path).convert("RGBA")
    pixels = image.load()
    width, height = image.size
    hues = []
    for x in range(width):
        for y in range(height):
            r, g, b, a = pixels[x, y]
            if a < 200:
                continue
            hue, lightness, saturation = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
            if saturation > 0.5 and lightness > 0.2:
                hues.append(hue * 360)
    assert hues, f"{path.name} has no coloured badge"
    return sum(hues) / len(hues)


def test_the_not_recording_badge_is_red() -> None:
    """Hue near 0°/360°. Orange (#fa7c13) sat at 27° and read as "amber"."""
    path = Path(tray_module.get_asset_path("icon_paused.png"))
    hue = _badge_hue(path)

    assert hue > 340 or hue < 10, f"the not-recording badge is {hue:.0f}°, not red"


def test_every_icon_in_the_map_exists() -> None:
    for state, (filename, _fallback) in tray_module.ICON_COLOR_MAP.items():
        assert Path(tray_module.get_asset_path(filename)).exists(), f"{state} has no icon"


# ----------------------------------------------------------------------
# Wiring: the permission moving must redraw the icon by itself
# ----------------------------------------------------------------------
def test_an_eligibility_change_redraws_the_icon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shift ending moves no status string, so it has to redraw here."""
    db = Database(tmp_path / "data.db")
    config = Config(language="en")
    tracker = ActivityTracker(db, config)
    app = TrayApp(db, config, tracker, auth_session=MagicMock(), api_client=MagicMock())
    app._on_notification = lambda message, title="": None

    redraws: list[bool] = []
    monkeypatch.setattr(TrayApp, "_refresh_tray_icon", lambda self: redraws.append(True))

    TrayApp._evaluate_capture_eligibility(app)

    assert redraws, "evaluating the Server permission must redraw the tray icon"
