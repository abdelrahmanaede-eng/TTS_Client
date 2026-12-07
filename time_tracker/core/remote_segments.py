"""Pure helpers for candidate Remote Work activity Segments.

This module has no network behavior and does not define a server API contract.
It only converts existing local activity evidence into immutable local candidates.

A Segment is one continuous foreground surface: the executable (``chrome.exe``)
plus, when the Server accepts it, the short local context label (``YouTube``,
``Google Meet``). The context is what makes a browser readable — otherwise a
whole morning of YouTube and a whole afternoon of work collapse into one opaque
``chrome.exe`` row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

#: A context change only splits a Segment once the current one has lasted this
#: long. Without it, every tab switch would close a Segment and one hour of
#: browsing would upload a hundred two-second rows. A glance shorter than this
#: stays attributed to the surface it interrupted, which is also the more honest
#: description of where the attention actually was.
MIN_CONTEXT_SECONDS = 15


@dataclass(frozen=True)
class RemoteActivitySegment:
    attendance_id: str
    project_id: str | None
    project_name: str | None
    application: str | None
    start_epoch: int
    end_epoch: int
    #: Short local label of the surface (``YouTube``, ``Google Meet``). Empty for
    #: every non-browser application that is not in a meeting.
    context: str | None = None

    @property
    def start_utc(self) -> str:
        return datetime.fromtimestamp(self.start_epoch, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    @property
    def end_utc(self) -> str:
        return datetime.fromtimestamp(self.end_epoch, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_continuous_remote_segments(
    records: Iterable[Sequence[object]],
    *,
    grace_seconds: int = 180,
    include_context: bool = False,
) -> list[RemoteActivitySegment]:
    """Build candidate Segments without crossing remote, application or tab boundaries.

    Each record is ``(ts, app, source, local_project_id, attendance_id,
    remote_project_id, remote_project_name[, context])``. The trailing context is
    optional so every older caller keeps working, and it is only used when
    ``include_context`` is set — that is the Server's ``activityContextEnabled``
    capability, so a Server that does not know the field never receives it and
    never sees a Segment split it cannot explain.
    """
    normalized: list[tuple[int, str, str, str | None, str | None, str | None, str]] = []
    for record in sorted(records, key=lambda item: int(item[0])):
        if len(record) < 7:
            continue
        ts = int(record[0])
        app = str(record[1] or "Unknown")
        attendance_id = str(record[4]) if record[4] is not None else ""
        project_id = str(record[5]) if record[5] is not None else None
        project_name = str(record[6]) if record[6] is not None else None
        if not attendance_id:
            continue
        context = ""
        if include_context and len(record) > 7 and record[7]:
            context = str(record[7]).strip()
        normalized.append((ts, app, attendance_id, project_id, project_name, str(record[2]), context))

    if not normalized:
        return []

    grace = max(0, int(grace_seconds))
    segments: list[RemoteActivitySegment] = []
    start_ts = normalized[0][0]
    last_ts = normalized[0][0]
    app = normalized[0][1]
    attendance_id = normalized[0][2]
    project_id = normalized[0][3]
    project_name = normalized[0][4]
    context = normalized[0][6]

    for ts, next_app, next_attendance_id, next_project_id, next_project_name, _source, next_context in normalized[1:]:
        gap = ts - last_ts
        boundary = (
            next_app != app
            or next_attendance_id != attendance_id
            or next_project_id != project_id
            or gap > grace
        )
        # A tab change is a boundary only once the current surface has held the
        # attention for ``MIN_CONTEXT_SECONDS`` (see the constant's docstring).
        if not boundary and next_context != context and (last_ts - start_ts) >= MIN_CONTEXT_SECONDS:
            boundary = True
        if boundary:
            end_ts = min(last_ts + grace, ts)
            if end_ts > start_ts:
                segments.append(
                    RemoteActivitySegment(
                        attendance_id=attendance_id,
                        project_id=project_id,
                        project_name=project_name,
                        application=app,
                        start_epoch=start_ts,
                        end_epoch=end_ts,
                        context=context or None,
                    )
                )
            start_ts = ts
            last_ts = ts
            app = next_app
            attendance_id = next_attendance_id
            project_id = next_project_id
            project_name = next_project_name
            context = next_context
        else:
            last_ts = ts

    end_ts = last_ts + grace
    if end_ts > start_ts:
        segments.append(
            RemoteActivitySegment(
                attendance_id=attendance_id,
                project_id=project_id,
                project_name=project_name,
                application=app,
                start_epoch=start_ts,
                end_epoch=end_ts,
                context=context or None,
            )
        )
    return segments
