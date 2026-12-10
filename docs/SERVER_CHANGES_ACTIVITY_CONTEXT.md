# Server change request — activity context (browser tab + meeting) on Segments

**Owner:** Desktop team → TTS Server team
**Status:** Desktop side implemented and tested (schema v14). Server side not started.
**Contract impact:** additive and optional. An unmodified Server keeps receiving
exactly the payload it receives today.

---

## 1. Why

Today the Server receives one opaque application name per Segment:

```
chrome.exe   09:00 → 12:00
```

The Desktop already knows *what* the browser was showing — `YouTube`,
`Google Meet`, `Quarterly report` — and already shows it locally
(`chrome.exe · YouTube`). The Admin dashboard cannot answer the only question a
manager actually asks: *"nine hours of `chrome.exe` — doing what?"*

The Desktop also detects real meetings (`Google Meet on chrome.exe`,
`Zoom on zoom.exe`) and records them locally, but the Server never learns about
them, so meeting time is invisible in the dashboard.

This request makes both visible **without** sending a window title, a URL, a
page body or a keystroke.

---

## 2. What the Desktop sends today

`POST /api/Attendance/tracker/activity-segments`

```json
{
  "batchId": "6d0f5c62-1b2a-4a5f-9a3f-2f6b7c8d9e01",
  "segments": [
    {
      "segmentId": "a1b2c3d4-0000-4000-8000-000000000001",
      "attendanceId": 1234,
      "application": "chrome.exe",
      "startedAtUtc": "2026-12-07T09:12:03.000Z",
      "endedAtUtc": "2026-12-07T09:27:41.000Z"
    }
  ]
}
```

Nothing else changes: same route, same envelope, same per-item acknowledgement
(`saved` / `unchanged` / `refused` / `outside`), same idempotency by
`segmentId`.

---

## 3. What is added

Three **optional** fields on each Segment object, camelCase, same style as the
existing DTO:

| Field | Type | When present | Meaning |
|---|---|---|---|
| `context` | `string` (≤ 80 chars) | only when the surface has a label | Short human label of what was on screen inside that application — the site name for a browser tab (`YouTube`), the provider for a meeting (`Google Meet`). |
| `isMeeting` | `bool` | always together with `context` | `true` when that label is a live meeting. |
| `meetingProvider` | `string` (≤ 40 chars) | only when `isMeeting == true` | `Google Meet`, `Zoom`, `Microsoft Teams`, `Webex`, `Jitsi Meet`, `GoTo Meeting`, `Tencent Meeting`. |

### Example — browsing

```json
{
  "segmentId": "a1b2c3d4-0000-4000-8000-000000000002",
  "attendanceId": 1234,
  "application": "chrome.exe",
  "startedAtUtc": "2026-12-07T09:12:03.000Z",
  "endedAtUtc": "2026-12-07T09:27:41.000Z",
  "context": "YouTube",
  "isMeeting": false
}
```

### Example — a meeting in a browser tab

```json
{
  "segmentId": "a1b2c3d4-0000-4000-8000-000000000003",
  "attendanceId": 1234,
  "application": "chrome.exe",
  "startedAtUtc": "2026-12-07T10:00:00.000Z",
  "endedAtUtc": "2026-12-07T10:45:12.000Z",
  "context": "Google Meet",
  "isMeeting": true,
  "meetingProvider": "Google Meet"
}
```

### Example — a native meeting client

```json
{
  "segmentId": "a1b2c3d4-0000-4000-8000-000000000004",
  "attendanceId": 1234,
  "application": "zoom.exe",
  "startedAtUtc": "2026-12-07T11:00:00.000Z",
  "endedAtUtc": "2026-12-07T11:20:00.000Z",
  "context": "Zoom",
  "isMeeting": true,
  "meetingProvider": "Zoom"
}
```

### Rules the Desktop guarantees

- `context` is **omitted** (not `null`) when there is none. A Segment for
  `excel.exe` or `code.exe` looks exactly like today's payload.
- `isMeeting` is only sent together with `context`.
- `meetingProvider` is only sent when `isMeeting` is `true`.
- `context` is the **provider name** for a meeting, the **page title** for a
  browser tab (`How to fix the build - YouTube`, `Q3 salaries.xlsx - Google
  Sheets`), and empty for every other application. A native application's window
  title is never sent.
- `context` is the page title **as the site writes it**, for every site — there
  is no whitelist (decision 75, 2026-12-11). The Desktop strips the browser's own
  suffix (` - Google Chrome`) and the unread counter (`(3) Inbox`), keeps the
  rest, and caps it at **80 characters** with a trailing `…` when cut. The
  80-character column is therefore the expected size, not a ceiling nobody
  reaches: a long video title arrives at exactly 80 characters.
- The privacy notice states this: the page title is recorded, cut at 80
  characters, and deleted by the Server after 90 days. It is no longer described
  as "a label, never a page title".

---

## 4. Rollout — the capability flag (read this first)

The Desktop **does not send these fields until the Server says it can read
them.** That is deliberate: the Segment payload is immutable and stored for
audit, so a payload sent to a Server that silently drops a field loses that
information permanently.

**Required on the Server:** add one boolean to the tracker settings payload that
the Desktop already consumes (`settings` in the SignalR `Hello` and in the
settings message):

```json
{
  "trackingEnabled": true,
  "appTracking": true,
  "idleThresholdSeconds": 180,
  "presenceCheckMinutes": 3,
  "activityContextEnabled": true
}
```

- Until this field is `true`, the Desktop sends the old 5-field Segment and does
  **not** split Segments by tab. Nothing else changes.
- The moment it flips to `true`, new Segments carry `context` / `isMeeting`.
  No Desktop update, no restart, no user action.
- Turning it back to `false` (or removing it) is a full rollback: the Desktop
  immediately returns to the old payload. Segments already uploaded keep their
  context — that is intentional history, not corruption.

**Order of work:** ship steps 5 and 6 (storage + reading) → then flip the flag.
Never flip the flag before the storage column exists.

---

## 5. Server — storage

Add to the activity Segment entity (suggested names, match your conventions):

| Column | Type | Null | Notes |
|---|---|---|---|
| `Context` | `nvarchar(80)` | yes | `NULL` when the Desktop sent none. |
| `IsMeeting` | `bit` | no, default `0` | Index-friendly; do not derive it at read time only. |
| `MeetingProvider` | `nvarchar(40)` | yes | `NULL` unless `IsMeeting`. |

- Treat the three fields as **part of the immutable payload**: on a resend of an
  existing `segmentId` with identical values answer `unchanged`; if the values
  differ, keep the stored row and answer `conflict` (same policy you already
  apply to the other fields).
- Reject with `refused` only for a malformed value: `context` longer than 80
  characters, `isMeeting == true` without `meetingProvider`, or
  `meetingProvider` outside the closed list. Do not reject a Segment for an
  unknown provider name — accept and store it, so a future provider does not
  require a Server deploy.
- `application` + `context` is the natural unique label of a surface. Do not
  concatenate them into one string: keep them separate so reporting can group by
  application and drill down into context.

---

## 6. Server — reporting / dashboard

Minimum useful behaviour for `GET /api/Attendance/tracker/dashboard/client`
(and the Admin equivalent):

1. **Application breakdown** — each row becomes
   `{ application, context, seconds, isMeeting }` instead of
   `{ application, seconds }`. Rows with `context = null` behave exactly like
   today, so the existing UI keeps working while the new field is ignored.
2. **Meeting total** — `sum(seconds) where isMeeting = true` for the day. This
   is the number that matters to a manager: *"3h 20m in meetings"*. It must be a
   subset of the worked total, never an addition to it (the Desktop already
   counts meeting time inside the worked day; this is a breakdown, not extra
   time).
3. **Admin drill-down** — clicking `chrome.exe` in the Admin dashboard shows the
   context rows for that day (`YouTube 1h 12m`, `Google Meet 45m`,
   `Jira 2h 03m`).

The raw-events endpoint (`POST /api/Attendance/tracker/events`) is **not**
changing. Context is a Segment concept only.

---

## 7. Privacy — what will never be sent

The Desktop's public promise, unchanged:

- no keystrokes, no clipboard, no screenshots, no file names;
- no URLs, no page bodies, no email subjects;
- no window titles for native applications;
- `context` only for browsers (site label, ≤ 24 chars for a multi-word label,
  ≤ 40 for a one-word name) and for detected meetings (provider name);
- no context at all when the employee turns off **Show browser tab** in
  Settings, or when `appTracking` is `false` on the Server.

Please do not add a field that asks the Desktop for anything beyond this list.

---

## 8. Volume / performance

Once the flag is on, a Segment ends when the tab changes **and** the previous tab
had held the foreground for at least 15 seconds. A tab glance shorter than that
stays attributed to the tab it interrupted, so ordinary browsing does not
fragment the day into thousands of rows.

Expected order of magnitude for a heavy browser user: **100–300 Segments per
working day** (previously 20–60). Batch size and per-item acknowledgement are
unchanged, so no Server-side throttling change is expected — but please confirm
the batch limit still fits.

---

## 9. Acceptance tests for the Server side

1. With `activityContextEnabled` absent → a Segment without `context` is
   accepted exactly as today (regression check).
2. With the flag `true` → a Segment with `context` + `isMeeting: false` is
   stored and returned by the dashboard with its label.
3. A Segment with `isMeeting: true` + `meetingProvider` contributes to the
   meeting total for that day.
4. Re-sending the same `segmentId` with identical fields answers `unchanged`;
   the row is not duplicated.
5. A `context` of 81 characters is `refused` with a code the Desktop can log.
6. The dashboard's existing application totals are unchanged for days that
   predate the flag (all `context = null`).

---

## 10. Desktop-side status (for reference)

Already shipped in this repository:

- `time_tracker/core/meeting_detect.py` — classification of the foreground
  surface into a short label; meeting providers are a closed vocabulary.
- `time_tracker/core/remote_segments.py` — Segments split on tab change with a
  15-second dwell rule.
- `time_tracker/core/remote_capture.py` — builds the payload; the three fields
  are added only when the capability flag is on.
- `time_tracker/core/database.py` — schema v14, `remote_activity_segments.context`.
- `tests/test_activity_context_upload.py`, `tests/test_remote_segments.py` —
  cover the wire shape, the capability gate and the dwell rule.
