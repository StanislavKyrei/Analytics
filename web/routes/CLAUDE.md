# web/routes — one router per admin section, thin routes over `core`

## Contracts
- Plain `def`, logic in `core`, the route commits (root Cross-cutting invariants 2). Paid work runs synchronously in the request; the LLM only via `LlmDep`, never `call_llm` or the SDK directly.
- Paid action: `estimate_cost` (`core/llm_gateway/stats.py`) in the page context, a `.paid` button with the price and `hx-confirm`. `BudgetExceeded`, `PeakHoursDeferred`, `LLMError` → `session.rollback()` and 400 with the text (`docs/architecture/llm-gateway.md`).
- Trial run with a model: `model_choices(session, purpose)` in the context (`<select name="model_id">`), `model_id: int | None = Form(None)`, `trial_llm` in the route, `Модель: label (model_name)` and the price in the result. The estimate is for the routed model, not redone on select change.
- HTMX (`HX-Request`): a `_*.html` partial, success → `HX-Redirect`; a plain form → `RedirectResponse(303)` or the full page. `base.html` swaps only 2xx/3xx and 400. Form error → `rollback`, 400 (`p.status.fail`); unknown id in the path → 404.
- Channel transitions (`/channels/{id}/pause|resume|archive|unarchive|subscription/retry`, `_transition`): core function, HTMX → row `_channel_row.html` (`_list_item`), form → 303 `_safe_next`; invalid → `rollback`, 400 row / list page.
- Lists, pages and partials alike: `page: Annotated[int, Query(ge=1, le=10_000)]` (`page=0`, `10**20` → 422, not 500); 50 rows (`PAGE_SIZE`, `DEFAULT_PAGE_SIZE` in `core/forecasts.py`).
- Mutating requests pass the `Origin`/`Host` check (`docs/architecture/admin-security.md`); a secret never goes to a template.

## Traps
- A new menu path → also `IMPLEMENTED` in `pages.py`, else the stub covers it.
- `/questions/{question_id:int}`: register new literal `/questions/...` paths above it.
- `parse_prices`, `parse_peak_hours`, `PRICE_FIELDS`, `fmt_num` of `settings.py` are used by `llm.py`.
- `_roles` (`channels.py`) reads `roles` from `Setting`, bypassing `get_setting` (known violation).
- `account_views` (`dev.py`) puts a label, not a code, into `status`; `_dev_accounts.html` derives the code from flags — change both.

## Tests
`tests/test_web_<section>.py`. A paid route: a budget-refusal test (400, rollback, nothing saved). A 400 test commits its setup (`db.commit()`) first, else the route's rollback drops it. A new page → the smoke test in `tests/test_web_ui.py`.
