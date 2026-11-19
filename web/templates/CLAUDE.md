# web/templates — Jinja2 pages, `_*.html` HTMX partials, `_ui.html` macros

## Contracts
- Only `web.templating.templates`. Every template, partials too, imports `_ui.html` as `ui` (macros see globals, filters, not `request`); markup via macros; `<h1>` only in `page_header`.
- Look via `web/static/style.css` classes and tokens only, no `style="`. New status → `STATUS_TONES`.
- No JS needed: `app.js` is convenience only, no requests; chart scripts wait for `DOMContentLoaded`. Local JS only; never read `*.min.js`.
- htmx asks `hx-confirm` only before its own request: a plain form (no `hx-post`) adds `onsubmit` (`_channel_actions.html`).
- Chart `option`: data via `tojson`, theme colours `"var(--accent)"`; DB text in `formatter` via `echarts.format.encodeHTML(String(...))`.

## Traps
Tests rely on (change together):
- no extra classes on `article.post`, `tr.active-row`, `p.status.fail`, `td.num`, `th.num`; bare `<tr>` (`_channel_row.html`), `<td>` (`metric.html`, `_metric_runs.html`), `<section id="sec-…">`, `Добавить` (`_channel_review.html`);
- HTMX target ids; digest page `href="/digests/` only in past digests; no `hx-confirm` on always-shown `/dev` parts; paid prices as plain text.

`draft.html`: `status_label` shadows the global; pass it to `ui.status_badge`. Tests: `tests/test_web_ui.py`.
