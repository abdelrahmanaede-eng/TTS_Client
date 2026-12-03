"""``GET api/Attendance/clock-in/options`` parsing — the real envelope.

The Server answers with ``ClockInOptionsDto``: the project array is
``projects``, sitting beside ``requiresProjectSelection`` and the pending
project request. The client used to look only for ``items``/``options``/
``data``/``result``, so every live response failed with "Clock-in options
response must be a list." and the Projects section fell back to "Server
unavailable" — the list never refreshed, whatever the account held.

These tests pin the real shape (captured from the live API on 2026-12-03) and
the ``trackerAllowed`` flag the Server sends on each option.
"""

from __future__ import annotations

import pytest

from time_tracker.system.tts_api import (
    TrackerApiError,
    parse_clock_in_options,
)

#: Verbatim shape of the live response for one on-site project whose desktop
#: tracker is off (project 13 "AI TEAM", tenant demo account).
LIVE_PAYLOAD = {
    "requiresProjectSelection": False,
    "requiresProjectRequest": False,
    "hasPendingProjectRequest": True,
    "isOutsource": False,
    "projects": [
        {
            "projectId": 13,
            "name": "AI TEAM",
            "workType": "on_site",
            "isFlexible": False,
            "latitude": 31.2104765,
            "longitude": 29.9215637,
            "radiusMeters": 50,
            "wfhRequestId": None,
            "wfhType": None,
            "pendingWfhRequestId": None,
            "wfhRequestAllowedNow": False,
            "workFromHomeAllowed": True,
            "flexibleOnSite": False,
            "trackerAllowed": False,
        }
    ],
    "approvedProjectRequest": None,
    "pendingProjectRequest": {"id": 4, "status": "Pending"},
}


def test_projects_envelope_is_parsed() -> None:
    options = parse_clock_in_options(LIVE_PAYLOAD)

    assert len(options) == 1
    option = options[0]
    assert option.project_id == 13
    assert option.name == "AI TEAM"
    assert option.work_type == "on_site"
    assert option.work_from_home_allowed is True
    assert option.is_flexible is False


def test_tracker_allowed_is_read_from_the_option() -> None:
    """``Project.TrackerAllowed`` arrives on the option (TTS-11)."""
    (option,) = parse_clock_in_options(LIVE_PAYLOAD)

    assert option.tracker_allowed is False


def test_tracker_allowed_is_none_when_the_server_omits_it() -> None:
    """An older Server without the field must not be read as "off"."""
    payload = {
        "projects": [
            {
                "projectId": 7,
                "name": "Remote team",
                "workType": "remote",
                "isFlexible": True,
                "workFromHomeAllowed": True,
                "flexibleOnSite": False,
            }
        ]
    }

    (option,) = parse_clock_in_options(payload)

    assert option.tracker_allowed is None


def test_bare_list_still_parses() -> None:
    """The documented ``ClockInProjectOptionDto[]`` form stays supported."""
    payload = [
        {
            "projectId": 5,
            "name": "Legacy",
            "workType": "remote",
            "isFlexible": False,
            "workFromHomeAllowed": True,
            "flexibleOnSite": False,
        }
    ]

    (option,) = parse_clock_in_options(payload)

    assert option.project_id == 5


def test_missing_collection_is_still_an_error() -> None:
    with pytest.raises(TrackerApiError):
        parse_clock_in_options({"requiresProjectSelection": False})
