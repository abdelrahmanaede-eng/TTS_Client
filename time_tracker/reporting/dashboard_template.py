"""Self-contained HTML template for the BUSSMA_TTS dashboard.

The template is a plain (non f-string) string so that CSS/JS braces and JS
template literals can be written naturally. ``generate_dashboard_html`` fills in
the ``__TT_*__`` placeholders with the JSON payload, the loopback server port
and the loopback bearer token.

Design notes
------------
* Fully bilingual (English / Arabic) with runtime RTL switching.
* All dates are formatted with explicit, locale-independent helpers so the page
  never inherits the OS/browser Arabic AM-PM markers (which used to produce
  mangled strings such as ``ص 1: 2026/12/``).
* The 14-day trend strip shows which days are empty *before* the user clicks
  them, and every day change raises an undoable toast so an accidental click
  can never look like "my data disappeared".
"""

DASHBOARD_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" dir="ltr" data-theme="__TT_THEME__">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta http-equiv="Referrer-Policy" content="no-referrer">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; script-src-elem 'unsafe-inline'; script-src-attr 'none'; style-src 'unsafe-inline'; img-src data:; connect-src http://127.0.0.1:* http://localhost:*; font-src data:">
<title>BUSSMA_TTS — Time Tracking System | Bussma</title>
<style>
  /* Three selectable palettes. `data-theme` on <html> switches every token. */
  html[data-theme="light"] {
    --bg: #f4f5f7;
    --surface: #ffffff;
    --surface-2: #fbfcfd;
    --surface-3: #f1f3f5;
    --border: #e4e7eb;
    --border-soft: #eef0f3;
    --text: #1b1f24;
    --text-dim: #5a6472;
    --text-faint: #8b949e;
    --accent: #1f6feb;
    --accent-deep: #1a5fcc;
    --accent-soft: rgba(31, 111, 235, 0.10);
    --work: #4e9a73;
    --work-2: #c0dd97;
    --meeting: #d85a30;
    --overtime: #378add;
    --project: #7f77dd;
    --ok: #3b6d11;
    --warn: #854f0b;
    --danger: #a32d2d;
    --shadow: 0 1px 2px rgba(16, 24, 40, 0.05);
    --track: rgba(27, 31, 36, 0.06);
  }
  html[data-theme="dark"] {
    --bg: #0e1116;
    --surface: #151a21;
    --surface-2: #171d25;
    --surface-3: #1b222c;
    --border: #232a33;
    --border-soft: #1d242d;
    --text: #e6eaf0;
    --text-dim: #9ba5b4;
    --text-faint: #6f7a8a;
    --accent: #2f81f7;
    --accent-deep: #1f6feb;
    --accent-soft: rgba(47, 129, 247, 0.14);
    --work: #4e9a73;
    --work-2: #2e5a44;
    --meeting: #e0704a;
    --overtime: #5b9be8;
    --project: #9a93e8;
    --ok: #7bc47f;
    --warn: #fbbf24;
    --danger: #e5706b;
    --shadow: none;
    --track: rgba(230, 234, 240, 0.08);
  }
  html[data-theme="warm"] {
    --bg: #f8f3ea;
    --surface: #fffdfa;
    --surface-2: #fdf9f2;
    --surface-3: #f2eade;
    --border: #e8dfd2;
    --border-soft: #f0e9de;
    --text: #2b2622;
    --text-dim: #6e6357;
    --text-faint: #94887a;
    --accent: #0f6e56;
    --accent-deep: #0b5a46;
    --accent-soft: rgba(15, 110, 86, 0.10);
    --work: #4e9a73;
    --work-2: #c0dd97;
    --meeting: #b4532a;
    --overtime: #2f6f9e;
    --project: #7a6ba8;
    --ok: #3b6d11;
    --warn: #854f0b;
    --danger: #a32d2d;
    --shadow: 0 1px 2px rgba(64, 48, 24, 0.05);
    --track: rgba(43, 38, 34, 0.06);
  }

  :root {
    --radius-lg: 16px;
    --radius: 12px;
    --radius-sm: 9px;
    --font: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    --font-ar: "Segoe UI", Tahoma, "Noto Sans Arabic", "Cairo", "Dubai", Arial, sans-serif;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }

  body {
    min-height: 100vh;
    background: var(--bg);
    color: var(--text);
    font-family: var(--font);
    font-size: 14px;
    line-height: 1.6;
    padding: 26px 26px 64px;
    -webkit-font-smoothing: antialiased;
  }
  html[dir="rtl"] body { font-family: var(--font-ar); }

  .container { max-width: 1280px; margin: 0 auto; }

  /* ---------------- Top bar (flat, no card) ---------------- */
  .topbar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 20px; flex-wrap: wrap;
    padding: 0 2px 18px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 18px;
  }
  .brand { display: flex; align-items: center; gap: 12px; min-width: 0; }
  .brand-badge {
    width: 38px; height: 38px; flex: none;
    border-radius: 11px;
    background: var(--accent);
    display: flex; align-items: center; justify-content: center;
    font-size: 19px;
    color: #fff;
  }
  .brand h1 { font-size: 17px; font-weight: 600; letter-spacing: -0.2px; }
  .brand p { font-size: 12.5px; color: var(--text-faint); margin-top: 1px; }
  .brand p a { color: var(--accent); text-decoration: none; }
  .brand p a:hover { text-decoration: underline; }

  .topbar-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

  .seg-switch {
    display: inline-flex; padding: 2px; gap: 2px;
    background: var(--surface-3);
    border-radius: 999px;
  }
  .seg-btn {
    border: 0; background: transparent; color: var(--text-dim);
    font-family: inherit; font-size: 12px; font-weight: 500;
    padding: 5px 11px; border-radius: 999px; cursor: pointer;
    transition: background 0.16s, color 0.16s;
  }
  .seg-btn:hover { color: var(--text); }
  .seg-btn.active { background: var(--surface); color: var(--text); box-shadow: var(--shadow); }
  .seg-btn .dot {
    display: inline-block; width: 9px; height: 9px; border-radius: 50%;
    margin-inline-end: 5px; vertical-align: middle;
  }
  .theme-seg .seg-btn { padding: 7px 9px; line-height: 0; }
  .theme-seg .seg-btn .dot { margin: 0; }

  .btn {
    display: inline-flex; align-items: center; gap: 6px;
    background: var(--surface);
    color: var(--text);
    border: 1px solid var(--border);
    padding: 8px 14px;
    border-radius: var(--radius-sm);
    font-family: inherit;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.16s, border-color 0.16s;
    white-space: nowrap;
  }
  .btn:hover { border-color: var(--text-faint); }
  .btn-primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  .btn-primary:hover { background: var(--accent-deep); border-color: var(--accent-deep); }
  .btn-ghost { background: transparent; color: var(--accent); border-color: var(--border); }
  .btn-ghost:hover { background: var(--accent-soft); }
  .btn-sm { padding: 5px 10px; font-size: 12.5px; }

  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    font-size: 11.5px; font-weight: 500;
    padding: 5px 11px; border-radius: 999px;
    background: var(--surface-3);
    color: var(--text-dim);
    white-space: nowrap;
  }
  .pill-ok { background: var(--accent-soft); color: var(--accent); }
  .pill-warn { background: rgba(186, 117, 23, 0.14); color: var(--warn); }
  .pill-down { background: rgba(163, 45, 45, 0.12); color: var(--danger); }
  .pill-live { background: var(--accent-soft); color: var(--accent); }

  /* ---------------- Sticky day bar ---------------- */
  .daybar {
    position: sticky; top: 8px; z-index: 40;
    display: flex; align-items: center; justify-content: space-between;
    gap: 14px; flex-wrap: wrap;
    margin-bottom: 18px;
    padding: 10px 14px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: var(--radius);
  }
  .day-filter-bar { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
  .day-filter-label {
    font-size: 12px; font-weight: 500; color: var(--text-faint);
    margin-inline-end: 2px;
  }
  .filter-arrow-btn {
    width: 32px; height: 32px;
    display: inline-flex; align-items: center; justify-content: center;
    background: var(--surface); color: var(--text-dim);
    border: 1px solid var(--border); border-radius: var(--radius-sm);
    cursor: pointer; font-size: 11px; line-height: 1;
    transition: background 0.16s, color 0.16s;
  }
  .filter-arrow-btn:hover { background: var(--accent-soft); color: var(--accent); }

  .date-picker-input, .date-dropdown {
    background: var(--surface);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 7px 10px;
    border-radius: var(--radius-sm);
    font-size: 13px;
    font-family: inherit;
    outline: none;
    cursor: pointer;
  }
  .date-picker-input:focus, .date-dropdown:focus { border-color: var(--accent); }
  .date-dropdown { max-width: 250px; }
  .btn-today { background: transparent; color: var(--accent); }
  .btn-today:hover { background: var(--accent-soft); border-color: var(--accent); }

  .active-day-chip {
    display: inline-flex; align-items: center; gap: 9px;
    padding: 6px 13px;
    border-radius: 999px;
    background: var(--accent-soft);
    font-size: 13px;
    max-width: 100%;
  }
  .active-day-chip .chip-label {
    font-size: 11px; color: var(--accent); font-weight: 500;
  }
  .active-day-chip .chip-date { font-weight: 600; }
  .active-day-chip .chip-hours {
    font-weight: 600; color: var(--accent);
    padding-inline-start: 9px; border-inline-start: 1px solid var(--border);
  }

  /* ---------------- Tabs ---------------- */
  .view-tabs { display: flex; gap: 6px; flex-wrap: wrap; margin-bottom: 18px; }
  .tab-btn {
    display: inline-flex; align-items: center; gap: 7px;
    background: transparent;
    border: 1px solid transparent;
    color: var(--text-dim);
    padding: 8px 15px;
    border-radius: var(--radius-sm);
    font-family: inherit;
    font-size: 13.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.16s, color 0.16s;
  }
  .tab-btn:hover { background: var(--surface-3); color: var(--text); }
  .tab-btn.active { background: var(--surface); color: var(--text); border-color: var(--border); box-shadow: var(--shadow); }

  /* ---------------- Banners ---------------- */
  .banner {
    display: none;
    align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
    padding: 12px 16px;
    border-radius: var(--radius);
    font-size: 13px;
    margin-bottom: 16px;
  }
  .banner.show { display: flex; }
  .banner-warn { background: rgba(186, 117, 23, 0.10); color: var(--warn); }
  .banner-danger { background: rgba(163, 45, 45, 0.10); color: var(--danger); }
  .banner-info { background: var(--surface-3); color: var(--text-dim); }
  .banner-text { display: flex; align-items: center; gap: 9px; }

  /* ---------------- KPI tiles ---------------- */
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    gap: 12px;
    margin-bottom: 16px;
  }
  .kpi-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px 15px;
    box-shadow: var(--shadow);
    transition: border-color 0.16s;
  }
  .kpi-card:hover { border-color: var(--text-faint); }
  .kpi-title {
    display: flex; align-items: center; gap: 7px;
    font-size: 12px; font-weight: 500; color: var(--text-dim);
  }
  .kpi-title .kpi-mark { width: 7px; height: 7px; border-radius: 50%; flex: none; }
  .kpi-worked .kpi-mark { background: var(--work); }
  .kpi-ot .kpi-mark { background: var(--overtime); }
  .kpi-meeting .kpi-mark { background: var(--meeting); }
  .kpi-val {
    font-size: 27px; font-weight: 600; letter-spacing: -0.6px;
    margin: 6px 0 2px;
    font-variant-numeric: tabular-nums;
  }
  .kpi-sub { font-size: 12px; color: var(--text-faint); }

  /* ---------------- Cards ---------------- */
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 18px 20px;
    margin-bottom: 16px;
    box-shadow: var(--shadow);
  }
  .card-title {
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px; flex-wrap: wrap;
    font-size: 14px; font-weight: 600;
    margin-bottom: 14px;
  }
  .card-sub { font-size: 12px; font-weight: 400; color: var(--text-faint); }
  .card-hint { font-size: 12px; font-weight: 400; color: var(--text-faint); }

  .legend { display: flex; align-items: center; gap: 12px; font-size: 11.5px; color: var(--text-dim); font-weight: 400; }
  .legend i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; margin-inline-end: 4px; }

  /* ---------------- Trend strip ---------------- */
  /* No `direction` here: the strip follows the page (LTR in English, RTL in
     Arabic) so the first day of the window always sits on the side the reader
     starts from. renderHistory() pins it explicitly per language. */
  .history-bars {
    display: flex; align-items: stretch; gap: 6px;
    height: 142px;
    overflow-x: auto;
  }
  .history-col {
    flex: 1 1 0;
    min-width: 38px;
    display: flex; flex-direction: column; justify-content: flex-end; align-items: center;
    gap: 6px;
    padding: 6px 3px 4px;
    border-radius: var(--radius-sm);
    cursor: pointer;
    transition: background 0.16s;
    user-select: none;
  }
  .history-col:hover { background: var(--surface-3); }
  .history-col.active-day { background: var(--accent-soft); }
  .bar-track {
    flex: none;
    width: 100%;
    height: 92px;
    display: flex; flex-direction: column-reverse; align-items: center;
    justify-content: flex-start;
    gap: 2px;
  }
  .bar-fill, .bar-ot, .bar-meeting {
    width: 100%; max-width: 44px;
    flex: none;
    border-radius: 4px;
    background: var(--work);
    transition: height 0.35s ease;
  }
  .bar-ot { background: var(--overtime); }
  .bar-meeting { background: var(--meeting); }
  .history-col.is-empty .bar-fill {
    background: var(--track);
  }
  .history-col.is-unknown .bar-fill {
    background: transparent;
    box-shadow: inset 0 0 0 1px var(--border);
  }
  .history-col.is-unknown .day-label,
  .history-col.is-unknown .day-num { opacity: 0.45; }
  .day-label { font-size: 11px; color: var(--text-faint); white-space: nowrap; }
  .history-col.active-day .day-label { color: var(--accent); font-weight: 600; }
  .day-num { font-size: 10px; color: var(--text-faint); opacity: 0.7; }

  /* ---------------- Official server tab ---------------- */
  .official-pills { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
  .kpi-shift .kpi-mark { background: transparent; box-shadow: inset 0 0 0 1.5px var(--text-faint); }
  .kpi-overtime .kpi-mark { background: var(--overtime); }
  .shift-bar {
    display: flex; align-items: stretch;
    width: 100%; height: 34px;
    border-radius: 10px; overflow: hidden; gap: 3px;
    background: var(--track);
  }
  .shift-bar > span {
    height: 100%;
    display: flex; align-items: center; justify-content: center;
    font-size: 11px; font-weight: 600; color: #fff;
    min-width: 3px; overflow: hidden; white-space: nowrap;
    transition: width 0.4s ease;
  }
  .shift-seg-active { background: var(--work); }
  .shift-legend {
    display: flex; flex-wrap: wrap; gap: 8px 20px;
    margin-top: 12px; font-size: 12px; color: var(--text-dim);
  }
  .shift-legend > span { display: inline-flex; align-items: center; gap: 7px; }
  .shift-legend i { width: 9px; height: 9px; border-radius: 3px; flex: none; }
  .shift-legend b { color: var(--text); font-weight: 600; }
  .official-bars { height: 150px; }
  .official-bars.is-empty-state { display: block; height: auto; min-height: 0; }
  #official-content.is-refreshing { opacity: 0.5; transition: opacity 0.15s ease; }
  /* The Official strip is a day picker, like the summary trend — so it reads
     as clickable instead of looking like a static chart. */
  .official-col { cursor: pointer; }
  .official-col:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .app-meta { font-size: 12px; color: var(--text-dim); white-space: nowrap; }
  /* The apps that shared a session block with its source app. */
  .block-apps { font-size: 11px; color: var(--text-dim); margin-top: 3px; line-height: 1.4; }

  /* ---------------- Comparison tiles ---------------- */
  .cmp-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
    gap: 10px;
  }
  .cmp-tile {
    background: var(--surface-3);
    border-radius: var(--radius-sm);
    padding: 12px 14px;
  }
  .cmp-label { font-size: 11.5px; color: var(--text-dim); }
  .cmp-value {
    font-size: 20px; font-weight: 600; letter-spacing: -0.3px;
    margin: 3px 0 2px; font-variant-numeric: tabular-nums;
  }
  .cmp-foot { display: flex; align-items: center; gap: 8px; font-size: 11.5px; color: var(--text-faint); }
  .cmp-note { margin-top: 10px; font-size: 12px; color: var(--text-faint); }
  .delta-up { color: var(--ok); font-weight: 600; }
  .delta-down { color: var(--danger); font-weight: 600; }
  .delta-flat { color: var(--text-faint); font-weight: 600; }

  /* ---------------- Grids ---------------- */
  .content-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
    gap: 16px;
    margin-bottom: 16px;
  }
  .content-grid > .card { margin-bottom: 0; height: 100%; }

  .app-item { margin-bottom: 14px; }
  .app-item:last-child { margin-bottom: 0; }
  .app-header {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; font-size: 13px; margin-bottom: 6px;
  }
  .app-name {
    display: inline-flex; align-items: center; gap: 7px;
    font-weight: 500; min-width: 0; flex: 1 1 auto;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  /* A browser row is `chrome.exe · <page title>`: the executable keeps its
     width, the tab title absorbs the ellipsis, and the duration never shrinks. */
  .app-name-text {
    display: flex; align-items: center; min-width: 0;
  }
  .app-exe { flex: none; }
  .app-sep { flex: none; padding: 0 5px; color: var(--text-faint); }
  .app-ctx {
    min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .app-header > span:last-child { flex: none; }
  /* The tab slices of a rolled-up browser, on their own line under the
     executable: the app keeps one row and one total, the sites stay visible.
     The line is deliberately one ellipsised row (it must not push the bar
     down), so the complete list travels in the tooltip — hover or focus it. */
  .app-slices {
    font-size: 11px; color: var(--text-faint); margin: -2px 0 6px 15px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .app-slices[data-slices] { cursor: help; }
  .app-slices[data-slices]:hover .app-ctx,
  .app-slices[data-slices]:focus .app-ctx {
    text-decoration: underline dotted; text-underline-offset: 3px;
    color: var(--text);
  }
  .app-slices[data-slices]:focus { outline: none; }
  /* One tab per line inside the tooltip: a wrapped paragraph of titles is
     exactly what the ellipsis was hiding. The name and its duration sit at
     opposite ends so the column can be read down, not across. */
  .tip-list { white-space: nowrap; }
  .tip-list .tip-head { font-weight: 600; color: var(--text); }
  .tip-list .tip-sub { color: var(--text-faint); font-size: 11px; margin-bottom: 4px; }
  .tip-list .tip-row {
    display: flex; align-items: baseline; justify-content: space-between;
    gap: 16px; padding: 1px 0;
  }
  .tip-list .tip-name {
    min-width: 0; max-width: 250px; overflow: hidden; text-overflow: ellipsis;
    unicode-bidi: plaintext; text-align: start;
  }
  .tip-list .tip-dur { flex: none; color: var(--text-faint); font-variant-numeric: tabular-nums; }
  .app-dot { width: 8px; height: 8px; border-radius: 50%; flex: none; }
  .app-bar-bg {
    height: 6px; border-radius: 999px;
    background: var(--track);
    overflow: hidden;
  }
  .app-bar-fill { height: 100%; border-radius: 999px; transition: width 0.4s ease; }

  .hourly-chart-container {
    position: relative;
    display: flex; align-items: flex-end; justify-content: space-between;
    gap: 2px; height: 150px;
    direction: ltr;
    border-bottom: 1px solid var(--border-soft);
    padding-bottom: 2px;
  }
  .hourly-chart-container::before,
  .hourly-chart-container::after {
    content: '';
    position: absolute; left: 0; right: 0;
    border-top: 1px dashed var(--border-soft);
    pointer-events: none; z-index: 0;
  }
  .hourly-chart-container::before { top: 0; }
  .hourly-chart-container::after { top: 50%; }
  .hour-col {
    position: relative; z-index: 1;
    flex: 1 1 0; min-width: 0;
    height: 100%;
    display: flex; flex-direction: column; justify-content: flex-end; align-items: center;
    gap: 5px;
  }
  .hour-stack {
    width: 100%; max-width: 18px;
    display: flex; flex-direction: column-reverse;
    border-radius: 3px;
    overflow: hidden;
    min-height: 2px;
  }
  .segment-work { background: var(--work); }
  .segment-meeting { background: var(--meeting); }
  .segment-ot { background: var(--overtime); }
  .hour-label { font-size: 9.5px; color: var(--text-faint); height: 11px; }

  /* ---------------- Tables ---------------- */
  .log-filters { display: flex; gap: 5px; flex-wrap: wrap; }
  .log-filter-btn {
    background: transparent;
    border: 1px solid var(--border);
    color: var(--text-dim);
    padding: 4px 10px;
    border-radius: 999px;
    font-family: inherit; font-size: 12px; font-weight: 500;
    cursor: pointer;
    transition: all 0.16s;
  }
  .log-filter-btn:hover { color: var(--text); }
  .log-filter-btn.active { background: var(--accent-soft); border-color: transparent; color: var(--accent); }

  .table-wrap {
    overflow: auto;
    max-height: 520px;
    min-height: 200px;
    border-top: 1px solid var(--border-soft);
  }
  .sessions-table { width: 100%; border-collapse: collapse; font-size: 13px; }
  .sessions-table th {
    position: sticky; top: 0; z-index: 1;
    background: var(--surface);
    text-align: start;
    font-size: 11.5px; font-weight: 500;
    color: var(--text-faint);
    padding: 11px 12px;
    border-bottom: 1px solid var(--border-soft);
    white-space: nowrap;
  }
  .sessions-table td {
    padding: 10px 12px;
    border-bottom: 1px solid var(--border-soft);
    color: var(--text-dim);
    vertical-align: middle;
  }
  .sessions-table tbody tr:hover td { background: var(--surface-3); color: var(--text); }
  .sessions-table tbody tr:last-child td { border-bottom: 0; }
  .sessions-table td strong { color: var(--text); font-weight: 500; }

  .badge {
    display: inline-block;
    font-size: 11px; font-weight: 500;
    padding: 2px 9px; border-radius: 999px;
    background: var(--track);
    color: var(--text-dim);
    white-space: nowrap;
  }
  .badge-work { background: rgba(78, 154, 115, 0.14); color: var(--work); }
  .badge-meeting { background: rgba(216, 90, 48, 0.13); color: var(--meeting); }
  .badge-overtime { background: rgba(55, 138, 221, 0.14); color: var(--overtime); }

  /* Approvals: what the day is still waiting for, and what the Server decided */
  .badge-pending { background: rgba(186, 117, 23, 0.15); color: var(--break); }
  .badge-approved { background: rgba(78, 154, 115, 0.14); color: var(--work); }
  .badge-rejected { background: rgba(163, 45, 45, 0.12); color: var(--danger); }
  .pending-row {
    display: flex; align-items: center; gap: 12px;
    padding: 9px 2px;
    border-bottom: 1px solid var(--border-soft);
  }
  .pending-row:last-child { border-bottom: 0; }
  .pending-main { flex: 1; min-width: 0; }
  .pending-name {
    display: block; font-size: 13px; font-weight: 500; color: var(--text);
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .pending-meta { display: block; font-size: 11.5px; color: var(--text-dim); margin-top: 2px; }

  .empty-note {
    padding: 22px 10px;
    text-align: center;
    color: var(--text-faint);
    font-size: 13px;
  }

  /* Collapsible log header */
  .collapse-head {
    display: inline-flex; align-items: center; gap: 8px;
    background: transparent; border: 0; padding: 0;
    font-family: inherit; font-size: 14px; font-weight: 600;
    color: var(--text); cursor: pointer;
  }
  .collapse-head .chev {
    display: inline-block;
    transition: transform 0.18s ease;
    color: var(--text-faint);
    font-size: 11px;
  }
  .collapse-head[aria-expanded="true"] .chev { transform: rotate(90deg); }

  /* ---------------- Timeline ---------------- */
  .timeline-container { padding: 2px 0 0; }
  .timeline-ruler {
    position: relative;
    height: 24px;
    border-bottom: 1px solid var(--border-soft);
    margin-bottom: 16px;
    direction: ltr;
  }
  .timeline-ruler-hour {
    position: absolute; top: 0;
    font-size: 10.5px; color: var(--text-faint);
    transform: translateX(-50%);
    font-variant-numeric: tabular-nums;
  }
  .timeline-track-title {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; flex-wrap: wrap;
    font-size: 11.5px; font-weight: 500; color: var(--text-faint);
    margin: 14px 0 7px;
  }
  .legend-gap {
    background: repeating-linear-gradient(
      135deg,
      var(--surface-3) 0, var(--surface-3) 3px,
      var(--border) 3px, var(--border) 6px
    );
  }
  .timeline-track {
    position: relative;
    height: 30px;
    background: var(--surface-3);
    border-radius: var(--radius-sm);
    overflow: hidden;
    direction: ltr;
  }
  .timeline-block {
    position: absolute; top: 0; bottom: 0;
    display: flex; align-items: center;
    padding: 0 5px;
    font-size: 10.5px; font-weight: 500;
    color: #fff;
    overflow: hidden; white-space: nowrap;
    cursor: default;
    transition: filter 0.15s;
  }
  .timeline-block:hover { filter: brightness(1.06); }
  /* One class per *meaning*. The Server spells the same meaning several ways
     ("worked" / "active" / "remote" for work); the aliases below fold every
     spelling onto the one class, because a class with no rule — "block-worked" —
     paints nothing at all: white text on a white track, and the whole work day
     disappears while the meetings stay. Idle and break are no longer painted at
     all: the track leaves that time as a hatched gap (see ``isHiddenBlock``). */
  .block-work { background: var(--work); }
  .block-meeting { background: var(--meeting); }
  .block-overtime { background: var(--overtime); }
  .block-worked { background: var(--work); }
  .block-active { background: var(--work); }
  .block-remote { background: var(--work); }
  .block-meetings { background: var(--meeting); }
  .block-ot { background: var(--overtime); }
  /* Time inside the span that no Server block covers: nothing was recorded,
     which is not the same as "worked". Hatched, so it cannot be mistaken for
     an activity or for a padded edge of the track. */
  .block-gap {
    background: repeating-linear-gradient(
      135deg,
      var(--surface-3) 0, var(--surface-3) 4px,
      var(--border) 4px, var(--border) 8px
    );
  }
  /* A server type this build does not know must still be visible: without a
     background it would be white text on a white track. */
  .block-unknown { background: var(--work); opacity: 0.55; }

  /* ---------------- Tooltip ---------------- */
  #timeline-tooltip {
    display: none;
    position: fixed;
    z-index: 999;
    max-width: 360px;
    padding: 9px 12px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius-sm);
    box-shadow: 0 8px 24px rgba(16, 24, 40, 0.14);
    font-size: 12px;
    line-height: 1.55;
    color: var(--text);
    pointer-events: none;
  }

  /* ---------------- Toasts ---------------- */
  .toast-wrap {
    position: fixed;
    inset-inline-end: 22px; bottom: 22px;
    z-index: 900;
    display: flex; flex-direction: column; gap: 8px;
    align-items: flex-end;
  }
  .toast {
    display: flex; align-items: center; gap: 14px;
    padding: 11px 15px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-inline-start: 3px solid var(--accent);
    border-radius: var(--radius-sm);
    box-shadow: 0 10px 28px rgba(16, 24, 40, 0.16);
    font-size: 13px;
    animation: toast-in 0.2s ease;
  }
  .toast button {
    background: transparent; border: 0; cursor: pointer;
    color: var(--accent); font-family: inherit;
    font-size: 13px; font-weight: 600;
    padding: 2px 3px;
  }
  .toast button:hover { text-decoration: underline; }
  @keyframes toast-in {
    from { opacity: 0; transform: translateY(6px); }
    to { opacity: 1; transform: translateY(0); }
  }

  /* ---------------- Responsive ---------------- */
  @media (max-width: 900px) {
    body { padding: 16px 14px 52px; }
    .brand h1 { font-size: 15.5px; }
    .kpi-val { font-size: 23px; }
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .daybar { position: static; }
    #view-official .content-grid { grid-template-columns: minmax(0, 1fr) !important; }
  }
  @media (max-width: 560px) {
    .kpi-grid { grid-template-columns: minmax(0, 1fr); }
    .content-grid { grid-template-columns: minmax(0, 1fr); }
    .brand h1 { font-size: 14.5px; }
  }

  /* ---------------- Skeleton loaders ---------------- */
  /* Shown while the (slow) Server calls are in flight, so a first open never
     looks like an empty or broken page. */
  @keyframes tt-shimmer {
    0%   { background-position: -240px 0; }
    100% { background-position: 240px 0; }
  }
  .skeleton {
    display: block;
    border-radius: 7px;
    background-color: var(--surface-3);
    background-image: linear-gradient(90deg, transparent 0%, var(--surface) 50%, transparent 100%);
    background-repeat: no-repeat;
    background-size: 240px 100%;
    animation: tt-shimmer 1.3s ease-in-out infinite;
  }
  .skeleton-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px;
    box-shadow: var(--shadow);
  }
  .skeleton-kpis {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
    gap: 12px; margin-bottom: 16px;
  }
  .skeleton-line { height: 11px; margin-bottom: 9px; }
  .skeleton-line.lg { height: 24px; width: 52%; }
  .skeleton-line.sm { width: 36%; }
  .skeleton-line:last-child { margin-bottom: 0; }
  .skeleton-bars { display: flex; align-items: flex-end; gap: 8px; height: 96px; margin-top: 14px; }
  .skeleton-bars > .skeleton { flex: 1 1 0; }
  @media (prefers-reduced-motion: reduce) {
    .skeleton { animation: none; background-image: none; }
  }

  /* ---------------- Print / Save as PDF ---------------- */
  /* A quick printable snapshot — NOT a replacement for the official Server
     export (FR-15.13). Forces the light palette so a dark-theme user does not
     burn a cartridge, drops every control, and keeps cards off page breaks. */
  @media print {
    @page { margin: 12mm; }
    html, html[data-theme] {
      --bg: #ffffff; --surface: #ffffff; --surface-2: #ffffff; --surface-3: #f3f4f6;
      --border: #d5d9de; --border-soft: #e6e8eb;
      --text: #111418; --text-dim: #444b54; --text-faint: #6b7280;
      --accent: #1a5fcc; --shadow: none; --track: rgba(0, 0, 0, 0.07);
    }
    html, body { background: #ffffff !important; }
    body { padding: 0 !important; font-size: 10.5pt; }
    * { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
    .no-print, .topbar-actions, .view-tabs, .toast-wrap, #timeline-tooltip,
    .day-filter-bar, .filter-arrow-btn, #server-status-banner,
    #empty-day-banner, #official-refresh-btn, .collapse-head { display: none !important; }
    .container { max-width: none !important; padding: 0 !important; }
    .topbar, .daybar { position: static !important; box-shadow: none !important; border: 0 !important; }
    .daybar { padding: 0 0 8px !important; }
    .card, .kpi-card, .skeleton-card {
      box-shadow: none !important;
      break-inside: avoid; page-break-inside: avoid;
    }
    .content-grid { display: block !important; }
    .content-grid > .card { margin-bottom: 10px; }
    .kpi-grid { grid-template-columns: repeat(4, minmax(0, 1fr)) !important; gap: 8px; }
    /* The collapsed activity log is the most useful thing on paper. */
    #log-body { display: block !important; }
    a { color: inherit !important; text-decoration: none !important; }
  }
</style>
</head>
<body>
<script>
// SEC-07: keep the token out of browser history / Referer, but retain it in
// sessionStorage so an F5 / manual reload can re-authenticate the loopback page.
(function () {
  // Apply the palette before first paint so there is no colour flash. The
  // Settings value is the source of truth: a dashboard-side override survives
  // reloads but is dropped as soon as the Settings value changes.
  try {
    var serverTheme = document.documentElement.getAttribute('data-theme') || 'light';
    var baseTheme = localStorage.getItem('tt_theme_base');
    var savedTheme = localStorage.getItem('tt_theme');
    if (baseTheme !== serverTheme) {
      try { localStorage.removeItem('tt_theme'); } catch (e2) {}
      savedTheme = null;
    }
    localStorage.setItem('tt_theme_base', serverTheme);
    if (savedTheme === 'light' || savedTheme === 'dark' || savedTheme === 'warm') {
      document.documentElement.setAttribute('data-theme', savedTheme);
    }
  } catch (e) {}
  // Apply the saved language before first paint to avoid a direction flash.
  try {
    var saved = localStorage.getItem('tt_lang');
    var auto = (navigator.language || 'en').toLowerCase().indexOf('ar') === 0 ? 'ar' : 'en';
    var lang = saved === 'ar' || saved === 'en' ? saved : auto;
    document.documentElement.setAttribute('lang', lang);
    document.documentElement.setAttribute('dir', lang === 'ar' ? 'rtl' : 'ltr');
  } catch (e) {}
  var params = new URLSearchParams(location.search);
  var qToken = params.get('token');
  if (qToken) {
    try { sessionStorage.setItem('tt_dash_token', qToken); } catch (e) {}
    // The navigation reload sends cookies but cannot send an Authorization
    // header, so keep a loopback-only, Strict cookie for page reloads.
    try { document.cookie = 'tt_dash_token=' + encodeURIComponent(qToken) + '; Path=/; SameSite=Strict'; } catch (e) {}
  }
  if (location.search && location.search.indexOf('token=') !== -1) {
    try { history.replaceState(null, '', location.pathname); } catch (e) {}
  }
})();
</script>

<div id="timeline-tooltip"></div>
<div class="toast-wrap" id="toast-wrap"></div>

<div class="container">
  <!-- Top Navigation Header -->
  <header class="topbar">
    <div class="brand">
      <div class="brand-badge" aria-hidden="true">
        <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
          <circle cx="12" cy="12" r="9"></circle>
          <path d="M12 7v5l3 2"></path>
        </svg>
      </div>
      <div>
        <h1>BUSSMA_TTS — Time Tracking System</h1>
        <p>
          by Bussma •
          <a href="https://www.bussma.com" target="_blank" rel="noreferrer">www.bussma.com</a> •
          <span data-i18n="app.subtitle">Official TTS Server Dashboard (Authoritative)</span>
        </p>
      </div>
    </div>

    <div class="topbar-actions">
      <div class="seg-switch theme-seg" role="group" aria-label="Theme">
        <button class="seg-btn" type="button" data-theme-btn="light" data-i18n-title="theme.light" aria-label="Light"><span class="dot" style="background:#eceef1;box-shadow:inset 0 0 0 1px #cfd4da"></span></button>
        <button class="seg-btn" type="button" data-theme-btn="dark" data-i18n-title="theme.dark" aria-label="Dark"><span class="dot" style="background:#1b222c;box-shadow:inset 0 0 0 1px #39424e"></span></button>
        <button class="seg-btn" type="button" data-theme-btn="warm" data-i18n-title="theme.warm" aria-label="Warm"><span class="dot" style="background:#f0e5d4;box-shadow:inset 0 0 0 1px #d9c9b3"></span></button>
      </div>
      <div class="seg-switch" role="group" aria-label="Language">
        <button class="seg-btn" type="button" data-lang-btn="en">EN</button>
        <button class="seg-btn" type="button" data-lang-btn="ar">ع</button>
      </div>
      <button id="live-refresh-btn" class="btn btn-primary" type="button" data-i18n-title="action.refresh.title">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true">
          <path d="M20 11a8 8 0 1 0-2.3 5.7"></path><path d="M20 4v7h-7"></path>
        </svg>
        <span data-i18n="action.refresh">Refresh</span>
      </button>
      <button id="print-btn" class="btn btn-ghost no-print" type="button" data-i18n-title="action.print.title">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M6 9V3h12v6"></path><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"></path><rect x="6" y="14" width="12" height="8" rx="1"></rect>
        </svg>
        <span data-i18n="action.print">Print</span>
      </button>
      <span id="live-status-badge" class="pill" role="status" aria-live="polite" aria-atomic="true">● TTS Server</span>
      <span id="result-finality-badge" class="pill" style="display:none;" role="status" aria-live="polite"></span>
    </div>
  </header>

  <!-- Sticky day selector -->
  <div class="daybar">
    <div class="day-filter-bar">
      <span class="day-filter-label" data-i18n="day.filter">Day</span>
      <button class="filter-arrow-btn" type="button" data-step="-1" data-i18n-title="day.prev">◀</button>
      <input type="date" id="date-picker-input" class="date-picker-input" data-i18n-title="day.pick">
      <select id="date-dropdown" class="date-dropdown" data-i18n-title="day.pick"></select>
      <button class="filter-arrow-btn" type="button" data-step="1" data-i18n-title="day.next">▶</button>
      <button class="btn btn-today btn-sm" id="today-btn" type="button" data-i18n="day.today">Today</button>
    </div>
    <div class="active-day-chip">
      <span class="chip-label" data-i18n="day.showing">Showing</span>
      <span class="chip-date" id="date-display">__TT_DATE_DISPLAY__</span>
      <span class="chip-hours" id="date-display-hours">0h 00m</span>
    </div>
  </div>

  <!-- View Switcher Tabs -->
  <div class="view-tabs" role="tablist" aria-label="Dashboard view">
    <button class="tab-btn active" id="tab-summary-btn" type="button" data-view="summary" role="tab" aria-selected="true" aria-controls="view-summary" tabindex="0">
      <span aria-hidden="true">📊</span><span data-i18n="tab.summary">Summary Dashboard</span>
    </button>
    <button class="tab-btn" id="tab-timeline-btn" type="button" data-view="timeline" role="tab" aria-selected="false" aria-controls="view-timeline" tabindex="-1">
      <span aria-hidden="true">⏱</span><span data-i18n="tab.timeline">Work-Window Timeline</span>
    </button>
    <button class="tab-btn" id="tab-official-btn" type="button" data-view="official" role="tab" aria-selected="false" aria-controls="view-official" tabindex="-1">
      <span aria-hidden="true">🏛</span><span data-i18n="tab.official">Official TTS Server</span>
    </button>
  </div>

  <div id="server-status-banner" class="banner banner-warn" role="status" aria-live="polite" aria-atomic="true"></div>

  <!-- Empty-day explanation: prevents an accidental day switch from looking
       like the data was lost. -->
  <div id="empty-day-banner" class="banner banner-info" role="status" aria-live="polite">
    <div class="banner-text"><span aria-hidden="true">🗓</span><span id="empty-day-text"></span></div>
    <button class="btn btn-ghost btn-sm" id="empty-day-jump" type="button" style="display:none;"></button>
  </div>

  <!-- Metric KPI Cards -->
  <div class="kpi-grid" id="kpi-section">
    <div class="kpi-card kpi-worked" role="group" aria-labelledby="kpi-title-worked">
      <div class="kpi-title"><span class="kpi-mark" aria-hidden="true"></span><span id="kpi-title-worked" data-i18n="kpi.worked">Worked Time</span></div>
      <div class="kpi-val" id="kpi-val-worked">__TT_WORKED__</div>
    </div>
    <div class="kpi-card kpi-ot" role="group" aria-labelledby="kpi-title-ot">
      <div class="kpi-title"><span class="kpi-mark" aria-hidden="true"></span><span id="kpi-title-ot" data-i18n="kpi.overtime">Overtime</span></div>
      <div class="kpi-val" id="kpi-val-ot">__TT_OVERTIME__</div>
      <div class="kpi-sub" id="kpi-sub-ot" data-i18n="kpi.overtime.sub">Approved by TTS Server</div>
    </div>
    <div class="kpi-card kpi-meeting" role="group" aria-labelledby="kpi-title-meeting">
      <div class="kpi-title"><span class="kpi-mark" aria-hidden="true"></span><span id="kpi-title-meeting" data-i18n="kpi.meeting">Meetings</span></div>
      <div class="kpi-val" id="kpi-val-meeting">__TT_MEETING__</div>
      <div class="kpi-sub" id="kpi-sub-meeting" data-i18n="kpi.meeting.sub">Confirmed meetings, not counted as Worked Time</div>
    </div>
  </div>

  <!-- 14-Day History Volume Bar -->
  <div class="card" id="trend-card">
    <div class="card-title">
      <span><span data-i18n="trend.title">14-Day Activity Trend</span> <span class="card-sub" id="trend-range"></span></span>
      <span class="legend">
        <span><i style="background:var(--work)"></i><span data-i18n="legend.worked">Worked</span></span>
        <span><i style="background:var(--overtime)"></i><span data-i18n="legend.overtime">Overtime</span></span>
        <span><i style="background:var(--meeting)"></i><span data-i18n="legend.meeting">Meeting</span></span>
        <span class="card-hint" id="history-scope-sub" data-i18n="trend.sub">Authoritative TTS Server totals</span>
      </span>
    </div>
    <div class="history-bars" id="history-bars-container"></div>
  </div>

  <!-- VIEW 1: SUMMARY DASHBOARD -->
  <div id="view-summary" role="tabpanel" aria-labelledby="tab-summary-btn">
    <!-- Approvals: a day the Server counts as 0 has to be able to say why.
         Kept inside the Summary view so it is hidden with the tab instead of
         travelling to the Timeline and Official TTS Server tabs. -->
    <div class="card" id="pending-card" style="display:none;">
      <div class="card-title">
        <span data-i18n="card.pending">Approvals</span>
        <span class="card-sub" id="pending-count"></span>
      </div>
      <div id="pending-list"></div>
    </div>

    <div class="card">
      <div class="card-title">
        <span><span data-i18n="card.comparison">Period Comparison</span> <span class="card-sub" id="cmp-range"></span></span>
        <div class="log-filters">
          <button class="log-filter-btn active" type="button" data-period="week" data-i18n="period.week">Week</button>
          <button class="log-filter-btn" type="button" data-period="month" data-i18n="period.month">Month</button>
          <button class="log-filter-btn" type="button" data-period="year" data-i18n="period.year">Year</button>
        </div>
      </div>
      <div id="comparison-container"></div>
    </div>

    <div class="content-grid">
      <div class="card">
        <div class="card-title">
          <span data-i18n="card.apps">Top Applications</span>
          <span class="card-sub" id="apps-active-count">0</span>
        </div>
        <div id="apps-container"></div>
      </div>

      <div class="card">
        <div class="card-title">
          <span data-i18n="card.hourly">Hourly Activity Breakdown</span>
          <span class="card-sub" data-i18n="card.hourly.sub">Minutes per hour</span>
        </div>
        <div class="hourly-chart-container" id="hourly-container"></div>
      </div>

      <div class="card">
        <div class="card-title">
          <span data-i18n="card.projects">Projects</span>
          <span class="card-sub" data-i18n="card.projects.sub">Worked time per project</span>
        </div>
        <div id="projects-container"></div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">
        <button class="collapse-head" id="log-toggle" type="button" aria-expanded="false">
          <span class="chev" aria-hidden="true">▶</span>
          <span data-i18n="card.sessions">Recorded Sessions Log &amp; Activity Timeline</span>
          <span class="card-sub" id="log-count"></span>
        </button>
        <div class="log-filters">
          <button class="log-filter-btn active" type="button" data-filter="all" data-i18n="filter.all">All</button>
          <button class="log-filter-btn" type="button" data-filter="work" data-i18n="filter.work">💻 Work</button>
          <button class="log-filter-btn" type="button" data-filter="meeting" data-i18n="filter.meeting">👥 Meetings</button>
          <button class="log-filter-btn" type="button" data-filter="overtime" data-i18n="filter.overtime">⚡ Overtime</button>
        </div>
      </div>
      <div class="table-wrap" id="log-body" style="display:none;">
        <table class="sessions-table">
          <thead>
            <tr>
              <th data-i18n="th.type">Type</th>
              <th data-i18n="th.source">Source / App</th>
              <th data-i18n="th.start">Start</th>
              <th data-i18n="th.end">End</th>
              <th data-i18n="th.duration">Duration</th>
              <th data-i18n="th.note">Note / Details</th>
              <th data-i18n="th.category">Category / Status</th>
            </tr>
          </thead>
          <tbody id="sessions-tbody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- VIEW 2: TIMELINE VIEW -->
  <div id="view-timeline" style="display: none;" role="tabpanel" aria-labelledby="tab-timeline-btn">
    <div class="card">
      <div class="card-title">
        <span id="timeline-title">Interactive Activity Timeline</span>
        <span class="card-hint" data-i18n="timeline.hint">Hover any segment to inspect it</span>
      </div>
      <div class="timeline-container">
        <div class="timeline-ruler" id="ruler-container"></div>

        <!-- The colour key sits on the track it describes: the reader has to be
             able to tell a green work block from a brown meeting without
             hovering, and the hatched stretches are time with nothing recorded
             in it, not a gap in the drawing. -->
        <div class="timeline-track-title">
          <span data-i18n="track.status">Activity Status (Worked / Meeting / Overtime)</span>
          <span class="legend">
            <span><i style="background:var(--work)"></i><span data-i18n="legend.worked">Worked</span></span>
            <span><i style="background:var(--meeting)"></i><span data-i18n="legend.meeting">Meeting</span></span>
            <span><i style="background:var(--overtime)"></i><span data-i18n="legend.overtime">Overtime</span></span>
            <span><i class="legend-gap"></i><span data-i18n="legend.gap">No activity</span></span>
          </span>
        </div>
        <div class="timeline-track" id="track-status"></div>

        <div class="timeline-track-title" data-i18n="track.apps">Active Applications Stream</div>
        <div class="timeline-track" id="track-apps"></div>
      </div>
    </div>
  </div>

  <!-- VIEW 3: OFFICIAL SERVER DASHBOARD -->
  <div id="view-official" style="display: none;" role="tabpanel" aria-labelledby="tab-official-btn">
    <div class="card">
      <div class="card-title">
        <span data-i18n="official.title">Official TTS Server Dashboard</span>
        <button id="official-refresh-btn" class="btn btn-primary btn-sm" type="button" data-i18n="official.refresh">Refresh from Server</button>
      </div>
      <div id="official-source-label" class="card-sub" data-i18n="official.sub">Server-authoritative figures</div>
      <!-- No data-i18n here: JS owns this node. A static key would overwrite an
           error message with "Loading…" on every language switch. -->
      <div id="official-state" class="empty-note" role="status" aria-live="polite">Loading official server data…</div>
      <!-- Skeleton: a placeholder layout while the Server round-trip is in
           flight, so the tab never looks empty or broken on a slow link. -->
      <div id="official-skeleton" class="no-print" style="display:none;" aria-hidden="true">
        <div class="skeleton-kpis">
          <div class="skeleton-card"><span class="skeleton skeleton-line sm"></span><span class="skeleton skeleton-line lg"></span><span class="skeleton skeleton-line sm"></span></div>
          <div class="skeleton-card"><span class="skeleton skeleton-line sm"></span><span class="skeleton skeleton-line lg"></span><span class="skeleton skeleton-line sm"></span></div>
          <div class="skeleton-card"><span class="skeleton skeleton-line sm"></span><span class="skeleton skeleton-line lg"></span><span class="skeleton skeleton-line sm"></span></div>
          <div class="skeleton-card"><span class="skeleton skeleton-line sm"></span><span class="skeleton skeleton-line lg"></span><span class="skeleton skeleton-line sm"></span></div>
        </div>
        <div class="skeleton-card">
          <span class="skeleton skeleton-line sm"></span>
          <div class="skeleton-bars">
            <span class="skeleton" style="height:38%"></span><span class="skeleton" style="height:72%"></span>
            <span class="skeleton" style="height:54%"></span><span class="skeleton" style="height:88%"></span>
            <span class="skeleton" style="height:46%"></span><span class="skeleton" style="height:66%"></span>
            <span class="skeleton" style="height:30%"></span>
          </div>
        </div>
      </div>
      <div id="official-pills" class="official-pills" style="display:none;"></div>
    </div>

    <div id="official-content" style="display:none;" aria-busy="false">
      <div class="kpi-grid">
        <div class="kpi-card kpi-worked" role="group" aria-labelledby="official-title-active">
          <div class="kpi-title"><span class="kpi-mark" aria-hidden="true"></span><span id="official-title-active" data-i18n="official.active">Active</span></div>
          <div class="kpi-val" id="official-active">-</div>
          <div class="kpi-sub" id="official-active-sub"></div>
        </div>
        <div class="kpi-card kpi-shift" role="group" aria-labelledby="official-title-shift">
          <div class="kpi-title"><span class="kpi-mark" aria-hidden="true"></span><span id="official-title-shift" data-i18n="official.shift">Shift</span></div>
          <div class="kpi-val" id="official-shift">-</div>
          <div class="kpi-sub" id="official-shift-sub"></div>
        </div>
        <div class="kpi-card kpi-overtime" role="group" aria-labelledby="official-title-overtime">
          <div class="kpi-title"><span class="kpi-mark" aria-hidden="true"></span><span id="official-title-overtime" data-i18n="official.overtime">Overtime</span></div>
          <div class="kpi-val" id="official-overtime">-</div>
          <div class="kpi-sub" id="official-overtime-sub"></div>
        </div>
      </div>

      <div class="card">
        <div class="card-title">
          <span data-i18n="official.composition">Shift composition</span>
          <span class="card-sub" id="official-comp-sub"></span>
        </div>
        <div class="shift-bar" id="official-comp-bar"></div>
        <div class="shift-legend" id="official-comp-legend"></div>
      </div>

      <div class="card">
        <div class="card-title">
          <span data-i18n="official.trend">Official daily activity</span>
          <span class="card-sub" id="official-trend-sub"></span>
        </div>
        <div class="history-bars official-bars" id="official-trend"></div>
        <div class="legend" style="margin-top:10px;">
          <span><i style="background:var(--work)"></i><span data-i18n="official.legendActive">Active</span></span>
        </div>
      </div>

      <div class="content-grid">
        <div class="card">
          <div class="card-title">
            <span data-i18n="official.apps">Applications</span>
            <span class="card-sub" id="official-apps-sub"></span>
          </div>
          <div id="official-apps"></div>
        </div>
        <div class="card">
          <div class="card-title">
            <span data-i18n="official.projects">Projects</span>
            <span class="card-sub" id="official-projects-sub"></span>
          </div>
          <div id="official-projects"></div>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
const ROOT_DATA = __TT_DATA_JSON__;
const SERVER_PORT = __TT_SERVER_PORT__;
const SERVER_TOKEN = __TT_SERVER_TOKEN__;

/* =====================================================================
   1. Localisation
   ===================================================================== */
const I18N = {
  en: {
    "app.subtitle": "Official TTS Server Dashboard (Authoritative)",
    "action.refresh": "Refresh",
    "action.refresh.title": "Refresh from the TTS Server",
    "action.print": "Print",
    "action.print.title": "Print or save this view as PDF (a quick snapshot — not the official Server export)",
    "action.syncing": "Syncing…",
    "action.undo": "Undo",
    "theme.light": "Light",
    "theme.dark": "Dark",
    "theme.warm": "Warm",
    "day.filter": "Day",
    "day.prev": "Previous day",
    "day.next": "Next day",
    "day.pick": "Pick a day",
    "day.today": "Today",
    "day.showing": "Showing",
    "tab.summary": "Summary Dashboard",
    "tab.timeline": "Work-Window Timeline",
    "tab.official": "Official TTS Server",
    "kpi.worked": "Worked Time",
    "kpi.overtime": "Overtime",
    "kpi.overtime.sub": "Approved by TTS Server",
    "kpi.overtime.sub.pending": "From the timeline, awaiting approval",
    "card.pending": "Approvals",
    "card.pending.sub": "{n} awaiting approval",
    "pending.overtime": "Overtime",
    "pending.cat.before": "Overtime before shift",
    "pending.cat.after": "Overtime after shift",
    "pending.cat.dayoff": "Overtime on a day off",
    "pending.cat.holiday": "Overtime on a holiday",
    "pending.remote": "Remote session review",
    "pending.filed": "Filed {when}",
    "pending.status.pending": "Awaiting approval",
    "pending.status.approved": "Approved",
    "pending.status.rejected": "Rejected",
    "pending.status.cancelled": "Cancelled",
    "kpi.meeting": "Meetings",
    "kpi.meeting.sub": "Confirmed meetings, not counted as Worked Time",
    "kpi.meeting.sub.timeline": "From the TTS timeline segments, not counted as Worked Time",
    "trend.title": "14-Day Activity Trend",
    "trend.sub": "Authoritative TTS Server totals",
    "trend.unknown": "No data loaded for this day",
    "legend.worked": "Worked",
    "legend.overtime": "Overtime",
    "legend.meeting": "Meeting",
    "legend.gap": "No activity",
    "card.comparison": "Period Comparison",
    "card.apps": "Top Applications",
    "card.apps.count": "{n} apps active",
    "card.hourly": "Hourly Activity Breakdown",
    "card.hourly.sub": "Minutes per hour",
    "card.projects": "Projects",
    "card.projects.sub": "Worked time per project",
    "card.sessions": "Recorded Sessions Log & Activity Timeline",
    "card.sessions.count": "{n} entries",
    "period.week": "Week",
    "period.month": "Month",
    "period.year": "Year",
    "filter.all": "All",
    "filter.work": "💻 Work",
    "filter.meeting": "👥 Meetings",
    "filter.overtime": "⚡ Overtime",
    "th.type": "Type",
    "th.source": "Source / App",
    "th.start": "Start",
    "th.end": "End",
    "th.duration": "Duration",
    "th.note": "Note / Details",
    "th.category": "Category / Status",
    "badge.work": "Work",
    "badge.meeting": "Meeting",
    "badge.overtime": "Overtime",
    "th.metric": "Metric",
    "th.current": "Current",
    "th.previous": "Previous",
    "th.change": "Change",
    "metric.worked": "Worked",
    "metric.overtime": "Overtime",
    "metric.meeting": "Meetings",
    "metric.topApp": "Top app",
    "cmp.range": "{start} → {end}",
    "timeline.title": "Interactive Activity Timeline",
    "timeline.range": "Interactive Activity Timeline — {start} to {end}",
    "timeline.hint": "Hover any segment to inspect it",
    "track.status": "Activity Status (Worked / Meeting / Overtime)",
    "track.apps": "Active Applications Stream",
    "official.title": "Official TTS Server Dashboard",
    "official.sub": "Server-authoritative figures",
    "official.loading": "Loading official server data…",
    "official.refresh": "Refresh from Server",
    "official.refreshing": "Refreshing…",
    "official.active": "Active",
    "official.shift": "Shift",
    "official.overtime": "Overtime",
    "official.days": "Official daily results",
    "official.finality": "Finality",
    "official.lastRefresh": "Server-authoritative data • Last refresh: {when}",
    "official.finalizedAt": "Finalized at {when}",
    "official.finalized": "Finalized",
    "official.notFinal": "Not finalized",
    "official.noFinality": "Finality not provided",
    "official.noVersion": "Result version not provided",
    "official.version": "Result version: {v}",
    "official.noRows": "No official daily rows returned.",
    "official.composition": "Shift composition",
    "official.covered": "Covered {pct} of the shift",
    "official.ofShift": "{pct} of the shift",
    "official.overtimeSub": "Approved by the TTS Server",
    "official.uncovered": "Uncovered",
    "official.meetingNote": "Meetings {meeting}",
    "official.noComposition": "The Server returned no shift composition figures.",
    "official.trend": "Official daily activity",
    "official.trendSub": "Active per day, from the TTS Server",
    "official.legendActive": "Active",
    "official.noTrend": "The Server returned no daily series.",
    "official.apps": "Applications",
    "official.projects": "Projects",
    "official.appsEmpty": "No application breakdown for this day.",
    "official.projectsEmpty": "No project breakdown for this day.",
    "official.projectsPendingNamed": "No approved project time for this day (pending approval: {projects}).",
    "official.projectsPending": "No approved project time for this day (overtime pending approval).",
    "official.unknownItem": "Unnamed",
    "official.itemsCount": "{n} entries",
    "official.failed": "Official server dashboard unavailable: {msg}",
    "empty.apps": "No application activity recorded for {date}.",
    "empty.hourly": "No hourly activity for this day.",
    "empty.projects": "No project-tagged activity for this day.",
    "empty.sessions": "No recorded activity matching this filter for {date}.",
    "empty.timeline": "No activity blocks recorded for this day.",
    "empty.appsTimeline": "No application activity for this day.",
    "empty.comparison": "No comparison data available.",
    "empty.noDayData": "No time was recorded on {date}. This is an empty day — it is not a data loss.",
    "empty.lastWithData": "Last day with data: {date}",
    "empty.open": "Open {date}",
    "toast.switched": "Now showing {date}",
    "toast.noData": "{date} has no recorded data",
    "status.ok": "● TTS Server ({when})",
    "status.okNoTime": "● TTS Server",
    "status.stale": "⚠ Stale cache ({when})",
    "status.staleNoTime": "⚠ Stale cache",
    "status.down": "○ Server unavailable",
    "status.staleBanner": "⚠ Showing cached (stale) TTS Server data{when}. Server refresh failed: {err}",
    "status.downBanner": "✕ Official TTS Server data unavailable: {err}",
    "status.from": " from {when}",
    "status.signIn": "Sign in or retry when connected.",
    "status.serverUnavailable": "Server unavailable",
    "status.syncUnavailable": "○ Live sync unavailable — reopen the dashboard from the tray",
    "status.sessionExpired": "○ Session expired — reopen the dashboard from the tray",
    "final.final": "✔ Final",
    "final.live": "⟳ Live",
    "final.stale": "⚠ {state} (stale)",
    "final.titleFinal": "Result finalized by TTS Server",
    "final.titleLive": "Result not yet finalized — server may revise figures",
    "final.titleStale": "Finality status is from cached data — server may have newer results",
    "tip.clickDay": "Click to view {date}",
    "tip.worked": "Worked",
    "tip.overtime": "Overtime",
    "tip.hour": "Hour",
    "tip.meeting": "Meeting",
    "tip.gap": "No activity recorded",
    "empty.marker": "(no data)",
    "tip.duration": "Duration",
    "tip.note": "Note",
    "tip.reason": "Reason",
    "tip.appsInBlock": "Apps in this block",
    "tip.appTabs": "Tabs in this app",
    "tip.noTabLabel": "The Server sent no tab label for this block",
    "unit.h": "h",
    "unit.m": "m",
    "unit.min": "min",
    "unit.sec": "s",
    "unit.hShort": "h",
    "unit.mShort": "m",
    "time.am": "AM",
    "time.pm": "PM"
  },
  ar: {
    "app.subtitle": "لوحة خادم TTS الرسمي (معتمدة)",
    "action.refresh": "تحديث",
    "action.refresh.title": "تحديث البيانات من خادم TTS",
    "action.print": "طباعة",
    "action.print.title": "طباعة أو حفظ الصفحة كـ PDF (لقطة سريعة — مش بديل عن تصدير السيرفر الرسمي)",
    "action.syncing": "جارٍ التحديث…",
    "action.undo": "تراجع",
    "theme.light": "فاتح",
    "theme.dark": "داكن",
    "theme.warm": "دافي",
    "day.filter": "التاريخ",
    "day.prev": "اليوم السابق",
    "day.next": "اليوم التالي",
    "day.pick": "اختر يومًا",
    "day.today": "اليوم",
    "day.showing": "المعروض",
    "tab.summary": "لوحة الملخص",
    "tab.timeline": "الجدول الزمني",
    "tab.official": "خادم TTS الرسمي",
    "kpi.worked": "وقت العمل",
    "kpi.overtime": "وقت إضافي",
    "kpi.overtime.sub": "معتمد من خادم TTS",
    "kpi.overtime.sub.pending": "من الجدول الزمني، لسه بانتظار الاعتماد",
    "card.pending": "الاعتمادات",
    "card.pending.sub": "{n} في انتظار الاعتماد",
    "pending.overtime": "وقت إضافي",
    "pending.cat.before": "وقت إضافي قبل الشيفت",
    "pending.cat.after": "وقت إضافي بعد الشيفت",
    "pending.cat.dayoff": "وقت إضافي في يوم راحة",
    "pending.cat.holiday": "وقت إضافي في عطلة",
    "pending.remote": "مراجعة جلسة عن بُعد",
    "pending.filed": "اتقدّم {when}",
    "pending.status.pending": "في انتظار الاعتماد",
    "pending.status.approved": "تمت الموافقة",
    "pending.status.rejected": "مرفوض",
    "pending.status.cancelled": "ملغي",
    "kpi.meeting": "اجتماعات",
    "kpi.meeting.sub": "اجتماعات مؤكدة، مستبعدة من وقت العمل",
    "kpi.meeting.sub.timeline": "من فترات الجدول الزمني لخادم TTS، مستبعدة من وقت العمل",
    "trend.title": "نشاط آخر 14 يومًا",
    "trend.sub": "إجماليات معتمدة من خادم TTS",
    "trend.unknown": "لا توجد بيانات محمّلة لهذا اليوم",
    "legend.worked": "عمل",
    "legend.overtime": "إضافي",
    "legend.meeting": "اجتماع",
    "legend.gap": "لا نشاط",
    "card.comparison": "مقارنة الفترات",
    "card.apps": "أكثر التطبيقات استخدامًا",
    "card.apps.count": "{n} تطبيقات نشطة",
    "card.hourly": "النشاط بالساعة",
    "card.hourly.sub": "الدقائق لكل ساعة",
    "card.projects": "المشاريع",
    "card.projects.sub": "وقت العمل لكل مشروع",
    "card.sessions": "سجل الجلسات والأنشطة",
    "card.sessions.count": "{n} فترة",
    "period.week": "أسبوع",
    "period.month": "شهر",
    "period.year": "سنة",
    "filter.all": "الكل",
    "filter.work": "💻 عمل",
    "filter.meeting": "👥 اجتماعات",
    "filter.overtime": "⚡ إضافي",
    "th.type": "النوع",
    "th.source": "المصدر / التطبيق",
    "th.start": "البداية",
    "th.end": "النهاية",
    "th.duration": "المدة",
    "th.note": "ملاحظات",
    "th.category": "الحالة",
    "badge.work": "عمل",
    "badge.meeting": "اجتماع",
    "badge.overtime": "إضافي",
    "th.metric": "المؤشر",
    "th.current": "الحالي",
    "th.previous": "السابق",
    "th.change": "التغيير",
    "metric.worked": "وقت العمل",
    "metric.overtime": "وقت إضافي",
    "metric.meeting": "اجتماعات",
    "metric.topApp": "أكثر تطبيق",
    "cmp.range": "من {start} إلى {end}",
    "timeline.title": "الجدول الزمني للأنشطة",
    "timeline.range": "الجدول الزمني — من {start} إلى {end}",
    "timeline.hint": "مرّر المؤشر على أي جزء لعرض تفاصيله",
    "track.status": "حالة النشاط (عمل / اجتماع / إضافي)",
    "track.apps": "سلسلة التطبيقات النشطة",
    "official.title": "لوحة خادم TTS الرسمية",
    "official.sub": "أرقام معتمدة من الخادم",
    "official.loading": "جارٍ تحميل بيانات الخادم…",
    "official.refresh": "تحديث من الخادم",
    "official.refreshing": "جارٍ التحديث…",
    "official.active": "نشط",
    "official.shift": "الوردية",
    "official.overtime": "إضافي",
    "official.days": "النتائج اليومية الرسمية",
    "official.finality": "الاعتماد النهائي",
    "official.lastRefresh": "بيانات معتمدة من الخادم • آخر تحديث: {when}",
    "official.finalizedAt": "تم الاعتماد في {when}",
    "official.finalized": "معتمد نهائيًا",
    "official.notFinal": "غير معتمد بعد",
    "official.noFinality": "حالة الاعتماد غير متوفرة",
    "official.noVersion": "رقم الإصدار غير متوفر",
    "official.version": "إصدار النتيجة: {v}",
    "official.noRows": "لا توجد نتائج يومية من الخادم.",
    "official.composition": "تكوين الوردية",
    "official.covered": "مغطى {pct} من الوردية",
    "official.ofShift": "{pct} من الوردية",
    "official.overtimeSub": "معتمد من خادم TTS",
    "official.uncovered": "غير مغطى",
    "official.meetingNote": "اجتماعات {meeting}",
    "official.noComposition": "الخادم لم يرسل أرقام تكوين الوردية.",
    "official.trend": "النشاط اليومي الرسمي",
    "official.trendSub": "النشط لكل يوم من خادم TTS",
    "official.legendActive": "نشط",
    "official.noTrend": "الخادم لم يرسل سلسلة يومية.",
    "official.apps": "التطبيقات",
    "official.projects": "المشاريع",
    "official.appsEmpty": "لا يوجد تفصيل تطبيقات لهذا اليوم.",
    "official.projectsEmpty": "لا يوجد تفصيل مشاريع لهذا اليوم.",
    "official.projectsPendingNamed": "لا يوجد وقت مشروع معتمد لهذا اليوم (في انتظار الاعتماد: {projects}).",
    "official.projectsPending": "لا يوجد وقت مشروع معتمد لهذا اليوم (يوجد وقت إضافي في انتظار الاعتماد).",
    "official.unknownItem": "بدون اسم",
    "official.itemsCount": "{n} عنصر",
    "official.failed": "لوحة الخادم الرسمية غير متاحة: {msg}",
    "empty.apps": "لا يوجد نشاط تطبيقات مسجّل في {date}.",
    "empty.hourly": "لا يوجد نشاط بالساعة لهذا اليوم.",
    "empty.projects": "لا يوجد نشاط مرتبط بمشروع في هذا اليوم.",
    "empty.sessions": "لا توجد أنشطة مطابقة لهذا الفلتر في {date}.",
    "empty.timeline": "لا توجد فترات نشاط مسجّلة لهذا اليوم.",
    "empty.appsTimeline": "لا يوجد نشاط تطبيقات لهذا اليوم.",
    "empty.comparison": "لا توجد بيانات مقارنة متاحة.",
    "empty.noDayData": "لا يوجد وقت مسجّل في {date}. هذا يوم فارغ — وليس فقدًا للبيانات.",
    "empty.lastWithData": "آخر يوم به بيانات: {date}",
    "empty.open": "فتح {date}",
    "toast.switched": "المعروض الآن: {date}",
    "toast.noData": "{date} لا يحتوي على بيانات مسجّلة",
    "status.ok": "● خادم TTS ({when})",
    "status.okNoTime": "● خادم TTS",
    "status.stale": "⚠ نسخة مخزّنة ({when})",
    "status.staleNoTime": "⚠ نسخة مخزّنة",
    "status.down": "○ الخادم غير متاح",
    "status.staleBanner": "⚠ يتم عرض بيانات مخزّنة (قديمة){when}. فشل تحديث الخادم: {err}",
    "status.downBanner": "✕ بيانات خادم TTS الرسمي غير متاحة: {err}",
    "status.from": " بتاريخ {when}",
    "status.signIn": "سجّل الدخول أو أعد المحاولة عند الاتصال.",
    "status.serverUnavailable": "الخادم غير متاح",
    "status.syncUnavailable": "○ المزامنة غير متاحة — أعد فتح اللوحة من أيقونة النظام",
    "status.sessionExpired": "○ انتهت الجلسة — أعد فتح اللوحة من أيقونة النظام",
    "final.final": "✔ نهائي",
    "final.live": "⟳ مباشر",
    "final.stale": "⚠ {state} (قديم)",
    "final.titleFinal": "تم اعتماد النتيجة من خادم TTS",
    "final.titleLive": "النتيجة غير معتمدة بعد — قد يعدّلها الخادم",
    "final.titleStale": "حالة الاعتماد من بيانات مخزّنة — قد توجد نتائج أحدث على الخادم",
    "tip.clickDay": "اضغط لعرض {date}",
    "tip.worked": "عمل",
    "tip.overtime": "إضافي",
    "tip.hour": "الساعة",
    "tip.meeting": "اجتماع",
    "tip.gap": "لا نشاط مسجّل",
    "empty.marker": "(لا بيانات)",
    "tip.duration": "المدة",
    "tip.note": "ملاحظة",
    "tip.reason": "السبب",
    "tip.appsInBlock": "التطبيقات داخل الفترة",
    "tip.appTabs": "التبويبات داخل هذا التطبيق",
    "tip.noTabLabel": "الخادم لم يرسل اسم التبويب لهذه الفترة",
    "unit.h": "س",
    "unit.m": "د",
    "unit.min": "دقيقة",
    "unit.sec": "ث",
    "unit.hShort": "س",
    "unit.mShort": "د",
    "time.am": "ص",
    "time.pm": "م"
  }
};

let LANG = 'en';
try {
  const savedLang = localStorage.getItem('tt_lang');
  LANG = (savedLang === 'ar' || savedLang === 'en')
    ? savedLang
    : ((navigator.language || 'en').toLowerCase().indexOf('ar') === 0 ? 'ar' : 'en');
} catch (e) { LANG = 'en'; }

function t(key, vars) {
  const table = I18N[LANG] || I18N.en;
  let out = table[key];
  if (out === undefined) out = I18N.en[key];
  if (out === undefined) out = key;
  if (vars) {
    Object.keys(vars).forEach(k => {
      out = out.replace(new RegExp('\\{' + k + '\\}', 'g'), vars[k]);
    });
  }
  return out;
}

const MONTHS = {
  en: ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'],
  ar: ['يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر', 'ديسمبر']
};
const WEEKDAYS = {
  en: ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'],
  ar: ['الأحد', 'الإثنين', 'الثلاثاء', 'الأربعاء', 'الخميس', 'الجمعة', 'السبت']
};

function pad2(n) { return (n < 10 ? '0' : '') + n; }
// Clock times the way people read them: "1:05 PM", never "13:05". One place to
// change and one place to test — the KPI cards, the chart axis, the timeline
// ruler and the block tooltips all come through here. Arabic gets ص/م, and the
// run is wrapped in an LTR isolate so "1:05 م" is not reordered by the RTL
// paragraph it sits in.
function clockSuffix(hour) { return hour < 12 ? t('time.am') : t('time.pm'); }
function fmtClock(d, withSeconds) {
  if (!d || isNaN(d.getTime())) return '';
  const h = d.getHours();
  let out = (h % 12 || 12) + ':' + pad2(d.getMinutes());
  if (withSeconds) out += ':' + pad2(d.getSeconds());
  out += ' ' + clockSuffix(h);
  return out;
}
function fmtClockHour(hour) {
  const h = ((Number(hour) % 24) + 24) % 24;
  const out = (h % 12 || 12) + ' ' + clockSuffix(h);
  return out;
}
// A Server block carries both the epoch second and a pre-rendered label; the
// epoch wins so the tooltip follows the language toggle.
function fmtClockTs(ts, fallback) {
  const n = Number(ts);
  if (!isFinite(n) || n <= 0) return fallback || '';
  return fmtClock(new Date(n * 1000));
}
// The Server sends a session's start/end already formatted ("13:00", sometimes
// "13:00:00"). Convert only what is unambiguously a 24-hour clock and leave
// everything else exactly as it arrived — a value we cannot read is better shown
// untouched than guessed at.
function fmtClockText(value) {
  const s = String(value === null || value === undefined ? '' : value).trim();
  const m = s.match(/^(\d{1,2}):(\d{2})(?::(\d{2}))?$/);
  if (!m) return s;
  const h = Number(m[1]);
  if (h > 23) return s;
  let out = (h % 12 || 12) + ':' + m[2];
  if (m[3]) out += ':' + m[3];
  out += ' ' + clockSuffix(h);
  return out;
}

// Locale-independent date formatting: never leaks the OS AM/PM markers.
function parseDay(dateStr) {
  const d = new Date(String(dateStr) + 'T00:00:00');
  return isNaN(d.getTime()) ? null : d;
}
function fmtDateLong(dateStr) {
  const d = parseDay(dateStr);
  if (!d) return String(dateStr || '');
  const sep = LANG === 'ar' ? '، ' : ', ';
  return WEEKDAYS[LANG][d.getDay()] + sep + d.getDate() + ' ' + MONTHS[LANG][d.getMonth()] + ' ' + d.getFullYear();
}
const MONTH_MAP_AR = {
  Jan: 'يناير', Feb: 'فبراير', Mar: 'مارس', Apr: 'أبريل', May: 'مايو', Jun: 'يونيو',
  Jul: 'يوليو', Aug: 'أغسطس', Sep: 'سبتمبر', Oct: 'أكتوبر', Nov: 'نوفمبر', Dec: 'ديسمبر'
};
const WEEKDAY_MAP_AR = {
  Sun: 'الأحد', Mon: 'الإثنين', Tue: 'الثلاثاء', Wed: 'الأربعاء',
  Thu: 'الخميس', Fri: 'الجمعة', Sat: 'السبت'
};
// Server date strings arrive as "24 Nov"; translate them in Arabic mode.
function localizeDateText(value) {
  let out = String(value == null ? '' : value);
  if (LANG !== 'ar') return out;
  out = out.replace(/\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b/g, m => MONTH_MAP_AR[m] || m);
  out = out.replace(/\b(Sun|Mon|Tue|Wed|Thu|Fri|Sat)\b/g, m => WEEKDAY_MAP_AR[m] || m);
  return out;
}

function fmtDateShort(dateStr) {
  const d = parseDay(dateStr);
  if (!d) return String(dateStr || '');
  return d.getDate() + ' ' + MONTHS[LANG][d.getMonth()];
}
// Convert a decimal hour value (2.15) into a "2h 09m" style string.
function hoursToHM(value) {
  const total = Math.round((Number(value) || 0) * 60);
  return Math.floor(total / 60) + 'h ' + pad2(total % 60) + 'm';
}
function fmtDateTime(value) {
  const d = (value instanceof Date) ? value : new Date(value);
  if (!d || isNaN(d.getTime())) return '';
  return d.getDate() + ' ' + MONTHS[LANG][d.getMonth()] + ' ' + d.getFullYear() +
    ' · ' + fmtClock(d);
}
// Server durations arrive as "2h 09m"; only the units are localised, and the
// Arabic form is wrapped in a right-to-left isolate. An LTR isolate (U+2066)
// looks safer but is wrong here: it gives the run an LTR base, so the two
// Arabic units are reordered around the digits and "2 س 35 د" renders as
// "2 د 35 س" (minutes first). RLI (U+2067) keeps the hour on the right.
function fmtDur(value) {
  const s = (value === null || value === undefined || value === '') ? '0h 00m' : String(value);
  const m = s.match(/(\d+)\s*h\s*(\d+)\s*m/);
  if (LANG !== 'ar') return m ? (m[1] + 'h ' + m[2] + 'm') : s;
  if (m) return '\u2067' + m[1] + ' ' + t('unit.hShort') + ' ' + m[2] + ' ' + t('unit.mShort') + '\u2069';
  const m2 = s.match(/(\d+)\s*min/);
  if (m2) return '\u2067' + m2[1] + ' ' + t('unit.min') + '\u2069';
  return s;
}

/* The Server formats durations to whole hours and minutes, so any visit under a
   minute arrives as "0h 00m" and the page printed "0 س 00 د": Chrome was open
   for 40 seconds, the row was there, and the time read as nothing. A slice of
   time that happened is never shown as zero — it rounds up to one minute. The
   rounding is applied to the Server's own string, so both languages keep the
   same shape they always had. */
function fmtShortDur(seconds, formatted) {
  const sec = Number(seconds);
  if (isFinite(sec) && sec > 0 && sec < 60) return fmtDur('0h 01m');
  return fmtDur(formatted);
}

/* Seconds to whole minutes, rounded up: a slice of time that happened is never
   reported as zero minutes. ``0`` stays ``0`` — an empty block is not a minute. */
function fmtSecs(seconds) {
  const sec = Number(seconds);
  if (!isFinite(sec) || sec <= 0) return 0;
  return Math.max(1, Math.round(sec / 60));
}

/* One slice *inside* a block, in the unit that can describe it: 40 seconds is
   "40 ث", not "1 دقيقة". Rounding every part up to a minute made the parts sum
   to more than the block they sit in (three 20-second apps inside a one-minute
   block read as three minutes). */
function fmtSlice(seconds) {
  const sec = Math.max(0, Number(seconds) || 0);
  if (sec < 60) return Math.max(1, Math.round(sec)) + ' ' + t('unit.sec');
  return Math.round(sec / 60) + ' ' + t('unit.min');
}

/* =====================================================================
   2. Data state
   ===================================================================== */
let DAYS = ROOT_DATA.days || {};
let ACTIVE_DATE = ROOT_DATA.selected_date || ROOT_DATA.date_str;
let CURRENT_DATA = DAYS[ACTIVE_DATE] || ROOT_DATA;
let ACTIVE_VIEW = 'summary';
let ACTIVE_PERIOD = 'week';
let currentLogFilter = 'all';
let OFFICIAL_LAST = null;
let OFFICIAL_DATE = null;
let OFFICIAL_ERROR = null;
// The employee's own overtime requests (a week back), from /api/official. They
// are what lets the Approvals card say a day's 0 minutes are waiting on a
// decision instead of looking like nothing was recorded.
let OFFICIAL_OVERTIME_REQUESTS = null;
// Monotonic request id: a slow response for an older date must never overwrite
// the figures of the date the user is looking at now.
let OFFICIAL_FETCH_SEQ = 0;
let LIVE_FETCH_IN_FLIGHT = false;
let LIVE_LOADING_DATE = null;
let PREVIOUS_DATE = null;
let OFFICIAL_RESULT_VERSION = null;

function getEmptyDay(dateStr) {
  const d = parseDay(dateStr);
  return {
    date_str: dateStr,
    date_display: fmtDateLong(dateStr),
    day_name: d ? WEEKDAYS[LANG][d.getDay()] : '',
    has_activity: false,
    worked_hours: 0.0,
    worked_formatted: '0h 00m',
    overtime_hours: 0.0,
    overtime_formatted: '0h 00m',
    meeting_hours: 0.0,
    meeting_formatted: '0h 00m',
    first_activity: '—',
    last_activity: '—',
    total_events: 0,
    app_usage: [],
    app_colors: {},
    hourly: Array.from({ length: 24 }, (_, i) => ({
      hour: i,
      label: fmtClockHour(i),
      worked_min: 0, meeting_min: 0, overtime_min: 0, total_active_min: 0
    })),
    status_blocks: [],
    app_blocks: [],
    timeline_window: null,
    history_14: ROOT_DATA.history_14 || [],
    sessions: [],
    activity_log: [],
    projects: [],
    config: ROOT_DATA.config || {}
  };
}

function hasData(day) {
  if (!day) return false;
  if (Number(day.worked_hours || 0) > 0 || Number(day.overtime_hours || 0) > 0) return true;
  if ((day.app_usage || []).length > 0) return true;
  if ((day.status_blocks || []).length > 0) return true;
  if ((day.activity_log || []).length > 0) return true;
  if ((day.sessions || []).length > 0) return true;
  return false;
}

/* =====================================================================
   3. Small UI helpers
   ===================================================================== */
function esc(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function safeColor(c, fallback) {
  const s = String(c == null ? '' : c).trim();
  return /^(#[0-9a-f]{3,8}|var\(--[a-z0-9-]+\))$/i.test(s) ? s : (fallback || '#38bdf8');
}

const tooltip = document.getElementById('timeline-tooltip');
let tooltipText = null;
function showTooltip(e, text) {
  if (text !== tooltipText) { tooltip.innerHTML = text; tooltipText = text; }
  tooltip.style.display = 'block';
  // Measure before placing: the old clamp assumed a two-line box, so a list of
  // ten tabs fell off the bottom edge and the last rows could not be read.
  const w = tooltip.offsetWidth;
  const h = tooltip.offsetHeight;
  let x = e.clientX + 14;
  let y = e.clientY + 14;
  if (x + w > window.innerWidth - 8) x = Math.max(8, e.clientX - w - 14);
  if (y + h > window.innerHeight - 8) y = Math.max(8, e.clientY - h - 14);
  tooltip.style.left = x + 'px';
  tooltip.style.top = y + 'px';
}
function hideTooltip() { tooltip.style.display = 'none'; }

// Re-rendering a day changes the page height (a day with no data collapses the
// tables), which made the browser jump the scroll position - it looked like
// "picking a day throws me back up to the 14-day trend". Keep the viewport
// glued to the card the user is looking at.
function withScrollAnchor(fn) {
  const before = window.scrollY;
  fn();
  // Restore the exact offset: a day with no data collapses the tables, and the
  // browser otherwise dumps the user somewhere else (it felt like "picking a
  // day throws me back up to the 14-day trend").
  if (Math.abs(window.scrollY - before) > 1) window.scrollTo(0, before);
}

// Keep the selected day visible when the 14-day strip has to scroll.
function revealActiveDayColumn() {
  const strip = document.getElementById('history-bars-container');
  if (!strip) return;
  const active = strip.querySelector('.history-col.active-day');
  if (!active || strip.scrollWidth <= strip.clientWidth + 1) return;
  const centred = active.offsetLeft - (strip.clientWidth - active.offsetWidth) / 2;
  // In a right-to-left strip the browser counts scrollLeft from 0 (start, on
  // the right) down to -max, so the same target has the opposite sign.
  if (strip.getAttribute('dir') === 'rtl') {
    const maxScroll = strip.scrollWidth - strip.clientWidth;
    strip.scrollLeft = -Math.max(0, Math.min(maxScroll, centred));
  } else {
    strip.scrollLeft = Math.max(0, centred);
  }
}

function toast(message, actionLabel, actionFn, key) {
  const wrap = document.getElementById('toast-wrap');
  if (!wrap) return;
  // A day-change toast replaces the previous one instead of stacking up.
  if (key) wrap.querySelectorAll('[data-toast-key="' + key + '"]').forEach(node => node.remove());
  const el = document.createElement('div');
  el.className = 'toast';
  if (key) el.setAttribute('data-toast-key', key);
  const span = document.createElement('span');
  span.textContent = message;
  el.appendChild(span);
  if (actionLabel && actionFn) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = actionLabel;
    btn.addEventListener('click', () => { actionFn(); el.remove(); });
    el.appendChild(btn);
  }
  wrap.appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; setTimeout(() => el.remove(), 250); }, 7000);
}

/* =====================================================================
   4. Localisation application
   ===================================================================== */
function applyStaticI18n() {
  document.querySelectorAll('[data-i18n]').forEach(el => {
    const key = el.getAttribute('data-i18n');
    const val = t(key);
    if (val !== key) el.textContent = val;
  });
  document.querySelectorAll('[data-i18n-title]').forEach(el => {
    const val = t(el.getAttribute('data-i18n-title'));
    if (val) el.title = val;
  });
  document.querySelectorAll('[data-lang-btn]').forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute('data-lang-btn') === LANG);
  });
}

function currentTheme() {
  return document.documentElement.getAttribute('data-theme') || 'light';
}

function syncThemeButtons() {
  const cur = currentTheme();
  document.querySelectorAll('[data-theme-btn]').forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute('data-theme-btn') === cur);
  });
}

function setTheme(theme) {
  const next = (theme === 'dark' || theme === 'warm') ? theme : 'light';
  document.documentElement.setAttribute('data-theme', next);
  try { localStorage.setItem('tt_theme', next); } catch (e) {}
  hideTooltip();
  syncThemeButtons();
}

function setLang(lang) {
  LANG = (lang === 'ar') ? 'ar' : 'en';
  try { localStorage.setItem('tt_lang', LANG); } catch (e) {}
  document.documentElement.setAttribute('lang', LANG);
  document.documentElement.setAttribute('dir', LANG === 'ar' ? 'rtl' : 'ltr');
  hideTooltip();
  applyStaticI18n();
  initDateControls();
  withScrollAnchor(renderSelectedDay);
  renderComparison();
  updateServerStatusBanner(ROOT_DATA);
  if (ACTIVE_VIEW === 'official') {
    if (OFFICIAL_LAST && OFFICIAL_DATE === ACTIVE_DATE) {
      renderOfficial(OFFICIAL_LAST);
    } else if (OFFICIAL_ERROR) {
      // applyStaticI18n() reset the state node to "Loading…"; restore the error.
      showOfficialError(OFFICIAL_ERROR);
    }
  }
}

/* =====================================================================
   5. Views
   ===================================================================== */
function switchView(viewName) {
  ACTIVE_VIEW = viewName;
  const views = {
    summary: document.getElementById('view-summary'),
    timeline: document.getElementById('view-timeline'),
    official: document.getElementById('view-official')
  };
  const tabs = {
    summary: document.getElementById('tab-summary-btn'),
    timeline: document.getElementById('tab-timeline-btn'),
    official: document.getElementById('tab-official-btn')
  };
  Object.keys(views).forEach(key => {
    if (views[key]) views[key].style.display = (key === viewName) ? 'block' : 'none';
    if (tabs[key]) {
      tabs[key].classList.toggle('active', key === viewName);
      // Screen readers need the selected tab announced, not just colour.
      tabs[key].setAttribute('aria-selected', key === viewName ? 'true' : 'false');
      tabs[key].setAttribute('tabindex', key === viewName ? '0' : '-1');
    }
  });
  // The official tab carries its own KPIs, so hide the summary blocks there to
  // avoid showing two different sets of "official" numbers at once.
  const summaryOnly = viewName !== 'official';
  ['kpi-section', 'trend-card'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = summaryOnly ? '' : 'none';
  });
  // The timeline is painted while its panel is still `display:none`, so every
  // block label is fitted against a zero width and comes back empty. Repainting
  // once the panel is on screen is what puts the names inside the blocks.
  if (viewName === 'timeline') renderTimeline();
  if (viewName === 'official') fetchOfficialDashboardData(true);
}

/* =====================================================================
   6. 14-day trend
   ===================================================================== */
const TREND_SPAN = 14;
const TREND_AFTER = 6;

function addDays(base, offset) {
  const d = new Date(base.getTime());
  d.setDate(d.getDate() + offset);
  return d;
}

// 14 days centred on the selected day (never running past today, so "today"
// still ends the strip when it is the selected day).
function buildTrendWindow() {
  const sel = parseDay(ACTIVE_DATE) || new Date();
  const today = parseDay(serverToday()) || new Date();
  let end = addDays(sel, TREND_AFTER);
  if (end > today) end = today;
  let start = addDays(end, -(TREND_SPAN - 1));
  // A selection outside the clamped window (a future date, or one older than
  // the 14-day clamp) is re-centred so the chosen day is always visible.
  if (sel < start || sel > end) {
    start = addDays(sel, -TREND_AFTER);
    end = addDays(sel, TREND_SPAN - 1 - TREND_AFTER);
  }
  const out = [];
  for (let i = 0; i < TREND_SPAN; i += 1) out.push(localDateStr(addDays(start, i)));
  return out;
}

// Totals per day: the server's 14-day history plus every day payload we have.
function trendTotals() {
  const map = {};
  (ROOT_DATA.history_14 || []).forEach(row => {
    if (row && row.date) {
      const otH = Number(row.overtime_hours) || 0;
      const meetH = Number(row.meeting_hours) || 0;
      const outsideH = Number(row.unclassified_meeting_hours) || 0;
      const meetExcludedH = Math.max(0, meetH - outsideH);
      const rawWorkedH = Number(row.worked_hours) || 0;
      map[row.date] = {
        worked: Math.max(0, rawWorkedH - meetExcludedH),
        overtime: otH,
        meeting: meetH
      };
    }
  });
  Object.keys(DAYS || {}).forEach(key => {
    const day = DAYS[key];
    if (!day) return;
    const split = dayNetSplit(day);
    map[key] = {
      worked: split.workedSec / 3600,
      overtime: split.overtimeSec / 3600,
      meeting: split.meetingSec / 3600,
      workedSec: split.workedSec,
      overtimeSec: split.overtimeSec,
      meetingSec: split.meetingSec
    };
  });
  return map;
}

function renderHistory() {
  const container = document.getElementById('history-bars-container');
  if (!container) return;
  container.innerHTML = '';

  // The strip starts at the most recent day of the window, on the side the
  // language starts from: English reads left→right, so today is the leftmost
  // column; Arabic reads right→left, so today is the rightmost one. The DOM is
  // emitted newest-first and the container direction follows the language,
  // instead of a hard-coded LTR strip that put today on the right in English.
  container.setAttribute('dir', LANG === 'ar' ? 'rtl' : 'ltr');

  const windowDates = buildTrendWindow();
  const totals = trendTotals();
  const rangeEl = document.getElementById('trend-range');
  if (rangeEl && windowDates.length) {
    rangeEl.textContent = fmtDateShort(windowDates[0]) + ' – ' + fmtDateShort(windowDates[windowDates.length - 1]);
  }

  const maxHours = Math.max(8.0, ...windowDates.map(key => {
    const rec = totals[key];
    return rec ? rec.worked + rec.overtime + (rec.meeting || 0) : 0;
  }));

  windowDates.slice().reverse().forEach(key => {
    const rec = totals[key];
    const known = Boolean(rec);
    const workedH = rec ? rec.worked : 0;
    const otH = rec ? rec.overtime : 0;
    const meetingH = rec ? (rec.meeting || 0) : 0;
    const totalH = workedH + otH + meetingH;
    const isSelected = (key === ACTIVE_DATE);
    const isEmpty = totalH <= 0;

    const col = document.createElement('div');
    col.className = 'history-col'
      + (isSelected ? ' active-day' : '')
      + (isEmpty ? ' is-empty' : '')
      + (known ? '' : ' is-unknown');
    col.setAttribute('role', 'button');
    col.setAttribute('tabindex', '0');
    col.title = t('tip.clickDay', { date: fmtDateLong(key) });

    const track = document.createElement('div');
    track.className = 'bar-track';

    const workedPct = Math.min(100, Math.round((workedH / maxHours) * 100));
    const meetingPct = Math.min(100 - workedPct, Math.round((meetingH / maxHours) * 100));
    const otPct = Math.min(100 - workedPct - meetingPct, Math.round((otH / maxHours) * 100));

    if (isEmpty || workedH > 0) {
      const barWorked = document.createElement('div');
      barWorked.className = 'bar-fill';
      barWorked.style.height = (isEmpty ? 6 : Math.max(7, workedPct)) + '%';
      track.appendChild(barWorked);
    }

    if (meetingH > 0) {
      const barMeeting = document.createElement('div');
      barMeeting.className = 'bar-meeting';
      barMeeting.style.height = Math.max(workedH <= 0 ? 7 : 3, meetingPct) + '%';
      track.appendChild(barMeeting);
    }

    if (otH > 0) {
      const barOt = document.createElement('div');
      barOt.className = 'bar-ot';
      barOt.style.height = Math.max(workedH <= 0 && meetingH <= 0 ? 7 : 3, otPct) + '%';
      track.appendChild(barOt);
    }

    const label = document.createElement('div');
    label.className = 'day-label';
    const dt = parseDay(key);
    label.textContent = dt ? WEEKDAYS[LANG][dt.getDay()] : '';
    const num = document.createElement('div');
    num.className = 'day-num';
    num.textContent = dt ? String(dt.getDate()) : '';

    col.appendChild(track);
    col.appendChild(label);
    col.appendChild(num);

    const open = () => selectDay(key);
    col.addEventListener('click', open);
    col.addEventListener('keydown', ev => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); open(); }
    });
    col.addEventListener('mouseenter', e => {
      const fmtTip = (hrs, sec) => esc(fmtDur(sec !== undefined ? hmString(sec) : hoursToHM(hrs)));
      const detail = known
        ? esc(t('tip.worked')) + ': ' + fmtTip(workedH, rec && rec.workedSec) + '<br>' +
          esc(t('tip.overtime')) + ': ' + fmtTip(otH, rec && rec.overtimeSec) + '<br>' +
          esc(t('tip.meeting')) + ': ' + fmtTip(meetingH, rec && rec.meetingSec) + '<br>' +
          '<span style="color:var(--accent);font-size:11px">👉 ' +
          esc(t('tip.clickDay', { date: '' })).replace(/\s+$/, '') + '</span>'
        : '<span style="color:var(--text-faint)">' + esc(t('trend.unknown')) + '</span>';
      showTooltip(e, '<strong>' + esc(fmtDateLong(key)) + '</strong><br>' + detail);
    });
    col.addEventListener('mouseleave', hideTooltip);

    container.appendChild(col);
  });

  revealActiveDayColumn();
}

/* =====================================================================
   7. Applications / hourly / projects
   ===================================================================== */
/* The executable a usage row belongs to. The Server may name it `app_name`
   (desktop contract) or `application` (Segment vocabulary) — accept both so a
   colour lookup and the "N apps active" count never split one app in two. */
function appBaseName(item) {
  return String((item && (item.app_name || item.application)) || '').trim();
}

/* Distinct executables behind the rows: a browser split by tab is one app. */
function countDistinctApps(appUsage) {
  const seen = new Set();
  (appUsage || []).forEach(item => {
    const name = appBaseName(item);
    if (name) seen.add(name.toLowerCase());
  });
  return seen.size;
}

/* ``seconds`` as the ``Xh YYm`` string ``fmtDur`` expects. */
function hmString(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return hours + 'h ' + String(minutes).padStart(2, '0') + 'm';
}

/* The Server reports a browser as one row *per tab*. This card is about
   applications, so the rows are rolled up per executable before the top-8 cut:
   slicing the raw rows first let a browser with six tabs take six of the eight
   slots — its own total never appeared and two other applications fell off the
   card entirely (19 detected, 8 shown, one of them six times). The tab slices
   are kept on the row so the surface is not lost. */
function groupAppUsage(appUsage) {
  const groups = new Map();
  let total = 0;
  (appUsage || []).forEach(item => {
    const name = appBaseName(item);
    if (!name) return;
    const seconds = Number(item.active_seconds) || 0;
    total += seconds;
    const key = name.toLowerCase();
    let group = groups.get(key);
    if (!group) {
      group = { app_name: name, active_seconds: 0, percentage: 0, slices: [] };
      groups.set(key, group);
    }
    group.active_seconds += seconds;
    group.percentage += Number(item.percentage) || 0;
    const context = String((item && item.context) || '').trim();
    if (context) group.slices.push({ context: context, active_seconds: seconds });
  });

  const rows = Array.from(groups.values());
  rows.forEach(group => {
    group.slices.sort((a, b) => b.active_seconds - a.active_seconds);
    group.percentage = total > 0
      ? Math.round((group.active_seconds / total) * 1000) / 10
      : Math.round(group.percentage * 10) / 10;
    group.title = group.slices.length
      ? group.app_name + ' \u00b7 ' + group.slices.map(s => s.context).join(', ')
      : group.app_name;
  });
  rows.sort((a, b) => b.active_seconds - a.active_seconds);
  return rows;
}

/* The slice line under an executable is one ellipsised row, so three tabs and
   "+7" is all it can ever show. The complete list is carried on the element and
   shown as a tooltip on hover/focus: a manager asking "what was open in Chrome
   today" gets every tab, each on its own line, not a cut-off sentence. */
function appSlicesData(slices) {
  return encodeURIComponent(JSON.stringify((slices || []).map(s => ({
    c: String(s.context || ''),
    s: Number(s.seconds != null ? s.seconds : s.active_seconds) || 0
  }))));
}
function appSlicesHtml(slices, limit) {
  const all = slices || [];
  if (!all.length) return '';
  const n = limit || 3;
  const shown = all.slice(0, n).map(s => esc(s.context) + ' ' +
    esc(fmtSlice(s.seconds != null ? s.seconds : s.active_seconds)));
  if (all.length > n) shown.push('+' + (all.length - n));
  return '<div class="app-slices" data-slices="' + appSlicesData(all) + '" tabindex="0">' +
    '<span class="app-ctx">' + shown.join(' \u00b7 ') + '</span></div>';
}
function appSlicesListHtml(el) {
  let rows = [];
  try {
    rows = JSON.parse(decodeURIComponent(el.getAttribute('data-slices') || '')) || [];
  } catch (e) { rows = []; }
  if (!rows.length) return '';
  const item = el.closest ? el.closest('.app-item') : null;
  const exe = item ? item.querySelector('.app-exe, .app-name') : null;
  const title = exe ? exe.textContent.trim() : '';
  const total = rows.reduce((sum, r) => sum + (Number(r.s) || 0), 0);
  return '<div class="tip-list">' +
    '<div class="tip-head" dir="auto">' + esc(title) + '</div>' +
    '<div class="tip-sub">' + esc(t('tip.appTabs')) + ' \u00b7 ' + rows.length +
      ' \u00b7 ' + esc(fmtSlice(total)) + '</div>' +
    rows.map(r => '<div class="tip-row"><span class="tip-name">' + esc(r.c) + '</span>' +
      '<span class="tip-dur">' + esc(fmtSlice(r.s)) + '</span></div>').join('') +
    '</div>';
}
function wireAppSlices(scope) {
  const root = scope || document;
  root.querySelectorAll('.app-slices[data-slices]').forEach(el => {
    if (el.dataset.wired === '1') return;
    el.dataset.wired = '1';
    const show = e => showTooltip(e, appSlicesListHtml(el));
    el.addEventListener('mouseenter', show);
    el.addEventListener('mousemove', show);
    el.addEventListener('mouseleave', hideTooltip);
    el.addEventListener('focus', () => {
      const box = el.getBoundingClientRect();
      showTooltip({ clientX: box.left + 24, clientY: box.top + box.height }, appSlicesListHtml(el));
    });
    el.addEventListener('blur', hideTooltip);
  });
}

function renderApps() {
  const container = document.getElementById('apps-container');
  if (!container) return;
  container.innerHTML = '';
  const appUsage = CURRENT_DATA.app_usage || [];
  const appColors = CURRENT_DATA.app_colors || {};

  if (!appUsage.length) {
    container.innerHTML = '<div class="empty-note">' + esc(t('empty.apps', { date: fmtDateLong(ACTIVE_DATE) })) + '</div>';
    return;
  }

  groupAppUsage(appUsage).slice(0, 8).forEach(row => {
    const name = row.app_name;
    const color = safeColor(appColors[name], '#38bdf8');
    const slicesHtml = appSlicesHtml(row.slices);
    const div = document.createElement('div');
    div.className = 'app-item';
    div.innerHTML =
      '<div class="app-header">' +
        '<span class="app-name" title="' + esc(row.title) + '"><span class="app-dot" style="background:' + color + '"></span>' +
          '<span class="app-name-text"><span class="app-exe">' + esc(name) + '</span></span></span>' +
        '<span>' + esc(fmtShortDur(row.active_seconds, hmString(row.active_seconds))) + ' · ' + esc(row.percentage) + '%</span>' +
      '</div>' +
      slicesHtml +
      '<div class="app-bar-bg"><div class="app-bar-fill" style="width:' + Math.min(100, Number(row.percentage) || 0) + '%;background:' + color + '"></div></div>';
    container.appendChild(div);
  });
  wireAppSlices(container);
}

function renderHourly() {
  const container = document.getElementById('hourly-container');
  if (!container) return;
  container.innerHTML = '';
  const hourly = CURRENT_DATA.hourly || [];
  if (!hourly.length) {
    container.innerHTML = '<div class="empty-note">' + esc(t('empty.hourly')) + '</div>';
    return;
  }

  hourly.forEach(h => {
    const col = document.createElement('div');
    col.className = 'hour-col';
    const worked = Number(h.worked_min) || 0;
    const meeting = Number(h.meeting_min) || 0;
    const ot = Number(h.overtime_min) || 0;
    const rawTotal = worked + ot + meeting;
    const totalMin = Math.min(60, rawTotal);
    const heightPct = Math.round((totalMin / 60) * 100);
    // The Server labels its own hours ("09:00"); the axis reads the hour from
    // the number so it matches the ruler and the cards ("9 ص").
    const hourLabel = fmtClockHour(h.hour);

    const seg = (cls, val) => val > 0
      ? '<div class="' + cls + '" style="height:' + Math.round((val / Math.max(1, rawTotal)) * 100) + '%"></div>'
      : '';

    col.innerHTML =
      '<div class="hour-stack" style="height:' + Math.max(2, heightPct) + '%">' +
        seg('segment-work', worked) + seg('segment-meeting', meeting) +
        seg('segment-ot', ot) +
      '</div>' +
      '<div class="hour-label">' + (h.hour % 3 === 0 ? esc(hourLabel) : '') + '</div>';

    col.addEventListener('mouseenter', e => {
      showTooltip(e,
        '<strong>' + esc(t('tip.hour')) + ' ' + esc(hourLabel) + '</strong><br>' +
        esc(t('tip.worked')) + ': ' + worked + ' ' + esc(t('unit.min')) + '<br>' +
        esc(t('tip.meeting')) + ': ' + meeting + ' ' + esc(t('unit.min')) + '<br>' +
        esc(t('tip.overtime')) + ': ' + ot + ' ' + esc(t('unit.min'))
      );
    });
    col.addEventListener('mouseleave', hideTooltip);
    container.appendChild(col);
  });
}

function renderProjects() {
  const container = document.getElementById('projects-container');
  if (!container) return;
  const rows = (CURRENT_DATA && CURRENT_DATA.projects) ? CURRENT_DATA.projects : [];
  if (!rows.length) {
    container.innerHTML = '<div class="empty-note">' + esc(t('empty.projects')) + '</div>';
    return;
  }
  container.innerHTML = rows.map(row =>
    '<div class="app-item">' +
      '<div class="app-header">' +
        '<span class="app-name">' + esc(row.name) + '</span>' +
        '<span>' + esc(fmtDur(row.worked_formatted)) + ' · ' + esc(row.percentage) + '%</span>' +
      '</div>' +
      '<div class="app-bar-bg"><div class="app-bar-fill" style="width:' + Math.min(100, Number(row.percentage) || 0) + '%;background:var(--project)"></div></div>' +
    '</div>'
  ).join('');
}

/* =====================================================================
   8. Sessions table
   ===================================================================== */
function setLogFilter(filterType) {
  currentLogFilter = filterType;
  document.querySelectorAll('[data-filter]').forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute('data-filter') === filterType);
  });
  const logToggle = document.getElementById('log-toggle');
  const logBody = document.getElementById('log-body');
  if (logToggle && logBody && logBody.style.display === 'none') {
    logToggle.setAttribute('aria-expanded', 'true');
    logBody.style.display = 'block';
  }
  renderSessions();
}

/* The span of one timeline block, in whichever space it was sent in: real
   timestamps when the Server provides them, percentages of the ruler when it
   only provides those. ``pct`` marks the second case so two blocks are never
   compared across the two spaces. */
function blockSpan(block) {
  if (!block) return null;
  const s = Number(block.start_ts) || 0;
  const e = Number(block.end_ts) || 0;
  if (s && e && e > s) return { s: s, e: e, pct: false };
  const sp = Number(block.start_pct);
  const wp = Number(block.width_pct);
  if (isFinite(sp) && isFinite(wp) && wp > 0) return { s: sp, e: sp + wp, pct: true };
  return null;
}

/* The session log is a list of blocks, and each block carries ONE source: the
   app that dominated it. A browser used for 13 minutes inside a 47-minute
   editor block therefore never gets a row of its own, and its time looks like
   it belongs to the editor. This returns the other apps that were actually in
   the foreground inside the block, from the Server's own ``app_blocks`` — no
   local computation and no extra request.

   Rows are grouped by app *and* context, so ten minutes of Chrome reads
   "chrome.exe · YouTube 6m" + "chrome.exe · GitHub 4m" instead of one
   anonymous "chrome.exe 10m". */
function blockAppBreakdown(block, excludeApp) {
  const target = blockSpan(block);
  if (!target) return [];
  const acc = {};
  (CURRENT_DATA.app_blocks || []).forEach(b => {
    if (!b.app || b.app === excludeApp) return;
    const span = blockSpan(b);
    if (!span || span.pct !== target.pct) return;
    const overlap = Math.min(span.e, target.e) - Math.max(span.s, target.s);
    if (overlap <= 0) return;
    const key = String(b.app) + '\u0000' + String(b.context || '');
    if (!acc[key]) acc[key] = { app: b.app, context: String(b.context || ''), sec: 0 };
    acc[key].sec += overlap;
  });
  const rows = Object.keys(acc).map(key => acc[key]).sort((a, b) => b.sec - a.sec);
  if (target.pct) {
    // Percentage overlap only becomes a duration once the ruler's span is known.
    const win = CURRENT_DATA.timeline_window || {};
    const spanSec = (Number(win.end_ts) || 0) - (Number(win.start_ts) || 0);
    rows.forEach(row => { row.sec = spanSec > 0 ? (row.sec / 100) * spanSec : 0; });
  }
  return rows;
}

/* "chrome.exe · YouTube" when the tab label is known, "chrome.exe" otherwise. */
function appWithContext(app, context) {
  const name = String(app || '');
  const ctx = String(context || '').trim();
  return ctx ? name + ' \u00b7 ' + ctx : name;
}

/* Native apps never carry a tab label; only browsers can miss one. */
const BROWSER_EXECUTABLES = new Set([
  'chrome.exe', 'chromium.exe', 'msedge.exe', 'brave.exe',
  'firefox.exe', 'opera.exe', 'opera_gx.exe', 'vivaldi.exe',
  'arc.exe', 'librewolf.exe', 'waterfox.exe'
]);

function isBrowserApp(app) {
  return BROWSER_EXECUTABLES.has(String(app || '').trim().toLowerCase());
}

/* A block is only as wide as its slice of the day, so the longest label is not
   always printable. Try the candidates from longest to shortest and keep the
   first that fits: a name is never cut in the middle ("Meeting · Goo|"), the
   block keeps the shorter form, and the tooltip always carries the full text.
   The fit is measured, not guessed: the block clips its own overflow, so
   ``scrollWidth`` against ``clientWidth`` is the exact answer. Must be called
   after the element is in the document so it has a width. */
function fitBlockLabel(el, candidates) {
  if ((el.clientWidth || 0) <= 0) return '';
  for (let i = 0; i < candidates.length; i += 1) {
    const text = candidates[i];
    if (!text) continue;
    el.textContent = text;
    if (el.scrollWidth <= el.clientWidth + 1) return text;
  }
  el.textContent = '';
  return '';
}

/* Break and idle rows are not part of this build's product any more: it records
   and uploads active work only. The log drops them so the table says the same
   thing as the cards above it and the track beside it. */
const HIDDEN_LOG_CATEGORIES = {
  break: true, pause: true, away: true, idle: true, inactive: true
};
function isHiddenLogRow(row) {
  const cat = String((row && (row.category || row.type)) || '').trim().toLowerCase();
  return HIDDEN_LOG_CATEGORIES[cat] === true;
}

function renderSessions() {
  const tbody = document.getElementById('sessions-tbody');
  if (!tbody) return;
  tbody.innerHTML = '';

  const fullList = ((CURRENT_DATA.activity_log && CURRENT_DATA.activity_log.length > 0)
    ? CURRENT_DATA.activity_log
    : (CURRENT_DATA.sessions || [])).filter(row => !isHiddenLogRow(row));

  let filtered = fullList;
  if (currentLogFilter !== 'all') {
    filtered = fullList.filter(item => {
      const cat = String(item.category || item.type || '').toLowerCase();
      return cat.indexOf(currentLogFilter) !== -1;
    });
  }

  const countEl = document.getElementById('log-count');
  if (countEl) countEl.textContent = t('card.sessions.count', { n: filtered.length });

  if (!filtered.length) {
    tbody.innerHTML = '<tr><td colspan="7"><div class="empty-note">' +
      esc(t('empty.sessions', { date: fmtDateLong(ACTIVE_DATE) })) + '</div></td></tr>';
    return;
  }

  filtered.forEach(s => {
    const cat = String(s.category || s.type || 'work').toLowerCase().replace(/[^a-z-]/g, '');
    const durDisplay = s.duration_formatted
      ? fmtShortDur(Number(s.duration_min) * 60, s.duration_formatted)
      : (s.duration_min + ' ' + t('unit.min'));
    const badgeKey = 'badge.' + cat;
    const badgeText = I18N[LANG][badgeKey] ? t(badgeKey) : (s.type || '');
    const extras = (cat === 'work' || cat === 'worked' || cat === 'overtime')
      ? blockAppBreakdown(s, s.source).filter(x => x.sec >= 30)
      : [];
    let extraHtml = '';
    if (extras.length) {
      const asText = x => esc(appWithContext(x.app, x.context)) + ' ' + fmtSlice(x.sec);
      const shown = extras.slice(0, 3).map(asText).join(' · ');
      const full = extras.map(asText).join(' · ');
      extraHtml = '<div class="block-apps" title="' + full + '">' + shown + '</div>';
    }
    const tr = document.createElement('tr');
    tr.innerHTML =
      '<td><span class="badge badge-' + esc(cat) + '">' + esc(badgeText) + '</span></td>' +
      '<td><strong>' + esc(s.source) + '</strong>' + extraHtml + '</td>' +
      '<td>' + esc(fmtClockText(s.start)) + '</td>' +
      '<td>' + esc(fmtClockText(s.end)) + '</td>' +
      '<td>' + esc(durDisplay) + '</td>' +
      '<td>' + (esc(s.note) || '—') + '</td>' +
      '<td>' + (esc(s.reason) || '—') + '</td>';
    tbody.appendChild(tr);
  });
}

/* =====================================================================
   9. Timeline
   ===================================================================== */
// Server block labels are English ("Work", "Meeting"); translate by type.
// Keys match the normalised types emitted by tts_api._SEGMENT_TYPE_MAP.
const BLOCK_LABEL_KEYS = {
  work: 'tip.worked', meeting: 'tip.meeting', overtime: 'tip.overtime',
  worked: 'tip.worked'
};

/* The Server names its segment types its own way — ``worked``, ``idle``,
   ``pause`` — while the stylesheet has one class per *meaning*. Fold the raw
   type onto that meaning before it reaches the DOM: ``block-worked`` matched no
   rule, so a work block was drawn with no background and the whole work day
   disappeared from the status track while the meetings stayed visible. */
const BLOCK_TYPE_ALIASES = {
  work: 'work', worked: 'work', working: 'work', active: 'work', remote: 'work',
  meeting: 'meeting', meetings: 'meeting',
  overtime: 'overtime', ot: 'overtime',
  break: 'break', pause: 'break', away: 'break',
  idle: 'inactive', inactive: 'inactive',
  unknown: 'unknown'
};
/* Idle and break are not drawn at all any more. This build records and uploads
   only active work, so a break or idle stretch is time the Server has nothing
   for — the track leaves it as a hatched gap ("No activity") instead of
   painting a colour the product no longer reports. Dropping the type here (and
   not in the payload) also means an older Server that still sends the blocks
   cannot paint them back. */
const HIDDEN_BLOCK_TYPES = { break: true, inactive: true };
function blockTypeOf(b) {
  const raw = String((b && (b.type || b.kind || b.status)) || '').trim().toLowerCase();
  // Anything this build does not know becomes "unknown", which has a rule of
  // its own. Returning the raw type painted "block-xyz" — no rule, no colour.
  return BLOCK_TYPE_ALIASES[raw] || 'unknown';
}
function isHiddenBlock(b) {
  return HIDDEN_BLOCK_TYPES[blockTypeOf(b)] === true;
}
function blockLabel(b) {
  const key = BLOCK_LABEL_KEYS[blockTypeOf(b)];
  if (key) return t(key);
  return b.label || '';
}

/* The ruler follows the blocks, not the Server's window. The Server pads its
   window by half an hour at each end, so a day whose last captured minute was
   16:58 was drawn out to 17:28 — a time that never happened, painted as idle.
   The blocks are the day; the window is only the fallback for a day that
   carries none. */
function timelineSpan(win, blocks) {
  let start = 0;
  let end = 0;
  (blocks || []).forEach(b => {
    const s = Number(b && b.start_ts) || 0;
    const e = Number(b && b.end_ts) || 0;
    if (s > 0 && e > s) {
      if (!start || s < start) start = s;
      if (!end || e > end) end = e;
    }
  });
  if (start && end > start) return { start: start, end: end, fromBlocks: true };
  const ws = Number((win || {}).start_ts) || 0;
  const we = Number((win || {}).end_ts) || 0;
  if (ws && we > ws) return { start: ws, end: we, fromBlocks: false };
  return null;
}

/* Minutes inside the span that no block covers. Only gaps of a minute or more
   are drawn: a one-second seam between two adjacent segments is not idle time. */
function gapBlocks(blocks, span) {
  if (!span || !span.fromBlocks) return [];
  const covered = (blocks || [])
    .map(b => [Number(b.start_ts) || 0, Number(b.end_ts) || 0])
    .filter(pair => pair[0] > 0 && pair[1] > pair[0])
    .sort((a, b) => a[0] - b[0]);
  const out = [];
  let cursor = span.start;
  covered.forEach(pair => {
    if (pair[0] - cursor >= 60) {
      out.push({ start_ts: cursor, end_ts: pair[0], duration_sec: pair[0] - cursor });
    }
    if (pair[1] > cursor) cursor = pair[1];
  });
  if (span.end - cursor >= 60) {
    out.push({ start_ts: cursor, end_ts: span.end, duration_sec: span.end - cursor });
  }
  return out;
}

function renderTimeline() {
  const ruler = document.getElementById('ruler-container');
  const win = CURRENT_DATA.timeline_window || {};
  const title = document.getElementById('timeline-title');
  // Idle/break blocks are dropped before anything is measured: the span, the
  // gap fill and both tracks must agree on what the day contains, otherwise the
  // gaps would be computed around blocks nobody can see.
  const blocks = (CURRENT_DATA.status_blocks || []).filter(b => !isHiddenBlock(b));
  const appBlocks = CURRENT_DATA.app_blocks || [];
  // One span for the ruler and both tracks, taken from the blocks themselves.
  const span = timelineSpan(win, blocks.concat(appBlocks));
  const gaps = gapBlocks(blocks, span);
  const startTs = span ? span.start : 0;
  const endTs = span ? span.end : 0;

  // A label is a clock time, never a Server string: "17:28" beside a "5 م" tick
  // read as two different times on one axis. The epoch wins; a pre-rendered
  // label is only converted (never printed raw) when there is no epoch.
  const startLabel = startTs
    ? fmtClockTs(startTs, fmtClockText(win.start_label))
    : fmtClockText(win.start_label);
  const endLabel = endTs
    ? fmtClockTs(endTs, fmtClockText(win.end_label))
    : fmtClockText(win.end_label);

  if (title) {
    title.textContent = startLabel
      ? t('timeline.range', { start: startLabel, end: endLabel })
      : t('timeline.title');
  }

  // Percent of the shared span, so a block and a tick can never disagree.
  const pctOf = (ts) => (span ? ((ts - startTs) / (endTs - startTs)) * 100 : 0);
  const place = (el, from, to) => {
    const left = Math.max(0, Math.min(100, from));
    const right = Math.max(left, Math.min(100, to));
    el.style.left = left + '%';
    el.style.width = Math.max(0.2, right - left) + '%';
  };

  if (ruler) {
    ruler.innerHTML = '';
    if (startTs && endTs && endTs > startTs) {
      const spanH = (endTs - startTs) / 3600000;
      const stepH = spanH <= 8 ? 1 : (spanH <= 14 ? 2 : 3);
      const first = new Date(startTs * 1000);
      first.setMinutes(0, 0, 0);
      // Start the ruler on the first full hour inside the window so a tick is
      // never drawn before the window start with a misleading label.
      if (Math.round(first.getTime() / 1000) < startTs) first.setHours(first.getHours() + 1);
      let time = first.getTime();
      let lastPct = -100;
      for (; time / 1000 <= endTs; time += stepH * 3600000) {
        const sec = Math.max(startTs, Math.round(time / 1000));
        const pct = pctOf(sec);
        // Skip labels that would collide with the previous tick.
        if (pct - lastPct < 5) continue;
        lastPct = pct;
        const d = document.createElement('div');
        d.className = 'timeline-ruler-hour';
        d.style.left = Math.min(99, pct) + '%';
        if (pct > 90) d.style.transform = 'translateX(-100%)';
        d.textContent = fmtClockHour(new Date(time).getHours());
        ruler.appendChild(d);
      }
      const last = document.createElement('div');
      last.className = 'timeline-ruler-hour';
      last.style.left = '100%';
      last.style.transform = 'translateX(-100%)';
      last.textContent = endLabel;
      // Only draw the closing label when it will not collide with the last tick.
      if (endLabel && 100 - lastPct > 6) ruler.appendChild(last);
    } else {
      for (let i = 0; i <= 24; i += 2) {
        const d = document.createElement('div');
        d.className = 'timeline-ruler-hour';
        d.style.left = (i / 24) * 100 + '%';
        if (i === 24) d.style.transform = 'translateX(-100%)';
        d.textContent = fmtClockHour(i);
        ruler.appendChild(d);
      }
    }
  }

  const statusTrack = document.getElementById('track-status');
  if (statusTrack) {
    statusTrack.innerHTML = '';
    if (!blocks.length) {
      statusTrack.innerHTML = '<div class="empty-note">' + esc(t('empty.timeline')) + '</div>';
    } else {
      // Gaps first: they are the track's own background made explicit, and a
      // block must always paint over them.
      gaps.forEach(g => {
        const el = document.createElement('div');
        el.className = 'timeline-block block-gap';
        place(el, pctOf(g.start_ts), pctOf(g.end_ts));
        el.addEventListener('mouseenter', e => {
          showTooltip(e,
            '<strong>' + esc(t('tip.gap')) + '</strong><br>' +
            esc(fmtClockTs(g.start_ts)) + ' → ' + esc(fmtClockTs(g.end_ts)) + '<br>' +
            esc(t('tip.duration')) + ': ' + fmtSecs(g.duration_sec) + ' ' + esc(t('unit.min'))
          );
        });
        el.addEventListener('mouseleave', hideTooltip);
        statusTrack.appendChild(el);
      });
      blocks.forEach(b => {
        const el = document.createElement('div');
        const type = blockTypeOf(b);
        el.className = 'timeline-block block-' + esc(type);
        const hasTs = Number(b.start_ts) > 0 && Number(b.end_ts) > 0;
        if (hasTs && span) {
          place(el, pctOf(Number(b.start_ts)), pctOf(Number(b.end_ts)));
        } else {
          const left = Number(b.start_pct) || 0;
          place(el, left, left + (Number(b.width_pct) || 0));
        }
        const blockName = blockLabel(b);
        // Name what the block actually was: the meeting provider, or the tab of
        // the application that was on screen. A bare "Meeting" left the user
        // guessing which call it was, and a bare "Work" which app.
        const detail = String(b.context || b.app || '').trim();
        const inlineName = detail ? blockName + ' \u00b7 ' + detail : blockName;
        el.addEventListener('mouseenter', e => {
          const apps = blockAppBreakdown(b, null).filter(x => x.sec >= 30);
          const appsHtml = apps.length
            ? '<br><span style="color:var(--text-faint)">' + esc(t('tip.appsInBlock')) + '</span>' +
              apps.slice(0, 5).map(x => '<br>\u2022 ' + esc(appWithContext(x.app, x.context)) +
                ' \u2014 ' + fmtSlice(x.sec)).join('')
            : '';
          showTooltip(e,
            '<strong>' + esc(inlineName) + '</strong><br>' +
            esc(fmtClockTs(b.start_ts, b.start_time)) + ' → ' +
            esc(fmtClockTs(b.end_ts, b.end_time)) + '<br>' +
            esc(t('tip.duration')) + ': ' + fmtSecs(b.duration_sec) + ' ' + esc(t('unit.min')) +
            (b.note ? '<br>' + esc(t('tip.note')) + ': ' + esc(b.note) : '') +
            (b.reason ? '<br>' + esc(t('tip.reason')) + ': ' + esc(b.reason) : '') +
            appsHtml
          );
        });
        el.addEventListener('mouseleave', hideTooltip);
        statusTrack.appendChild(el);
        el.textContent = fitBlockLabel(el, [inlineName, blockName]);
      });
    }
  }

  const appsTrack = document.getElementById('track-apps');
  if (appsTrack) {
    appsTrack.innerHTML = '';
    if (!appBlocks.length) {
      appsTrack.innerHTML = '<div class="empty-note">' + esc(t('empty.appsTimeline')) + '</div>';
    } else {
      appBlocks.forEach(b => {
        const el = document.createElement('div');
        el.className = 'timeline-block';
        const hasTs = Number(b.start_ts) > 0 && Number(b.end_ts) > 0;
        if (hasTs && span) {
          place(el, pctOf(Number(b.start_ts)), pctOf(Number(b.end_ts)));
        } else {
          const left = Number(b.start_pct) || 0;
          place(el, left, left + (Number(b.width_pct) || 0));
        }
        // Never let a block without a colour fall through to transparent.
        el.style.background = safeColor(b.color, 'var(--accent)');
        el.style.color = '#0b1424';
        // The tab/site the Server echoed back turns "chrome.exe" into
        // "chrome.exe · YouTube" — the only way to read a browser block.
        const label = appWithContext(b.app, b.context);
        el.addEventListener('mouseenter', e => {
          showTooltip(e,
            '<strong>' + esc(label) + '</strong><br>' +
            esc(fmtClockTs(b.start_ts, b.start_time)) + ' → ' +
            esc(fmtClockTs(b.end_ts, b.end_time)) + '<br>' +
            esc(t('tip.duration')) + ': ' + fmtSecs(b.duration_sec) + ' ' + esc(t('unit.min')) +
            ((b.context || !isBrowserApp(b.app)) ? '' : '<br><span style="color:var(--text-faint)">' + esc(t('tip.noTabLabel')) + '</span>')
          );
        });
        el.addEventListener('mouseleave', hideTooltip);
        appsTrack.appendChild(el);
        el.textContent = fitBlockLabel(el, [label, String(b.app || '')]);
      });
    }
  }
}

/* =====================================================================
   10. Day navigation
   ===================================================================== */
function initDateControls() {
  const picker = document.getElementById('date-picker-input');
  const dropdown = document.getElementById('date-dropdown');
  if (!picker || !dropdown) return;

  picker.value = ACTIVE_DATE;
  dropdown.innerHTML = '';

  const dates = (ROOT_DATA.available_dates && ROOT_DATA.available_dates.length > 0)
    ? [...ROOT_DATA.available_dates]
    : Object.keys(DAYS).sort().reverse();

  if (dates.indexOf(ACTIVE_DATE) === -1) dates.unshift(ACTIVE_DATE);

  const todayStr = serverToday();

  dates.forEach(dStr => {
    const opt = document.createElement('option');
    opt.value = dStr;
    let label = dStr;
    const dd = parseDay(dStr);
    if (dStr === todayStr) {
      label += ' — ' + t('day.today');
    } else if (dd) {
      label += ' — ' + WEEKDAYS[LANG][dd.getDay()];
    } else if (DAYS[dStr] && DAYS[dStr].day_name) {
      label += ' — ' + DAYS[dStr].day_name;
    }
    if (!hasData(DAYS[dStr])) label += ' ' + t('empty.marker');
    opt.textContent = label;
    dropdown.appendChild(opt);
  });

  dropdown.value = ACTIVE_DATE;
}

function updateEmptyDayBanner() {
  const banner = document.getElementById('empty-day-banner');
  const text = document.getElementById('empty-day-text');
  const jump = document.getElementById('empty-day-jump');
  if (!banner) return;

  if (hasData(CURRENT_DATA)) {
    banner.classList.remove('show');
    return;
  }

  if (LIVE_LOADING_DATE === ACTIVE_DATE) {
    banner.classList.add('show');
    if (text) text.textContent = t('action.syncing');
    if (jump) jump.style.display = 'none';
    return;
  }

  banner.classList.add('show');
  if (text) text.textContent = t('empty.noDayData', { date: fmtDateLong(ACTIVE_DATE) });

  const candidates = (ROOT_DATA.history_14 || [])
    .filter(d => (Number(d.worked_hours) || 0) + (Number(d.overtime_hours) || 0) > 0)
    .map(d => d.date)
    .sort();
  const latest = candidates.length ? candidates[candidates.length - 1] : null;

  if (jump) {
    if (latest && latest !== ACTIVE_DATE) {
      jump.style.display = 'inline-flex';
      jump.textContent = t('empty.open', { date: fmtDateShort(latest) });
      jump.onclick = () => selectDay(latest);
    } else {
      jump.style.display = 'none';
    }
  }
}

/* ---------------------------------------------------------------------
   Worked Time holds activity only: meetings and overtime stand on their own
   ---------------------------------------------------------------------
   The Server's ``worked_hours`` is the union of activity and meetings
   (``ClientDashboardCalculator.Calculate``), and pending overtime sits inside
   it too until it is approved. A meeting is time in a meeting and overtime is
   overtime, not time worked: leaving either inside the Worked card made the
   cards count the same minutes twice, and made the Summary disagree with the
   Official tab, whose ``activeMinutes`` never contains a meeting session.

   The meeting figure is taken from the timeline's meeting blocks — the same
   number the Meetings card prints, including a meeting still in progress —
   and only falls back to the Server's day total when the day carries no blocks
   at all. ``unclassified_meeting_hours`` is the meeting time the Server itself
   left out of worked (a meeting outside the tracked window or inside
   overtime), so what comes off here is exactly the part that sits inside the
   total — and never more than the card shows.
   --------------------------------------------------------------------- */
/* "5h 05m" -> 18300. The Server's formatted string is whole minutes, so the
   arithmetic below never drifts by the rounding in ``*_hours`` (5.08 h is
   4h 19m once it is turned back into seconds). */
function durToSec(text) {
  const clean = String(text === null || text === undefined ? '' : text).replace(/,/g, '');
  const m = clean.match(/(\d+)\s*h\s*(\d+)\s*m/);
  if (m) return Number(m[1]) * 3600 + Number(m[2]) * 60;
  const mins = clean.match(/(\d+)\s*min/);
  return mins ? Number(mins[1]) * 60 : 0;
}

/* The figure the Meetings card prints: every meeting block, pending ones
   included (owner rule 2026-12-16: an auto-detected meeting shows its minutes
   at once, without waiting for approval). The Server's day total is only the
   fallback for a day that carries no meeting blocks at all. */
function displayedMeetingSeconds(day) {
  if (!day) {
    const fromSegments = segmentMeetingSeconds();
    if (fromSegments > 0) return fromSegments;
  } else {
    const fromDaySegments = segmentMeetingSeconds(day);
    if (fromDaySegments > 0) return fromDaySegments;
  }
  const src = day || CURRENT_DATA;
  return durToSec(src.meeting_formatted)
    || Math.round((Number(src.meeting_hours) || 0) * 3600);
}

/* Meeting time that sits inside Worked Time and has to come off it. A pending
   meeting block (``counted: false``) is already outside the Server's worked
   total, so it stays on the Meetings card without being subtracted from
   Worked — taking it off would remove minutes that were never in the total.
   The Server's day total is the fallback when no meeting block exists. */
function meetingSecondsForWorked(day) {
  const src = day || CURRENT_DATA;
  let counted = 0;
  let sawMeetingBlock = false;
  (src.status_blocks || []).forEach(b => {
    const sec = Number(b && b.duration_sec)
      || (Number(b && b.end_ts) - Number(b && b.start_ts))
      || 0;
    if (sec <= 0 || blockTypeOf(b) !== 'meeting') return;
    sawMeetingBlock = true;
    if (b && b.counted === false) return;
    counted += sec;
  });
  if (sawMeetingBlock) return counted;
  return durToSec(src.meeting_formatted)
    || Math.round((Number(src.meeting_hours) || 0) * 3600);
}

function workedNetOfMeetings(day) {
  const src = day || CURRENT_DATA;
  const workedSec = durToSec(src.worked_formatted)
    || Math.round((Number(src.worked_hours) || 0) * 3600);
  const approvedOtSec = durToSec(src.overtime_formatted)
    || Math.round((Number(src.overtime_hours) || 0) * 3600);
  // The Server's worked total holds activity + meetings + any overtime that is
  // not approved yet; approved overtime sits on its own card. Add the approved
  // figure back so this is the day's gross active time, then take meetings and
  // overtime off once — each on its own card, never inside Worked.
  const grossSec = workedSec + approvedOtSec;
  const meetingSec = meetingSecondsForWorked(src);
  const outsideSec = durToSec(src.unclassified_meeting_formatted)
    || Math.round((Number(src.unclassified_meeting_hours) || 0) * 3600);
  const meetingExcluded = Math.max(0, Math.min(meetingSec - outsideSec, grossSec));
  return { workedSec: workedSec, grossSec: grossSec, meetingExcluded: meetingExcluded };
}

/* Overtime is a line of its own (owner rule, 2026-12-12: "الوقت الإضافي ملهوش
   دعوة بالإجمالي، دا حاجة لوحدو").
   The Server types every Segment of a session `overtime` when that session runs
   on an overtime request (``TrackerSegmentType.Resolve``), and its
   ``overtimeMinutes`` stays 0 until the request is approved — which is why the
   minutes used to sit inside Worked with the Overtime card reading 0h 00m on a
   day off. ``official_overtime_sec`` is what the Official tab's own sessions
   say (active minutes of the overtime-typed sessions), so the Summary can move
   exactly that time and leave the approved figure alone. */
function segmentOvertimeSeconds(day) {
  const src = day || CURRENT_DATA;
  let ot = 0;
  (src.status_blocks || []).forEach(b => {
    const sec = Number(b && b.duration_sec)
      || (Number(b && b.end_ts) - Number(b && b.start_ts))
      || 0;
    if (sec > 0 && blockTypeOf(b) === 'overtime') ot += sec;
  });
  return ot;
}

function overtimeSplit(day) {
  const src = day || CURRENT_DATA;
  const approvedSec = durToSec(src.overtime_formatted)
    || Math.round((Number(src.overtime_hours) || 0) * 3600);
  const hasOfficial = src.official_overtime_sec !== undefined && src.official_overtime_sec !== null;
  const trackedSec = hasOfficial
    ? Math.max(0, Number(src.official_overtime_sec) || 0)
    : segmentOvertimeSeconds(src);
  const totalSec = Math.max(approvedSec, trackedSec);
  return { approvedSec: approvedSec, totalSec: totalSec, pendingSec: Math.max(0, totalSec - approvedSec) };
}

function dayNetSplit(day) {
  const src = day || CURRENT_DATA;
  const net = workedNetOfMeetings(src);
  const ot = overtimeSplit(src);
  // Meetings and overtime each stand on their own: both come off the
  // gross active time, so Worked Time never contains either of them.
  const otTotal = Math.max(ot.approvedSec, Math.min(ot.totalSec, net.grossSec));
  const movedSec = Math.max(0, otTotal - ot.approvedSec);
  const workedOut = Math.max(0, net.grossSec - net.meetingExcluded - otTotal);
  const meetingOut = displayedMeetingSeconds(src);
  return {
    workedSec: workedOut,
    overtimeSec: ot.approvedSec + movedSec,
    meetingSec: meetingOut,
    movedSec: movedSec
  };
}

function updateWorkedKpi() {
  const val = document.getElementById('kpi-val-worked');
  const chip = document.getElementById('date-display-hours');
  const otVal = document.getElementById('kpi-val-ot');
  const otSub = document.getElementById('kpi-sub-ot');
  const split = dayNetSplit(CURRENT_DATA);

  if (val) val.textContent = fmtDur(hmString(split.workedSec));
  if (chip) chip.textContent = fmtDur(hmString(split.workedSec));
  if (otVal) otVal.textContent = fmtDur(hmString(split.overtimeSec));
  if (otSub) {
    otSub.textContent = split.movedSec > 0 ? t('kpi.overtime.sub.pending') : t('kpi.overtime.sub');
  }
}

/* ---------------------------------------------------------------------
   Meetings: one source for the number and the picture
   ---------------------------------------------------------------------
   The Meetings card used to print the Server's *day total*
   (``meeting_formatted``) while the timeline below it was drawn from the
   Server's *segments*. A day whose meetings only existed as segments therefore
   read "Meetings 0h 00m" directly above a track full of meeting blocks. The
   card now takes its figure from the very segments the timeline draws, so the
   number can never contradict the picture; the Server total remains the
   fallback for a day that carries no segments at all.

   Break / Idle used to live beside it and is gone: this build records and
   uploads active work only, so there is no break or idle figure to print.
   --------------------------------------------------------------------- */
function segmentMeetingSeconds(day) {
  const src = day || CURRENT_DATA;
  let meeting = 0;
  (src.status_blocks || []).forEach(b => {
    const sec = Number(b && b.duration_sec)
      || (Number(b && b.end_ts) - Number(b && b.start_ts))
      || 0;
    if (sec <= 0) return;
    // Folded onto the meaning first: the Server calls it "worked", and an
    // unfolded type counted towards nothing at all.
    if (blockTypeOf(b) === 'meeting') meeting += sec;
  });
  return meeting;
}

/* Keep the day payload's meeting blocks when the Official timeline arrives.
   The Server's timeline only carries the meetings it already counted, so a
   pending auto-detected meeting (``counted: false`` in the day payload)
   vanished the moment /api/official replaced ``status_blocks`` and the
   Meetings card dropped back to 0h 00m. A meeting the timeline already paints
   is kept once; the day block's ``counted`` / ``claim_status`` markers are
   copied onto the matching official block so Worked Time still knows it is
   pending. */
function mergeMeetingBlocks(officialBlocks, dayBlocks) {
  const merged = (officialBlocks || []).slice();
  const officialMeetings = merged.filter(b => blockTypeOf(b) === 'meeting');
  (dayBlocks || []).forEach(b => {
    if (blockTypeOf(b) !== 'meeting') return;
    const s = Number(b && b.start_ts) || 0;
    const e = Number(b && b.end_ts) || 0;
    if (!(e > s)) return;
    const same = officialMeetings.find(o => {
      const os = Number(o && o.start_ts) || 0;
      const oe = Number(o && o.end_ts) || 0;
      return Math.min(e, oe) > Math.max(s, os);
    });
    if (same) {
      if (same.counted === undefined && b.counted !== undefined) same.counted = b.counted;
      if (!same.claim_status && b.claim_status) same.claim_status = b.claim_status;
      return;
    }
    merged.push(b);
  });
  merged.sort((a, b) => (Number(a && a.start_ts) || 0) - (Number(b && b.start_ts) || 0));
  return merged;
}

function applySegmentKpis() {
  const meetingVal = document.getElementById('kpi-val-meeting');
  const meetingSub = document.getElementById('kpi-sub-meeting');

  // A day can carry segments without any meeting in them; the Server's own
  // total still wins then, so a meeting held outside the tracked window is not
  // dropped from the card just because the timeline has no block for it.
  const meetingFromSegments = segmentMeetingSeconds() > 0;
  const meetingSec = displayedMeetingSeconds();

  if (meetingVal) meetingVal.textContent = fmtDur(hmString(meetingSec));
  if (meetingSub) {
    meetingSub.textContent = meetingFromSegments ? t('kpi.meeting.sub.timeline') : t('kpi.meeting.sub');
  }

  // Worked Time is written last: it is the card the meeting figure comes off
  // (see ``workedNetOfMeetings``), so it must see the day's meeting total.
  updateWorkedKpi();
}

/* =====================================================================
   Approvals: what the day is still waiting for, and what was decided
   =====================================================================
   The owner could not tell which day was pending and which was approved: a
   day off whose sessions wait for an overtime decision reads 0h 00m
   everywhere, with nothing on the page naming the request behind it. This
   card prints each request with its own data and its status, and the remote
   sessions the project lead has not reviewed yet (D56).
   ===================================================================== */
const OVERTIME_CATEGORY_KEYS = {
  overtimebeforeshift: 'pending.cat.before',
  overtimeaftershift: 'pending.cat.after',
  overtimedayoff: 'pending.cat.dayoff',
  overtimeholiday: 'pending.cat.holiday'
};
const APPROVAL_STATUS_KEYS = {
  pending: 'pending.status.pending',
  approved: 'pending.status.approved',
  rejected: 'pending.status.rejected',
  cancelled: 'pending.status.cancelled',
  withdrawn: 'pending.status.cancelled'
};

function projectNameById(projectId) {
  const id = Number(projectId);
  if (!isFinite(id)) return '';
  const official = (OFFICIAL_LAST && OFFICIAL_LAST.dashboard && OFFICIAL_LAST.dashboard.projects) || [];
  const hit = official.find(p => Number(p.projectId) === id);
  if (hit) return hit.projectName || '';
  const local = (CURRENT_DATA && CURRENT_DATA.projects) || [];
  const mine = local.find(p => Number(p.project_id) === id);
  return mine ? (mine.name || '') : '';
}

function approvalBadge(status) {
  const key = String(status || '').trim().toLowerCase();
  const cls = key === 'approved' ? 'badge-approved'
    : (key === 'rejected' ? 'badge-rejected' : 'badge-pending');
  const label = APPROVAL_STATUS_KEYS[key] ? t(APPROVAL_STATUS_KEYS[key]) : String(status || '');
  return '<span class="badge ' + cls + '">' + esc(label) + '</span>';
}

function approvalRows() {
  const rows = [];
  const requests = Array.isArray(OFFICIAL_OVERTIME_REQUESTS) ? OFFICIAL_OVERTIME_REQUESTS : [];
  requests.forEach(req => {
    const status = String((req && req.status) || '').trim();
    const pending = status.toLowerCase() === 'pending';
    const workDate = String((req && req.workDate) || '').slice(0, 10);
    // A decision belongs to its day; a pending one is shown whatever day is
    // open, because it is still holding time back.
    if (!pending && workDate !== ACTIVE_DATE) return;
    const category = OVERTIME_CATEGORY_KEYS[String((req && req.category) || '').toLowerCase()];
    const project = projectNameById(req && req.projectId);
    const filedAt = req && req.createdAtUtc ? new Date(req.createdAtUtc) : null;
    const filed = filedAt && !isNaN(filedAt.getTime()) ? fmtClock(filedAt) : '';
    const filedDay = filedAt && !isNaN(filedAt.getTime())
      ? filedAt.getFullYear() + '-' + pad2(filedAt.getMonth() + 1) + '-' + pad2(filedAt.getDate())
      : '';
    const meta = [];
    if (workDate) meta.push(fmtDateLong(workDate));
    // A request filed the evening before its work date would otherwise read as
    // if it had been filed on the day itself.
    if (filed) {
      const when = filedDay && filedDay !== workDate ? filed + ' · ' + fmtDateShort(filedDay) : filed;
      meta.push(t('pending.filed', { when: when }));
    }
    rows.push({
      pending: pending,
      at: Date.parse((req && req.createdAtUtc) || '') || 0,
      name: [category ? t(category) : t('pending.overtime'), project].filter(Boolean).join(' · '),
      meta: meta.join(' · '),
      status: status
    });
  });

  // Remote sessions the project lead has not reviewed: they count 0 until then.
  const sessions = (OFFICIAL_LAST && OFFICIAL_LAST.timeline && OFFICIAL_LAST.timeline.sessions) || [];
  sessions.forEach(session => {
    if (String((session && session.remoteApproval) || '').toLowerCase() !== 'pending') return;
    const minutes = (Number(session.activeMinutes) || 0) + (Number(session.idleMinutes) || 0);
    const project = projectNameById(session.projectId) || session.projectName || '';
    rows.push({
      pending: true,
      at: Date.parse((session && session.checkOutUtc) || '') || 0,
      name: [t('pending.remote'), project].filter(Boolean).join(' · '),
      meta: [fmtDur(hmString(minutes * 60)), fmtDateLong(ACTIVE_DATE)].filter(Boolean).join(' · '),
      status: 'pending'
    });
  });

  rows.sort((a, b) => (a.pending === b.pending ? b.at - a.at : (a.pending ? -1 : 1)));
  return rows;
}

function renderPendingApprovals() {
  const card = document.getElementById('pending-card');
  const list = document.getElementById('pending-list');
  const count = document.getElementById('pending-count');
  if (!card || !list) return;
  const rows = approvalRows();
  if (!rows.length) {
    card.style.display = 'none';
    list.innerHTML = '';
    return;
  }
  const waiting = rows.filter(row => row.pending).length;
  card.style.display = '';
  if (count) count.textContent = waiting ? t('card.pending.sub', { n: waiting }) : '';
  list.innerHTML = rows.map(row =>
    '<div class="pending-row">' +
      '<div class="pending-main">' +
        '<span class="pending-name" title="' + esc(row.name) + '">' + esc(row.name) + '</span>' +
        '<span class="pending-meta">' + esc(row.meta) + '</span>' +
      '</div>' +
      approvalBadge(row.status) +
    '</div>'
  ).join('');
}

function renderSelectedDay() {
  const picker = document.getElementById('date-picker-input');
  if (picker) picker.value = ACTIVE_DATE;

  const dropdown = document.getElementById('date-dropdown');
  if (dropdown) {
    if (![...dropdown.options].some(o => o.value === ACTIVE_DATE)) {
      const opt = document.createElement('option');
      opt.value = ACTIVE_DATE;
      opt.textContent = ACTIVE_DATE;
      dropdown.prepend(opt);
    }
    dropdown.value = ACTIVE_DATE;
  }

  const dateDisp = document.getElementById('date-display');
  if (dateDisp) dateDisp.textContent = fmtDateLong(ACTIVE_DATE);

  const hoursChip = document.getElementById('date-display-hours');
  if (hoursChip) hoursChip.textContent = fmtDur(CURRENT_DATA.worked_formatted);

  const setText = (id, value) => {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  };
  setText('kpi-val-worked', fmtDur(CURRENT_DATA.worked_formatted));
  setText('kpi-val-ot', fmtDur(CURRENT_DATA.overtime_formatted));
  setText('kpi-val-meeting', fmtDur(CURRENT_DATA.meeting_formatted));
  // Meetings are re-derived from the day's segments so the card always agrees
  // with the timeline printed right below it (and updates Worked Time).
  applySegmentKpis();

  const appsCount = document.getElementById('apps-active-count');
  if (appsCount) appsCount.textContent = t('card.apps.count', { n: countDistinctApps(CURRENT_DATA.app_usage) });

  renderHistory();
  renderApps();
  renderHourly();
  renderSessions();
  renderTimeline();
  renderProjects();
  renderPendingApprovals();
  updateEmptyDayBanner();
}

function selectDay(dateStr, opts) {
  if (!dateStr || dateStr === ACTIVE_DATE) {
    if (dateStr && opts && opts.notifySame) {
      toast(t('toast.switched', { date: fmtDateLong(dateStr) }));
    }
    return;
  }
  const previous = ACTIVE_DATE;
  PREVIOUS_DATE = previous;
  ACTIVE_DATE = dateStr;
  const known = Boolean(DAYS[dateStr]);
  CURRENT_DATA = DAYS[dateStr] || getEmptyDay(dateStr);

  withScrollAnchor(renderSelectedDay);
  // The comparison periods are anchored on the selected day's calendar week /
  // month, so stepping to another day must redraw them too.
  renderComparison();
  updateServerStatusBanner(Object.assign({}, ROOT_DATA, {
    is_final: CURRENT_DATA.isFinal !== undefined ? CURRENT_DATA.isFinal : ROOT_DATA.is_final,
    final_at_utc: CURRENT_DATA.finalAtUtc !== undefined ? CURRENT_DATA.finalAtUtc : ROOT_DATA.final_at_utc,
    result_version: CURRENT_DATA.resultVersion !== undefined ? CURRENT_DATA.resultVersion : ROOT_DATA.result_version
  }));

  // Always tell the user which day is on screen, with a one-click undo so an
  // accidental click on the trend strip can never look like lost data.
  const label = fmtDateLong(dateStr);
  const message = hasData(CURRENT_DATA)
    ? t('toast.switched', { date: label })
    : t('toast.noData', { date: label });
  toast(message, t('action.undo'), () => selectDay(previous), 'day');

  if (!known && (SERVER_PORT || location.port)) {
    LIVE_LOADING_DATE = dateStr;
    updateEmptyDayBanner();
    fetchLiveDashboardData(false);
  }

  // The Official tab is scoped to ACTIVE_DATE, so reload it for the new day.
  // Without this the tab kept showing the previous day's server figures.
  if (ACTIVE_VIEW === 'official') {
    fetchOfficialDashboardData(false);
  }
}

function onDateInputChange(val) { if (val) selectDay(val); }
function onDateDropdownChange(val) { if (val) selectDay(val); }

function stepDay(offset) {
  const cur = parseDay(ACTIVE_DATE);
  if (!cur) return;
  cur.setDate(cur.getDate() + offset);
  selectDay(localDateStr(cur));
}

function selectToday() { selectDay(serverToday()); }

/* =====================================================================
   11. Server status banner + finality badge
   ===================================================================== */
function updateServerStatusBanner(rootData) {
  const banner = document.getElementById('server-status-banner');
  const badge = document.getElementById('live-status-badge');
  const finalityBadge = document.getElementById('result-finality-badge');
  const status = (rootData && rootData.status) || 'ok';
  const errMsg = (rootData && rootData.error_message) || '';
  const fetchedAt = (rootData && rootData.fetched_at_utc) ? fmtDateTime(rootData.fetched_at_utc) : '';

  if (banner) {
    if (status === 'stale') {
      banner.className = 'banner banner-warn show';
      banner.textContent = t('status.staleBanner', {
        when: fetchedAt ? t('status.from', { when: fetchedAt }) : '',
        err: errMsg || t('status.serverUnavailable')
      });
    } else if (status === 'unavailable' || status === 'unauthenticated') {
      banner.className = 'banner banner-danger show';
      banner.textContent = t('status.downBanner', { err: errMsg || t('status.signIn') });
    } else {
      banner.className = 'banner';
      banner.textContent = '';
    }
  }

  if (badge) {
    badge.className = 'pill ' + (status === 'ok' ? 'pill-ok' : (status === 'stale' ? 'pill-warn' : 'pill-down'));
    if (status === 'ok') {
      badge.textContent = fetchedAt ? t('status.ok', { when: fetchedAt }) : t('status.okNoTime');
    } else if (status === 'stale') {
      badge.textContent = fetchedAt ? t('status.stale', { when: fetchedAt }) : t('status.staleNoTime');
    } else {
      badge.textContent = t('status.down');
    }
  }

  if (finalityBadge) {
    const isFinal = rootData && (rootData.is_final !== undefined ? rootData.is_final : null);
    const resultVersion = rootData && (rootData.result_version !== undefined ? rootData.result_version : null);
    const isStale = status === 'stale';
    const verLabel = (resultVersion !== null && resultVersion !== undefined) ? ' v' + resultVersion : '';

    if (status !== "ok" && status !== "stale") {
      finalityBadge.style.display = 'none';
    } else if (isStale) {
      if (isFinal !== null) {
        finalityBadge.className = 'pill pill-warn';
        finalityBadge.textContent = t('final.stale', { state: isFinal ? t('official.finalized') : t('final.live') }) + verLabel;
        finalityBadge.style.display = 'inline-flex';
        finalityBadge.title = t('final.titleStale');
      } else {
        finalityBadge.style.display = 'none';
      }
    } else if (isFinal === true) {
      finalityBadge.className = 'pill pill-ok';
      finalityBadge.textContent = t('final.final') + verLabel;
      finalityBadge.style.display = 'inline-flex';
      finalityBadge.title = rootData.final_at_utc
        ? t('official.finalizedAt', { when: fmtDateTime(rootData.final_at_utc) })
        : t('final.titleFinal');
    } else if (isFinal === false) {
      finalityBadge.className = 'pill pill-live';
      finalityBadge.textContent = t('final.live') + verLabel;
      finalityBadge.style.display = 'inline-flex';
      finalityBadge.title = t('final.titleLive');
    } else {
      finalityBadge.style.display = 'none';
    }
  }
}

/* =====================================================================
   12. Period comparison
   ===================================================================== */
/* A period's Worked tile follows the same rule as the day card: meetings are
   not worked time. The period payload carries no ``unclassified`` figure, so
   the meeting total is taken as it is, clamped to the worked total. */
function netWorkedSec(period) {
  // `*_sec` when the Server sends it (exact), else the formatted string it
  // always sends — a missing seconds field must not print 0h 00m.
  const workedSec = Math.round(Number(period && period.worked_sec) || 0)
    || durToSec(period && period.worked_formatted);
  // `periodTotalsFromDays` already sums per-day net worked seconds; only raw
  // Server period payloads still include meetings in `worked_sec`.
  if (period && period.is_net) return Math.max(0, workedSec);
  const meetingSec = Math.round(Number(period && period.meeting_sec) || 0)
    || durToSec(period && period.meeting_formatted);
  const excluded = Math.max(0, Math.min(meetingSec, workedSec));
  return Math.max(0, workedSec - excluded);
}

function netWorkedText(period) {
  return fmtDur(hmString(netWorkedSec(period)));
}

/* ---------------------------------------------------------------------
   Calendar periods (owner rule, 2026-12-15)
   ---------------------------------------------------------------------
   The Server's comparison uses trailing windows (the last 7 days, the last
   ~30 days). The owner wants calendar boundaries instead: a week runs Sunday
   → Saturday (Egypt), so the current week is compared with the previous
   Sunday → Saturday; a month runs from day 1 to its last day, compared with
   the whole previous month.

   The Server's per-day payload (``ROOT_DATA.days``, ~90 days) already carries
   every day's totals, so the periods are summed here for ``week`` and
   ``month``. ``year`` keeps the Server's figure because the payload does not
   reach back a whole year. */
function parseIsoDateLocal(str) {
  const m = String(str || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!m) return null;
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
}

function isoDateLocal(d) {
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
}

function addDaysLocal(d, days) {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + days);
}

function calendarPeriodRange(kind, anchorDate) {
  if (kind === 'week') {
    // getDay(): 0 = Sunday … 6 = Saturday
    const curStart = addDaysLocal(anchorDate, -anchorDate.getDay());
    const curEnd = addDaysLocal(curStart, 6);
    const prevStart = addDaysLocal(curStart, -7);
    const prevEnd = addDaysLocal(prevStart, 6);
    return { curStart, curEnd, prevStart, prevEnd };
  }
  if (kind === 'month') {
    const curStart = new Date(anchorDate.getFullYear(), anchorDate.getMonth(), 1);
    const curEnd = new Date(anchorDate.getFullYear(), anchorDate.getMonth() + 1, 0);
    const prevStart = new Date(anchorDate.getFullYear(), anchorDate.getMonth() - 1, 1);
    const prevEnd = new Date(anchorDate.getFullYear(), anchorDate.getMonth(), 0);
    return { curStart, curEnd, prevStart, prevEnd };
  }
  return null;
}

function periodTotalsFromDays(startDate, endDate) {
  const days = DAYS || ROOT_DATA.days || {};
  const startKey = isoDateLocal(startDate);
  const endKey = isoDateLocal(endDate);
  let workedSec = 0;
  let overtimeSec = 0;
  let meetingSec = 0;
  const appSecs = {};
  Object.keys(days).forEach(key => {
    if (key < startKey || key > endKey) return;
    const day = days[key] || {};
    const split = dayNetSplit(day);
    workedSec += split.workedSec;
    overtimeSec += split.overtimeSec;
    meetingSec += split.meetingSec;
    (Array.isArray(day.app_usage) ? day.app_usage : []).forEach(item => {
      const name = String((item && item.app_name) || '').trim();
      const sec = Number(item && item.active_seconds) || 0;
      if (name && sec > 0) appSecs[name] = (appSecs[name] || 0) + sec;
    });
  });
  let topApp = '';
  let topSec = 0;
  Object.keys(appSecs).forEach(name => {
    if (appSecs[name] > topSec) {
      topSec = appSecs[name];
      topApp = name;
    }
  });
  return {
    workedSec: workedSec,
    overtimeSec: overtimeSec,
    meetingSec: meetingSec,
    topApp: topApp,
    dict: {
      start: startKey,
      end: endKey,
      worked_sec: workedSec,
      worked_formatted: hmString(workedSec),
      overtime_sec: overtimeSec,
      overtime_formatted: hmString(overtimeSec),
      meeting_sec: meetingSec,
      meeting_formatted: hmString(meetingSec),
      is_net: true
    }
  };
}

function periodPercentDelta(curSec, prevSec) {
  if (!(prevSec > 0)) return null;
  return Math.round(((curSec - prevSec) / prevSec) * 1000) / 10;
}

function comparisonPeriod(kind) {
  const serverData = ROOT_DATA.comparison || {};
  if (kind !== 'week' && kind !== 'month') return serverData[kind] || null;
  if (!Object.keys(DAYS || ROOT_DATA.days || {}).length) return serverData[kind] || null;
  const anchor = parseIsoDateLocal(ACTIVE_DATE)
    || parseIsoDateLocal(serverToday())
    || new Date();
  const range = calendarPeriodRange(kind, anchor);
  if (!range) return serverData[kind] || null;
  const cur = periodTotalsFromDays(range.curStart, range.curEnd);
  const prev = periodTotalsFromDays(range.prevStart, range.prevEnd);
  return {
    current: cur.dict,
    previous: prev.dict,
    delta: {
      worked_pct: periodPercentDelta(cur.workedSec, prev.workedSec),
      overtime_pct: periodPercentDelta(cur.overtimeSec, prev.overtimeSec),
      meeting_pct: periodPercentDelta(cur.meetingSec, prev.meetingSec)
    },
    top_app: cur.topApp,
    previous_top_app: prev.topApp
  };
}

function formatDelta(value) {
  if (value === null || value === undefined) {
    return '<span class="delta-flat">—</span>';
  }
  const cls = value > 0 ? 'delta-up' : (value < 0 ? 'delta-down' : 'delta-flat');
  const sign = value > 0 ? '+' : '';
  return '<span class="' + cls + '">' + sign + esc(value) + '%</span>';
}

function setPeriod(kind) {
  ACTIVE_PERIOD = kind;
  document.querySelectorAll('[data-period]').forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute('data-period') === kind);
  });
  renderComparison();
}

function renderComparison() {
  const container = document.getElementById('comparison-container');
  const rangeEl = document.getElementById('cmp-range');
  if (!container) return;

  const period = comparisonPeriod(ACTIVE_PERIOD);
  if (!period) {
    if (rangeEl) rangeEl.textContent = '';
    container.innerHTML = '<div class="empty-note">' + esc(t('empty.comparison')) + '</div>';
    return;
  }

  const cur = period.current || {};
  const prev = period.previous || {};
  const delta = period.delta || {};
  if (rangeEl) {
    rangeEl.textContent = t('cmp.range', {
      start: localizeDateText(cur.start || ''),
      end: localizeDateText(cur.end || '')
    });
  }

  const curNetSec = netWorkedSec(cur);
  const prevNetSec = netWorkedSec(prev);
  const netWorkedDelta = prevNetSec > 0
    ? Math.round(((curNetSec - prevNetSec) / prevNetSec) * 1000) / 10
    : (curNetSec > 0 ? null : delta.worked_pct);

  const rows = [
    [t('metric.worked'), fmtDur(hmString(curNetSec)), fmtDur(hmString(prevNetSec)), netWorkedDelta],
    [t('metric.overtime'), cur.overtime_formatted, prev.overtime_formatted, delta.overtime_pct],
    [t('metric.meeting'), cur.meeting_formatted, prev.meeting_formatted, delta.meeting_pct]
  ];

  container.innerHTML =
    '<div class="cmp-grid">' +
      rows.map(r =>
        '<div class="cmp-tile">' +
          '<div class="cmp-label">' + esc(r[0]) + '</div>' +
          '<div class="cmp-value">' + esc(fmtDur(r[1] || '0h 00m')) + '</div>' +
          '<div class="cmp-foot"><span>' + esc(t('th.previous')) + ' ' + esc(fmtDur(r[2] || '0h 00m')) + '</span>' +
            formatDelta(r[3]) + '</div>' +
        '</div>'
      ).join('') +
    '</div>' +
    '<div class="cmp-note">' + esc(t('metric.topApp')) + ': ' + esc(period.top_app || '—') +
      ' · ' + esc(t('th.previous')) + ': ' + esc(period.previous_top_app || '—') + '</div>';
}

/* =====================================================================
   13. Official server dashboard
   ===================================================================== */
function localDateStr(d) {
  return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
}

function serverToday() {
  const st = ROOT_DATA && ROOT_DATA.server_today;
  if (typeof st === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(st)) return st;
  return localDateStr(new Date());
}

function formatOfficialMinutes(minutes) {
  const value = Number(minutes || 0);
  // Reuse the shared duration formatter so the Official tab localises and
  // isolates the units exactly like the rest of the dashboard ("2 س 35 د",
  // not "2س 35د" and never "2 د 35 س"). A fractional minute (40 seconds is
  // 0.67) goes through fmtShortDur so it reads as one minute, not zero.
  return fmtShortDur(value * 60, hoursToHM(value / 60));
}

function officialNum(value) {
  const n = Number(value);
  return isFinite(n) ? n : 0;
}

function officialPct(part, whole) {
  const w = officialNum(whole);
  if (w <= 0) return null;
  return Math.max(0, Math.min(100, (officialNum(part) / w) * 100));
}

function fmtPctValue(value) {
  if (value === null || value === undefined) return '\u2014';
  const n = Number(value);
  if (!isFinite(n)) return '\u2014';
  const rounded = Math.round(n * 10) / 10;
  return (rounded % 1 === 0 ? String(rounded) : rounded.toFixed(1)) + '%';
}

function pickNumber(obj, keys) {
  if (!obj) return null;
  for (let i = 0; i < keys.length; i += 1) {
    const raw = obj[keys[i]];
    if (raw === null || raw === undefined || raw === '') continue;
    const n = Number(raw);
    if (isFinite(n)) return n;
  }
  return null;
}

function pickText(obj, keys) {
  if (!obj) return '';
  for (let i = 0; i < keys.length; i += 1) {
    const raw = obj[keys[i]];
    if (typeof raw === 'string' && raw.trim()) return raw.trim();
  }
  return '';
}

function setText(id, value) {
  const el = document.getElementById(id);
  if (el) el.textContent = value;
}

function renderOfficialKpis(kpis) {
  const active = officialNum(kpis.activeMinutes);
  const shift = officialNum(kpis.shiftMinutes);
  const overtime = officialNum(kpis.overtimeMinutes);

  setText('official-active', formatOfficialMinutes(active));
  setText('official-shift', formatOfficialMinutes(shift));
  setText('official-overtime', formatOfficialMinutes(overtime));

  // The Active sub-line used to read "…% of tracked time", which only made
  // sense while idle was the other half of tracked time. Idle is gone, so the
  // card states the same fact against the shift instead.
  const covered = pickNumber(kpis, ['shiftCoveredPercent']);
  setText('official-active-sub', shift > 0
    ? t('official.ofShift', { pct: fmtPctValue(officialPct(active, shift)) })
    : '');
  setText('official-shift-sub', covered === null
    ? ''
    : t('official.covered', { pct: fmtPctValue(covered) }));
  setText('official-overtime-sub', t('official.overtimeSub'));
}

function renderOfficialComposition(kpis) {
  const bar = document.getElementById('official-comp-bar');
  const legend = document.getElementById('official-comp-legend');
  if (!bar || !legend) return;

  const active = officialNum(kpis.activeMinutes);
  const shift = officialNum(kpis.shiftMinutes);
  const meeting = officialNum(kpis.meetingMinutes);
  const base = Math.max(shift, active);

  if (base <= 0) {
    bar.innerHTML = '';
    bar.style.display = 'none';
    legend.innerHTML = '<div class="empty-note">' + esc(t('official.noComposition')) + '</div>';
    return;
  }
  bar.style.display = '';

  const activePct = (active / base) * 100;
  const uncovered = Math.max(0, base - active);

  let html = '';
  if (activePct > 0.2) {
    html += '<span class="shift-seg-active" style="width:' + activePct.toFixed(2) + '%"></span>';
  }
  bar.innerHTML = html;

  const parts = [
    '<span><i style="background:var(--work)"></i>' + esc(t('official.active')) +
      ' <b>' + esc(formatOfficialMinutes(active)) + '</b> \u00b7 <span dir="ltr">' + esc(fmtPctValue(activePct)) + '</span></span>',
    '<span><i style="background:var(--border)"></i>' + esc(t('official.shift')) +
      ' <b>' + esc(formatOfficialMinutes(base)) + '</b></span>'
  ];
  if (uncovered > 0) {
    parts.push('<span><i style="background:transparent;box-shadow:inset 0 0 0 1px var(--text-faint)"></i>' + esc(t('official.uncovered')) +
      ' <b>' + esc(formatOfficialMinutes(uncovered)) + '</b></span>');
  }
  if (meeting > 0) {
    parts.push('<span>' + esc(t('official.meetingNote', {
      meeting: formatOfficialMinutes(meeting)
    })) + '</span>');
  }
  legend.innerHTML = parts.join('');
}

function renderOfficialPills(json) {
  const box = document.getElementById('official-pills');
  if (!box) return;
  const dashboard = json.dashboard || {};
  const pills = [];

  if (json.isFinal === true) {
    pills.push('<span class="pill pill-ok">' + esc(json.finalAtUtc
      ? t('official.finalizedAt', { when: fmtDateTime(json.finalAtUtc) })
      : t('official.finalized')) + '</span>');
  } else if (json.isFinal === false) {
    pills.push('<span class="pill pill-live">' + esc(t('official.notFinal')) + '</span>');
  } else {
    pills.push('<span class="pill">' + esc(t('official.noFinality')) + '</span>');
  }

  if (json.resultVersion !== null && json.resultVersion !== undefined) {
    pills.push('<span class="pill">' + esc(t('official.version', { v: json.resultVersion })) + '</span>');
  }

  const employee = pickText(dashboard, ['employeeName']);
  if (employee) {
    const code = pickText(dashboard, ['employeeCode']);
    pills.push('<span class="pill">' + esc(code ? employee + ' \u00b7 ' + code : employee) + '</span>');
  }

  box.innerHTML = pills.join('');
  box.style.display = pills.length ? 'flex' : 'none';
}

function renderOfficialTrend(rows) {
  const container = document.getElementById('official-trend');
  const sub = document.getElementById('official-trend-sub');
  if (!container) return;
  container.innerHTML = '';

  const list = Array.isArray(rows) ? rows.filter(r => r && r.date) : [];
  if (!list.length) {
    container.classList.add('is-empty-state');
    container.innerHTML = '<div class="empty-note">' + esc(t('official.noTrend')) + '</div>';
    if (sub) sub.textContent = '';
    return;
  }
  container.classList.remove('is-empty-state');
  if (sub) sub.textContent = fmtDateShort(list[0].date) + ' \u2013 ' + fmtDateShort(list[list.length - 1].date);

  const max = Math.max(1, ...list.map(r => officialNum(r.active_minutes)));

  list.forEach(row => {
    const active = officialNum(row.active_minutes);
    const total = active;
    const isSelected = row.date === ACTIVE_DATE;

    const col = document.createElement('div');
    col.className = 'history-col official-col'
      + (isSelected ? ' active-day' : '')
      + (total <= 0 ? ' is-empty' : '');
    // The Server's strip is a day picker too: clicking a column opens that day
    // (selectDay refetches the Official payload, since this tab is scoped to
    // ACTIVE_DATE). Without this the Official tab looked read-only.
    col.setAttribute('role', 'button');
    col.setAttribute('tabindex', '0');
    col.title = t('tip.clickDay', { date: fmtDateLong(row.date) });

    const track = document.createElement('div');
    track.className = 'bar-track';

    const activeBar = document.createElement('div');
    activeBar.className = 'bar-fill';
    activeBar.style.height = (total <= 0 ? 6 : Math.max(3, (active / max) * 100)) + '%';
    track.appendChild(activeBar);

    const dt = parseDay(row.date);
    const label = document.createElement('div');
    label.className = 'day-label';
    label.textContent = dt ? WEEKDAYS[LANG][dt.getDay()] : '';
    const num = document.createElement('div');
    num.className = 'day-num';
    num.textContent = dt ? String(dt.getDate()) : '';

    col.appendChild(track);
    col.appendChild(label);
    col.appendChild(num);

    col.addEventListener('mouseenter', e => {
      showTooltip(e,
        '<strong>' + esc(fmtDateLong(row.date)) + '</strong><br>' +
        esc(t('official.active')) + ': ' + esc(formatOfficialMinutes(active))
      );
    });
    col.addEventListener('mouseleave', hideTooltip);

    const open = () => selectDay(row.date);
    col.addEventListener('click', open);
    col.addEventListener('keydown', ev => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); open(); }
    });
    container.appendChild(col);
  });
}

/* The official breakdown aggregates a browser into one row per executable,
   while the day payload (`app_usage`) is the same Server data split per tab.
   Joining the two lets the official card keep its total *and* name the surface:
   without it the card printed `chrome.exe` and nothing about what was open, even
   though the Server had already sent the tab labels. */
function contextSlicesByApp(appUsage) {
  const map = new Map();
  (appUsage || []).forEach(item => {
    const name = appBaseName(item);
    const context = String((item && item.context) || '').trim();
    if (!name || !context) return;
    const key = name.toLowerCase();
    if (!map.has(key)) map.set(key, []);
    map.get(key).push({ context: context, seconds: Number(item.active_seconds) || 0 });
  });
  map.forEach(list => list.sort((a, b) => b.seconds - a.seconds));
  return map;
}

function slicesForApp(map, name) {
  if (!map || !name) return [];
  const key = String(name).trim().toLowerCase();
  const bare = key.endsWith('.exe') ? key.slice(0, -4) : key + '.exe';
  return map.get(key) || map.get(bare) || [];
}

/* The Server's own per-tab lines on an `apps[]` row (2026-12-08, additive):
   `contexts: [{context, seconds, minutes, formatted, percent}]`, already sorted
   and already capped so they never add up to more than the row. `seconds` is
   the reference; a build that only sends `minutes` is converted once here. */
function rowContextLines(row) {
  const list = row && (row.contexts || row.tabs);
  if (!Array.isArray(list) || !list.length) return null;
  const lines = list.map(line => {
    const context = String((line && line.context) || '').trim();
    const seconds = Number(line && line.seconds);
    const minutes = Number(line && line.minutes);
    return {
      context: context,
      seconds: isFinite(seconds) && seconds > 0 ? seconds : (isFinite(minutes) ? minutes * 60 : 0)
    };
  }).filter(line => line.context && line.seconds > 0);
  return lines.length ? lines.sort((a, b) => b.seconds - a.seconds) : null;
}

/* Active minutes of the day's sessions the Server typed `overtime`.

   The Server resolves a Segment's type per session (``TrackerSegmentType``:
   `meeting` wins, then `overtime` when the session runs on an overtime request
   or more than half of it lies inside overtime the client recorded, else
   `remote`). A session is therefore overtime when every Segment it has says so;
   a mixed session is left alone — moving half a session is worse than leaving
   it, and the Server's own ``overtimeMinutes`` already covers what it approved.

   ``sessions[].activeMinutes`` is used, not the Segments' spans: a Segment is
   the foreground surface (it carries the idle grace), so summing spans would
   hand the Overtime card minutes the day never counted. */
function officialOvertimeSeconds(official) {
  const timeline = (official && official.timeline) || {};
  const sessions = Array.isArray(timeline.sessions) ? timeline.sessions : [];
  const segments = Array.isArray(timeline.segments) ? timeline.segments : [];
  if (!sessions.length || !segments.length) return 0;

  const typesBySession = new Map();
  segments.forEach(seg => {
    const id = String((seg && seg.attendanceId) === null || (seg && seg.attendanceId) === undefined ? '' : seg.attendanceId);
    if (!id) return;
    const type = String((seg && seg.type) || '').trim().toLowerCase();
    if (!typesBySession.has(id)) typesBySession.set(id, new Set());
    typesBySession.get(id).add(type);
  });

  let sec = 0;
  sessions.forEach(session => {
    const id = String((session && session.attendanceId) === null || (session && session.attendanceId) === undefined ? '' : session.attendanceId);
    const types = typesBySession.get(id);
    if (!types || types.size !== 1 || !types.has('overtime')) return;
    sec += Math.round((Number(session.activeMinutes) || 0) * 60);
  });
  return sec;
}

/* The flat `appContexts` list of the same official response, for a Server build
   that has it but not yet `apps[].contexts`: same snapshot, no second request. */
function officialContexts(dashboard) {
  const list = dashboard && dashboard.appContexts;
  if (!Array.isArray(list) || !list.length) return null;
  const map = new Map();
  list.forEach(item => {
    // `appContexts` names the executable `app` (the report vocabulary), while
    // `app_usage` names it `app_name` — accept both.
    const name = String((item && (item.app || item.app_name || item.application)) || '').trim();
    const context = String((item && item.context) || '').trim();
    if (!name || !context) return;
    const key = name.toLowerCase();
    if (!map.has(key)) map.set(key, []);
    map.get(key).push({ context: context, seconds: (Number(item.minutes) || 0) * 60 });
  });
  map.forEach(rows => rows.sort((a, b) => b.seconds - a.seconds));
  return map;
}

function renderOfficialBreakdown(containerId, subId, rows, nameKeys, emptyKey, color, limit, slicesByApp) {
  const container = document.getElementById(containerId);
  const sub = document.getElementById(subId);
  if (!container) return;

  const items = (Array.isArray(rows) ? rows : []).map(row => {
    const name = pickText(row, nameKeys) || t('official.unknownItem');
    return {
      name: name,
      minutes: pickNumber(row, ['minutes', 'activeMinutes', 'totalMinutes', 'workedMinutes', 'durationMinutes']),
      percent: pickNumber(row, ['percent', 'sharePercent', 'percentage']),
      // The row's own tabs win: they were computed with the row, so they can
      // never disagree with its total.
      slices: rowContextLines(row) || slicesForApp(slicesByApp, name)
    };
  }).filter(item => item.minutes !== null && item.minutes > 0)
    .sort((a, b) => b.minutes - a.minutes)
    .slice(0, limit || 8);

  if (sub) sub.textContent = items.length ? t('official.itemsCount', { n: items.length }) : '';

  if (!items.length) {
    container.innerHTML = '<div class="empty-note">' + esc(t(emptyKey)) + '</div>';
    return;
  }

  const max = Math.max.apply(null, items.map(item => item.minutes));
  const total = items.reduce((sum, item) => sum + item.minutes, 0);

  container.innerHTML = items.map(item => {
    const share = item.percent === null ? officialPct(item.minutes, total) : item.percent;
    const width = Math.max(2, (item.minutes / max) * 100);
    const slicesHtml = appSlicesHtml(item.slices);
    return '<div class="app-item">' +
      '<div class="app-header">' +
        '<span class="app-name" title="' + esc(item.name) + '">' + esc(item.name) + '</span>' +
        '<span class="app-meta">' + esc(formatOfficialMinutes(item.minutes)) +
          ' \u00b7 <span dir="ltr">' + esc(fmtPctValue(share)) + '</span></span>' +
      '</div>' +
      slicesHtml +
      '<div class="app-bar-bg"><div class="app-bar-fill" style="width:' + width.toFixed(1) +
        '%;background:' + safeColor(color, 'var(--accent)') + '"></div></div>' +
    '</div>';
  }).join('');
  wireAppSlices(container);
}

function pendingOfficialProjectsNote(json, sameDay) {
  const targetDate = String((json && json.date) || ACTIVE_DATE || '').slice(0, 10);
  const requests = Array.isArray(OFFICIAL_OVERTIME_REQUESTS) ? OFFICIAL_OVERTIME_REQUESTS : [];
  const pendingForDay = requests.filter(req => {
    const status = String((req && req.status) || '').trim().toLowerCase();
    const workDate = String((req && req.workDate) || '').slice(0, 10);
    return status === 'pending' && (!targetDate || workDate === targetDate);
  });
  if (!pendingForDay.length) return null;

  const seen = new Set();
  const names = [];
  const pushName = name => {
    const clean = String(name || '').trim();
    if (!clean) return;
    const key = clean.toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    names.push(clean);
  };
  pendingForDay.forEach(req => pushName(projectNameById(req && req.projectId)));
  if (!names.length && sameDay) {
    ((CURRENT_DATA && CURRENT_DATA.projects) || []).forEach(p => pushName(p && (p.name || p.projectName)));
  }
  if (names.length) {
    const sep = LANG === 'ar' ? '، ' : ', ';
    return t('official.projectsPendingNamed', { projects: names.join(sep) });
  }
  return t('official.projectsPending');
}

function renderOfficial(json) {
  const sourceLabel = document.getElementById('official-source-label');
  const dashboard = json.dashboard || {};
  const kpis = dashboard.kpis || {};

  renderOfficialKpis(kpis);
  renderOfficialComposition(kpis);
  renderOfficialPills(json);
  renderOfficialTrend(json.trend || []);
  // Only join the tab labels when both sources describe the same day.
  const sameDay = !json.date || !CURRENT_DATA.date_str || json.date === CURRENT_DATA.date_str;
  // Preference: the row's own `contexts` (read inside the renderer), then the
  // response's flat `appContexts`, then the day payload's `app_usage` — the
  // last one is a different snapshot, so it is the fallback, not the source.
  const officialSlices = sameDay
    ? (officialContexts(dashboard) || contextSlicesByApp(CURRENT_DATA.app_usage))
    : null;
  renderOfficialBreakdown(
    'official-apps', 'official-apps-sub', dashboard.apps,
    ['app', 'appName', 'name', 'processName', 'title'], 'official.appsEmpty', 'var(--accent)', 8,
    officialSlices
  );
  renderOfficialBreakdown(
    'official-projects', 'official-projects-sub', dashboard.projects,
    ['project', 'projectName', 'name', 'title'], 'official.projectsEmpty', 'var(--project)', 8
  );
  const officialProjectsEl = document.getElementById('official-projects');
  if (officialProjectsEl) {
    const emptyNote = officialProjectsEl.querySelector('.empty-note');
    if (emptyNote) {
      const pendingNote = pendingOfficialProjectsNote(json, sameDay);
      if (pendingNote) emptyNote.textContent = pendingNote;
    }
  }

  if (sourceLabel) {
    sourceLabel.textContent = t('official.lastRefresh', { when: fmtDateTime(json.refreshedAtUtc) });
  }
}

function showOfficialSkeleton(on) {
  const skel = document.getElementById('official-skeleton');
  const content = document.getElementById('official-content');
  if (skel) skel.style.display = on ? 'block' : 'none';
  if (content) content.setAttribute('aria-busy', on ? 'true' : 'false');
}

function showOfficialError(message) {
  const state = document.getElementById('official-state');
  const content = document.getElementById('official-content');
  OFFICIAL_ERROR = message;
  showOfficialSkeleton(false);
  if (state) {
    state.style.display = 'block';
    state.textContent = t('official.failed', { msg: message });
  }
  if (content) {
    content.classList.remove('is-refreshing');
    content.style.display = 'none';
  }
}

async function fetchOfficialDashboardData(showLoading) {
  const seq = ++OFFICIAL_FETCH_SEQ;
  const requestedDate = ACTIVE_DATE;
  const state = document.getElementById('official-state');
  const content = document.getElementById('official-content');
  const refresh = document.getElementById('official-refresh-btn');
  if (showLoading && state) {
    state.style.display = 'none';
    state.textContent = '';
  }
  // A background refresh (date change, auto-poll) keeps the current figures on
  // screen until the new ones arrive, so stepping through days does not flash.
  // Only a cold open falls back to the skeleton.
  if (showLoading) showOfficialSkeleton(true);
  if (showLoading && content) content.style.display = 'none';
  if (!showLoading && content) content.classList.add('is-refreshing');
  if (refresh) {
    refresh.disabled = true;
    refresh.textContent = t('official.refreshing');
  }

  try {
    const host = location.hostname || '127.0.0.1';
    const proto = location.protocol.indexOf('http') === 0 ? location.protocol : 'http:';
    const port = SERVER_PORT || location.port;
    let storedToken = '';
    try { storedToken = sessionStorage.getItem('tt_dash_token') || ''; } catch (e) {}
    const token = SERVER_TOKEN || storedToken || (new URLSearchParams(location.search).get('token')) || '';
    const resp = await fetch(
      proto + '//' + host + ':' + port + '/api/official?date=' + encodeURIComponent(ACTIVE_DATE),
      { headers: { 'Authorization': 'Bearer ' + token } }
    );
    const rawText = await resp.text();
    let json = null;
    try { json = rawText ? JSON.parse(rawText) : null; } catch (e) {}
    if (seq !== OFFICIAL_FETCH_SEQ) return;  // a newer request already won
    if (!resp.ok || !json || !json.success) {
      throw new Error((json && json.message) || ('Server HTTP ' + resp.status));
    }
    OFFICIAL_LAST = json;
    OFFICIAL_DATE = requestedDate;
    OFFICIAL_ERROR = null;
    OFFICIAL_RESULT_VERSION = json.resultVersion;
    OFFICIAL_OVERTIME_REQUESTS = Array.isArray(json.overtime_requests) ? json.overtime_requests : [];
    renderOfficial(json);

    if (Array.isArray(json.status_blocks) && json.status_blocks.length > 0) {
      CURRENT_DATA.status_blocks = mergeMeetingBlocks(json.status_blocks, CURRENT_DATA.status_blocks);
      CURRENT_DATA.app_blocks = json.app_blocks || [];
      if (json.timeline_window) CURRENT_DATA.timeline_window = json.timeline_window;
      renderTimeline();
    }
    // Overtime is the Server's call, not the page's: the day payload only
    // carries the *approved* figure, so the sessions the Server typed
    // `overtime` are read from the Official timeline. Refreshing the cards
    // here covers both a day with segments and one without.
    CURRENT_DATA.official_overtime_sec = officialOvertimeSeconds(json);
    // The KPI cards read the same segments the timeline draws, so they have to
    // be refreshed the moment a richer set of segments arrives.
    applySegmentKpis();
    renderHistory();
    renderComparison();
    renderPendingApprovals();

    if (state) state.style.display = 'none';
    showOfficialSkeleton(false);
    if (content) {
      content.classList.remove('is-refreshing');
      content.style.display = 'block';
    }
  } catch (err) {
    if (seq !== OFFICIAL_FETCH_SEQ) return;
    // Never leave a payload on screen that belongs to another day.
    OFFICIAL_LAST = null;
    OFFICIAL_DATE = null;
    showOfficialError(err.message);
  } finally {
    if (seq === OFFICIAL_FETCH_SEQ && refresh) {
      refresh.disabled = false;
      refresh.textContent = t('official.refresh');
    }
  }
}

/* =====================================================================
   14. Live dashboard sync
   ===================================================================== */
async function fetchLiveDashboardData(userTriggered) {
  if (LIVE_FETCH_IN_FLIGHT && !userTriggered) return;
  const btn = document.getElementById('live-refresh-btn');
  const badge = document.getElementById('live-status-badge');
  const port = SERVER_PORT || location.port;
  let storedToken = '';
  try { storedToken = sessionStorage.getItem('tt_dash_token') || ''; } catch (e) {}
  const token = SERVER_TOKEN || storedToken || (new URLSearchParams(location.search).get('token')) || '';
  if (!port || !token) {
    LIVE_LOADING_DATE = null;
    if (badge) {
      badge.textContent = t('status.syncUnavailable');
      badge.style.color = '#f59e0b';
    }
    return;
  }
  LIVE_FETCH_IN_FLIGHT = true;
  if (btn) btn.disabled = true;
  const label = btn ? btn.querySelector('[data-i18n="action.refresh"]') : null;
  if (label) label.textContent = t('action.syncing');
  let lastStatus = 0;
  try {
    const host = location.hostname || '127.0.0.1';
    const proto = location.protocol.indexOf('http') === 0 ? location.protocol : 'http:';
    const refreshParam = userTriggered ? '&refresh=1' : '';
    const url = proto + '//' + host + ':' + port + '/api/data?date=' + encodeURIComponent(ACTIVE_DATE) + refreshParam;
    const resp = await fetch(url, { headers: { 'Authorization': 'Bearer ' + token } });
    lastStatus = resp.status;
    const rawText = await resp.text();
    let json = null;
    try { json = rawText ? JSON.parse(rawText) : null; } catch (e) {}
    if (json && json.data) {
      const freshRoot = json.data;
      Object.assign(ROOT_DATA, freshRoot);
      DAYS = freshRoot.days || {};
      if (DAYS[ACTIVE_DATE]) {
        CURRENT_DATA = DAYS[ACTIVE_DATE];
      } else if (ACTIVE_DATE === freshRoot.selected_date) {
        CURRENT_DATA = freshRoot;
      } else {
        CURRENT_DATA = getEmptyDay(ACTIVE_DATE);
      }
      initDateControls();
      withScrollAnchor(renderSelectedDay);
      renderComparison();
      updateServerStatusBanner(freshRoot);
      if (userTriggered && ACTIVE_VIEW === 'official') {
        fetchOfficialDashboardData(false);
      }
    } else if (!resp.ok) {
      throw new Error((json && (json.message || json.error)) || ('HTTP ' + resp.status));
    }
  } catch (err) {
    console.warn('Live sync error:', err);
    if (badge) {
      badge.textContent = lastStatus === 401 ? t('status.sessionExpired') : t('status.down');
      badge.style.color = '#f87171';
    }
  } finally {
    LIVE_FETCH_IN_FLIGHT = false;
    LIVE_LOADING_DATE = null;
    updateEmptyDayBanner();
    if (btn) btn.disabled = false;
    if (label) label.textContent = t('action.refresh');
  }
}

/* =====================================================================
   15. Wiring
   ===================================================================== */
function bindInlineHandlers() {
  document.querySelectorAll('[data-step]').forEach(btn => {
    btn.addEventListener('click', () => stepDay(Number(btn.dataset.step)));
  });
  const picker = document.getElementById('date-picker-input');
  if (picker) picker.addEventListener('change', () => onDateInputChange(picker.value));
  const dropdown = document.getElementById('date-dropdown');
  if (dropdown) dropdown.addEventListener('change', () => onDateDropdownChange(dropdown.value));
  const todayBtn = document.getElementById('today-btn');
  if (todayBtn) todayBtn.addEventListener('click', () => selectToday());
  const refresh = document.getElementById('live-refresh-btn');
  if (refresh) refresh.addEventListener('click', () => fetchLiveDashboardData(true));
  const officialRefresh = document.getElementById('official-refresh-btn');
  if (officialRefresh) officialRefresh.addEventListener('click', () => fetchOfficialDashboardData(true));
  // Print / Save as PDF: a quick printable snapshot of whatever view is open.
  // Collapse-only sections are forced open by the @media print rules.
  const printBtn = document.getElementById('print-btn');
  if (printBtn) printBtn.addEventListener('click', () => window.print());
  document.querySelectorAll('[data-view]').forEach(btn => {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
    // A role="tab" list is expected to be arrow-navigable.
    btn.addEventListener('keydown', ev => {
      const order = ['summary', 'timeline', 'official'];
      let idx = order.indexOf(btn.dataset.view);
      if (idx < 0) return;
      if (ev.key === 'ArrowRight' || ev.key === 'ArrowDown') idx = (idx + 1) % order.length;
      else if (ev.key === 'ArrowLeft' || ev.key === 'ArrowUp') idx = (idx - 1 + order.length) % order.length;
      else if (ev.key === 'Home') idx = 0;
      else if (ev.key === 'End') idx = order.length - 1;
      else return;
      ev.preventDefault();
      switchView(order[idx]);
      const next = document.getElementById('tab-' + order[idx] + '-btn');
      if (next) next.focus();
    });
  });
  document.querySelectorAll('[data-period]').forEach(btn => {
    btn.addEventListener('click', () => setPeriod(btn.dataset.period));
  });
  document.querySelectorAll('[data-filter]').forEach(btn => {
    btn.addEventListener('click', () => setLogFilter(btn.dataset.filter));
  });
  document.querySelectorAll('[data-lang-btn]').forEach(btn => {
    btn.addEventListener('click', () => setLang(btn.getAttribute('data-lang-btn')));
  });
  document.querySelectorAll('[data-theme-btn]').forEach(btn => {
    btn.addEventListener('click', () => setTheme(btn.getAttribute('data-theme-btn')));
  });
  const logToggle = document.getElementById('log-toggle');
  const logBody = document.getElementById('log-body');
  if (logToggle && logBody) {
    logToggle.addEventListener('click', () => {
      const open = logToggle.getAttribute('aria-expanded') === 'true';
      logToggle.setAttribute('aria-expanded', open ? 'false' : 'true');
      logBody.style.display = open ? 'none' : 'block';
    });
  }
}

if (SERVER_PORT || location.port) {
  setInterval(() => {
    if (!document.hidden) {
      fetchLiveDashboardData(false);
      if (ACTIVE_VIEW === 'official') fetchOfficialDashboardData(false);
    }
  }, 60000);
}

window.addEventListener('scroll', hideTooltip, { passive: true });
document.addEventListener('click', hideTooltip, true);

applyStaticI18n();
syncThemeButtons();
bindInlineHandlers();
initDateControls();
renderSelectedDay();
renderComparison();
updateServerStatusBanner(ROOT_DATA);
</script>
</body>
</html>
"""
