"""Windows corner toasts are opt-in: the desktop stays quiet by default.

The owner asked for no pop-up notifications on the side of the Windows screen.
A single switch (``config.enable_notifications``) gates every toast, and all
call sites must funnel through ``TrayApp._on_notification`` so none can bypass
it. These tests keep both halves of that contract.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from time_tracker.core.config import Config, load_config
from time_tracker.ui.tray import TrayApp


def _bare_app(config: Config, icon: MagicMock) -> TrayApp:
    """A TrayApp with only the fields the notification helper reads."""
    app = object.__new__(TrayApp)
    app.config = config
    app._icon = icon
    return app


def test_notifications_default_off() -> None:
    assert Config().enable_notifications is False


def test_existing_config_without_key_stays_quiet(tmp_path: Path) -> None:
    """An installed build's old config.json must not start toasting."""
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"language": "ar"}), encoding="utf-8")
    assert load_config(cfg_path).enable_notifications is False


def test_opt_in_round_trips_and_is_honoured(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    enabled = Config(enable_notifications=True)
    enabled.save(cfg_path)
    assert load_config(cfg_path).enable_notifications is True

    icon = MagicMock()
    _bare_app(load_config(cfg_path), icon)._on_notification("hello", "BUSSMA")
    icon.notify.assert_called_once_with("hello", "BUSSMA")


def test_no_toast_when_disabled() -> None:
    icon = MagicMock()
    _bare_app(Config(enable_notifications=False), icon)._on_notification("hello", "BUSSMA")
    icon.notify.assert_not_called()


def test_missing_icon_is_still_quiet() -> None:
    """No tray icon (headless / early startup) must not raise or toast."""
    app = _bare_app(Config(enable_notifications=True), MagicMock())
    app._icon = None
    app._on_notification("hello", "BUSSMA")


def test_bad_opt_in_value_is_not_trusted(tmp_path: Path) -> None:
    """A corrupt/stale value must fall back to quiet, never to toasting."""
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"enable_notifications": "maybe"}), encoding="utf-8")
    assert load_config(cfg_path).enable_notifications is False


def test_no_direct_notify_call_site_outside_the_helper() -> None:
    """Guard the second half of the contract at source level.

    A future menu action that calls ``self._icon.notify`` directly would skip
    the config check and re-introduce the corner pop-ups.
    """
    source_path = Path(__file__).resolve().parents[1] / "time_tracker" / "ui" / "tray.py"
    assert source_path.exists()
    source = source_path.read_text(encoding="utf-8")
    # The only literal .notify( call left is inside _on_notification.
    assert source.count("._icon.notify(") == 1


def test_helper_reads_config_at_call_time() -> None:
    """A config swap (e.g. saving Settings) must change behaviour immediately."""
    icon = MagicMock()
    app = _bare_app(Config(enable_notifications=False), icon)
    app._on_notification("one", "BUSSMA")
    app.config = SimpleNamespace(enable_notifications=True)
    app._on_notification("two", "BUSSMA")
    icon.notify.assert_called_once_with("two", "BUSSMA")
