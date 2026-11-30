"""Transient ERP outages must not immediately revoke capture authority."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from time_tracker.system.tts_api import TrackerApiError
from time_tracker.ui.tray import TrayApp


class _FailingApi:
    def __init__(self, error: TrackerApiError) -> None:
        self.error = error

    def get_attendance_state(self):
        raise self.error

    def get_current_session(self):
        raise self.error


def _app_with_cached_state() -> tuple[TrayApp, SimpleNamespace, float]:
    app = object.__new__(TrayApp)
    app._server_state_lock = threading.RLock()
    cached = SimpleNamespace(attendance_active=True)
    received = time.monotonic() - 1
    app._attendance_state = cached
    app._attendance_state_status = "ready"
    app._attendance_state_received_monotonic = received
    app._evaluate_capture_eligibility = lambda: True
    return app, cached, received


def test_temporary_attendance_error_keeps_last_authoritative_state(caplog) -> None:
    app, cached, received = _app_with_cached_state()
    app.api_client = _FailingApi(TrackerApiError(503, "http_error", "Service Unavailable"))

    assert app._refresh_capture_authority() is True
    assert app._attendance_state is cached
    assert app._attendance_state_status == "ready"
    assert app._attendance_state_received_monotonic == received
    assert "status=503" in caplog.text


def test_definitive_attendance_error_clears_cached_state() -> None:
    app, _cached, _received = _app_with_cached_state()
    app.api_client = _FailingApi(TrackerApiError(403, "forbidden", "Access denied"))

    app._refresh_capture_authority()

    assert app._attendance_state is None
    assert app._attendance_state_status == "error"
    assert app._attendance_state_received_monotonic is None


def test_server_state_error_log_includes_http_status(caplog) -> None:
    app = object.__new__(TrayApp)
    app._server_state_lock = threading.RLock()
    app.api_client = _FailingApi(TrackerApiError(502, "http_error", "Bad Gateway"))
    app._server_snapshot = None
    app._signalr_status = "disconnected"
    app._server_load_state = "loading"
    app._server_request_in_progress = True
    app._was_connected_to_server = False
    app._connection_lost_notified = False
    app._on_notification = lambda *_args: None
    app._on_server_state_change = lambda: None
    app._evaluate_capture_eligibility = lambda: True

    app._server_request_worker(load_hello=False)

    assert app._server_load_state == "offline"
    assert "status=502" in caplog.text
    assert app._server_request_in_progress is False
