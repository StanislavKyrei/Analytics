# core/llm_gateway — единственная точка вызова DeepSeek: бюджет, повторы, цена, учёт расхода

## Точки входа
- `core/llm_gateway/client.py`: `call_llm(session, *, purpose, priority, system, user, ...)` → `LLMResult`; `get_client` лениво создаёт клиент `openai.OpenAI` (ключ из настроек, `max_retries=0`); `parse_usage` разбирает токены ответа.
- `core/llm_gateway/errors.py`: иерархия исключений, все — подклассы `LLMError`. Что делает каждый вызывающий — в `docs/ARCHITECTURE.md`, раздел «Шлюз LLM» (там же параметры, бюджет, `purpose`).
- `core/llm_gateway/pricing.py`: чистые `is_peak`, `call_cost`, `check_budget`, `month_start` (без базы).
- `core/llm_gateway/split.py`: `split_on_reject` — делит пачку пополам при `LLMRejected`.
- `core/llm_gateway/stats.py`: чтение `llm_usage` (`month_spent`, `spent_by_purpose`, `avg_cost_per_item`, `cache_share`, `version_stats`) и `estimate_cost` для оценки в админке.
- `core/llm_gateway/ping.py`: `python -m core.llm_gateway.ping` — ручная проверка ключа, один платный вызов. Не запускать автоматически и не из тестов.

## Инварианты
- `openai` импортируется только в `client.py`; остальной код зовёт `call_llm` (корневой `CLAUDE.md`, правило 1).
- Шлюз сам пишет `llm_usage` и делает `session.commit()` — коммитится и всё, что вызывающий уже добавил в сессию. Поэтому LLM вызывают до своих изменений в базе.
- Режим размышления у модели по умолчанию включён (так сказано в докстринге `call_llm`), поэтому `extra_body={"thinking": ...}` передаётся всегда: `disabled`, а `enabled` — только при `thinking=True`.
- Модель одна — `DEFAULT_MODEL`; она же пишется в `llm_usage.model` и `LLMResult.model`.
- Повторы — только для `RETRYABLE` (сеть и таймаут, 429, 5xx) с паузами `RETRY_PAUSES` (2 и 5 с, всего 3 попытки). Остальные 4xx — `LLMRejected`, 401/403 — `LLMAuthError`, без повторов.
- Повторы не пишут строк: в `llm_usage` попадает только итог. Пауза блокирующая (`sleep`), воркер на это время стоит.
- Платный, но негодный ответ (пусто, не JSON, не объект) записывается (`ok=false`, настоящие токены и цена) и только потом поднимается `LLMBadResponse`. Шлюз его не повторяет — повторяют вызывающие.
- `max_tokens` передаётся всегда: параметр `call_llm(max_tokens=...)`, иначе `MAX_TOKENS[base_purpose(purpose)]`, иначе `DEFAULT_MAX_TOKENS` (8000). Ответ с `finish_reason == "length"` записывается как `ok=false`, `error="truncated by max_tokens"` (цена настоящая) и поднимается как `LLMBadResponse` «ответ обрезан по max_tokens», даже если обрезок похож на валидный JSON. Новый `purpose` без записи в `MAX_TOKENS` получает 8000: большой ответ упрётся в лимит.
- Бюджет проверяется до вызова и раньше пика; при `BudgetExceeded`/`PeakHoursDeferred` ничего не вызывается и не пишется.

## Допустимый перерасход
- Проверка бюджета неатомарна: `check_budget` читает траты до вызова, `llm_usage` пишется после ответа. Одновременные вызывающие видят один остаток. Замок на весь вызов LLM держал бы веб и воркер, поэтому его нет — не «чинить».
- Перерасход не больше числа одновременных вызывающих (воркер + открытые запросы админки) × цена одного вызова; цена ограничена `max_tokens` (плюс вход, в пик — `peak_multiplier`).
- Таймауты и сбои пишутся с `cost 0`, хотя провайдер мог их посчитать: `month_spent` занижает такие траты.
- Страховка — жёсткий лимит расходов в кабинете DeepSeek. Подробнее — `docs/ARCHITECTURE.md`, «Шлюз LLM».

## Ловушки
- JSON-режим (`json_mode=True`, по умолчанию) требует слово «JSON» в тексте промпта; шлюз это не проверяет. Все текущие инструкции (`USER_INSTRUCTION` в `core/extraction/build.py`, `core/metrics/only.py`) это слово содержат; новый промпт без него может быть отклонён API.
- Для `LLMAuthError` текст ответа API не пишется ни в лог, ни в `llm_usage`: в нём может быть кусок ключа. Не «улучшать» это.
- `input_tokens` в `llm_usage` — вход без попаданий в кеш; кеш считается отдельно по цене `input_cached`. Токены размышления только в `usage` и в предупреждении лога, в цену отдельно не входят.
- Нет `DEEPSEEK_API_KEY` — `LLMError` без записи в `llm_usage`; ключ клиент читает один раз и кеширует в `_client`.
- `split_on_reject`: удачная часть сразу уходит в `on_result` (вызывающий сохраняет и коммитит); другие исключения летят наружу, обработанное не теряется.
- `*_trial` в `stats.py` считаются по рабочему `purpose` (`base_purpose`); без истории `estimate_cost` берёт запасные `FALLBACK_COST_*`.

## Как проверить
- Тесты: `tests/test_llm_client.py`, `tests/test_llm_ping.py`, `tests/test_llm_pricing.py`, `tests/test_llm_split.py`, `tests/test_llm_stats.py`. Команды — в корневом `CLAUDE.md`, «Команды».
- В тестах настоящий DeepSeek не зовётся: в `call_llm` передают фейковый `client`. Образец — `FakeClient` и `make_response` в `tests/test_llm_client.py`: клиент с `chat.completions.create(**kwargs)` отдаёт по очереди ответы или исключения и копит `calls`. Вместе с ним передают `now=` (пик или нет) и `sleep=lambda s: None`, чтобы паузы не ждали.
- Без `client` вызов уйдёт в `get_client()` — на настоящий API. Фикстуры базы — `tests/CLAUDE.md`.
- `ping` в тестах — только с фейковым `client` (`tests/test_llm_ping.py`); настоящий запуск — только руками.

## Связи
- `docs/ARCHITECTURE.md`, «Шлюз LLM» — исключения и реакции, бюджет, `purpose`, `estimate_cost`.
- Ключи `settings` (`monthly_limit_usd`, `reserve_usd`, `peak_hours_utc`, `llm_prices`) читает `core/db/settings.py`; пишет их `web/routes/settings.py`.
- Вызывающие: `core/extraction/`, `core/metrics/`, `core/digest/`, `core/profile/`, `core/drafts.py`, `web/routes/`.
