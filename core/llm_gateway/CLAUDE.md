# core/llm_gateway — единственная точка вызова LLM (OpenAI-совместимые API, по умолчанию DeepSeek): выбор модели, бюджет, повторы, цена, учёт расхода

## Точки входа
- `core/llm_gateway/client.py`: `call_llm(session, *, purpose, priority, system, user, ..., model_id=None)` → `LLMResult` (`model` — имя модели, `model_id`); `get_client(model, settings, session)` лениво создаёт клиент `openai.OpenAI` провайдера модели (ключ — `registry.provider_api_key`, `max_retries=0`), кеш `_clients` по (`provider_id`, `provider_updated_at`); `parse_usage` разбирает токены ответа; `_strip_fence` снимает обёртку ```` ```json ````.
- `core/llm_gateway/errors.py`: иерархия исключений, все — подклассы `LLMError`. Что делает каждый вызывающий — в `docs/ARCHITECTURE.md`, раздел «Шлюз LLM» (там же параметры, бюджет, `purpose`).
- `core/llm_gateway/pricing.py`: чистые `is_peak`, `call_cost`, `check_budget`, `month_start` (без базы).
- `core/llm_gateway/split.py`: `split_on_reject` — делит пачку пополам при `LLMRejected`.
- `core/llm_gateway/stats.py`: чтение `llm_usage` (`month_spent`, `spent_by_purpose`, `avg_cost_per_item`, `cache_share`, `version_stats`, `model_stats`) и `estimate_cost` для оценки в админке; `avg_cost_per_item`, `cache_share`, `estimate_cost` принимают `model_id` (без него `estimate_cost` берёт модель задачи по `registry.routed_model_id`).
- `core/llm_gateway/registry.py`: провайдеры и модели LLM в базе, без `openai` и сети. Чтение: `llm_routes`, `route_key`, `routed_model_id`, `resolve_model` (→ `ResolvedModel`), `provider_api_key`, `model_ready`, `provider_secrets`. Изменение: `validate_base_url`, `create/update/delete_provider`, `set_provider_key/enabled/check`, `create/update/delete_model`, `set_model_enabled`, `save_routes`. Ошибки ввода и запретов — `LLMSetupError` (русский текст), ошибки выбора модели при вызове — `LLMError`.
- `core/llm_gateway/purposes.py`: `base_purpose` (`*_trial` → рабочий `purpose`) без импортов; его используют `registry.py` и `stats.py` (`stats` позже импортирует `registry`, поэтому `registry` не импортирует `stats`).
- `core/llm_gateway/ping.py`: `python -m core.llm_gateway.ping [--model ID]` — ручная проверка ключа, один платный вызов. Без `--model` — модель `default` (`purpose="ping"`); неизвестный или выключенный номер — сообщение в stderr и код 1, без вызова. Печатает «Модель: label (model_name), провайдер X». Не запускать автоматически и не из тестов.

## Инварианты
- `openai` импортируется только в `client.py`; остальной код зовёт `call_llm` (корневой `CLAUDE.md`, правило 1).
- Шлюз сам пишет `llm_usage` и делает `session.commit()` — коммитится и всё, что вызывающий уже добавил в сессию. Поэтому LLM вызывают до своих изменений в базе.
- Режим размышления у DeepSeek по умолчанию включён, поэтому у провайдера `kind == "deepseek"` `extra_body={"thinking": ...}` передаётся всегда: `disabled`, а `enabled` — только при `thinking=True`. У `openai_compat` `extra_body` нет вовсе.
- Модель — по маршруту: явный `model_id`, иначе `llm_routes[route_key(purpose)]`, иначе `default` (`registry.resolve_model`); выключенная модель или провайдер — `LLMError`, без вызова и без записи в `llm_usage`, переключения на другую модель нет. Цены, часы пик, `json_mode`, `max_output_tokens` берутся у модели; бюджет общий. В `llm_usage.model`/`model_id` и `LLMResult.model`/`model_id` — имя и номер выбранной модели.
- Порядок в `call_llm`: `resolve_model` → пик по часам модели → `check_budget` → клиент → вызов. С переданным `client=` ключ провайдера не читается и не проверяется (включённость модели и провайдера — проверяется).
- JSON-режим: `response_format` уходит, только если вызывающий просит JSON (`json_mode=True`) и у модели `json_mode`. Ответ при `json_mode=True` разбирается после снятия обёртки ```` ```json … ``` ````; невалидный — `LLMBadResponse`. `LLMResult.text` — исходный текст.
- Кеш входа в `parse_usage`: `prompt_tokens_details.prompt_cache_hit_tokens`, затем `usage.prompt_cache_hit_tokens`, затем `prompt_tokens_details.cached_tokens` (OpenAI).
- Тексты `LLMAuthError`/`LLMRejected` содержат имя провайдера: `Ключ провайдера «X» не принят (HTTP 401)`, `Запрос отклонён провайдером «X» (HTTP …): …`.
- Повторы — только для `RETRYABLE` (сеть и таймаут, 429, 5xx) с паузами `RETRY_PAUSES` (2 и 5 с, всего 3 попытки). Остальные 4xx — `LLMRejected`, 401/403 — `LLMAuthError`, без повторов.
- Повторы не пишут строк: в `llm_usage` попадает только итог. Пауза блокирующая (`sleep`), воркер на это время стоит.
- Платный, но негодный ответ (пусто, не JSON, не объект) записывается (`ok=false`, настоящие токены и цена) и только потом поднимается `LLMBadResponse`. Шлюз его не повторяет — повторяют вызывающие.
- `max_tokens` передаётся всегда: параметр `call_llm(max_tokens=...)`, иначе `MAX_TOKENS[base_purpose(purpose)]`, иначе `DEFAULT_MAX_TOKENS` (8000); затем `min(..., max_output_tokens модели)`, если он задан. Ответ с `finish_reason == "length"` записывается как `ok=false`, `error="truncated by max_tokens"` (цена настоящая) и поднимается как `LLMBadResponse` «ответ обрезан по max_tokens», даже если обрезок похож на валидный JSON. Новый `purpose` без записи в `MAX_TOKENS` получает 8000: большой ответ упрётся в лимит.
- Бюджет проверяется до вызова и раньше пика; при `BudgetExceeded`/`PeakHoursDeferred` ничего не вызывается и не пишется.

## Инварианты registry.py
- Изменяющие функции только `flush`, ничего не коммитят: коммитит вызывающий (веб-роут).
- Ключ провайдера лежит в базе только шифротекстом (`api_key_enc`, `core/secrets_box.py`); ключ не попадает ни в один текст `LLMSetupError`, ни в адрес.
- Смена `base_url` в `update_provider` стирает ключ: он не должен уйти на новый хост. `kind` после создания не меняется.
- Запасной ключ окружения (`DEEPSEEK_API_KEY`) — только у `kind == "deepseek"` и только когда в базе ключа нет; нечитаемый шифротекст даёт `None` без запасного ключа.
- Модель из `llm_routes` (в т. ч. `default`) нельзя выключить или удалить, а её провайдера — выключить; провайдера с моделями и модель с историей `llm_usage` нельзя удалить.
- `updated_at` ставится явно по часам Python (а не `now()`: внутри транзакции он не меняется); по нему кешируются клиенты провайдеров.
- `resolve_model` никогда не переключается на другую модель: нет модели, она или провайдер выключены — `LLMError`.

## Допустимый перерасход
- Проверка бюджета неатомарна: `check_budget` читает траты до вызова, `llm_usage` пишется после ответа. Одновременные вызывающие видят один остаток. Замок на весь вызов LLM держал бы веб и воркер, поэтому его нет — не «чинить».
- Перерасход не больше числа одновременных вызывающих (воркер + открытые запросы админки) × цена одного вызова; цена ограничена `max_tokens` (плюс вход, в пик — `peak_multiplier`).
- Таймауты и сбои пишутся с `cost 0`, хотя провайдер мог их посчитать: `month_spent` занижает такие траты.
- Страховка — жёсткий лимит расходов в кабинете провайдера (у DeepSeek — platform.deepseek.com). Подробнее — `docs/ARCHITECTURE.md`, «Шлюз LLM».

## Ловушки
- JSON-режим (`json_mode=True`, по умолчанию; у модели с `json_mode=true`) требует слово «JSON» в тексте промпта; шлюз это не проверяет. Все текущие инструкции (`USER_INSTRUCTION` в `core/extraction/build.py`, `core/metrics/only.py`) это слово содержат; новый промпт без него может быть отклонён API.
- Для `LLMAuthError` текст ответа API не пишется ни в лог, ни в `llm_usage`: в нём может быть кусок ключа. Не «улучшать» это.
- `input_tokens` в `llm_usage` — вход без попаданий в кеш; кеш считается отдельно по цене `input_cached`. Токены размышления только в `usage` и в предупреждении лога, в цену отдельно не входят.
- Нет ключа у провайдера модели — `LLMError("У провайдера «X» нет ключа…")` без записи в `llm_usage` (запасной `DEEPSEEK_API_KEY` — только у `kind == "deepseek"`, `registry.provider_api_key`). Ключ читается и расшифровывается один раз при создании клиента; смена ключа или адреса меняет `updated_at` провайдера и даёт новый клиент (старый удаляется из `_clients`). Тесты, которые идут без `client=`, подменяют `client_module._clients` и `client_module.get_settings`.
- `DEFAULT_MODEL`, `BASE_URL` и `_DEFAULT_PRICES` удалены: значения сида живут только в миграции 0016.
- `split_on_reject`: удачная часть сразу уходит в `on_result` (вызывающий сохраняет и коммитит); другие исключения летят наружу, обработанное не теряется.
- `*_trial` в `stats.py` считаются по рабочему `purpose` (`base_purpose`); без истории **модели** `estimate_cost` берёт запасные `FALLBACK_COST_*` (история другой модели не подходит). Тест, который кладёт `LlmUsage` ради оценки, обязан указать `model_id` назначенной модели (`seed_model_id(db)`): строки без `model_id` оценке по модели не видны.

## Как проверить
- Тесты: `tests/test_llm_client.py`, `tests/test_llm_ping.py`, `tests/test_llm_pricing.py`, `tests/test_llm_split.py`, `tests/test_llm_stats.py`. Команды — в корневом `CLAUDE.md`, «Команды».
- В тестах настоящий LLM не зовётся: в `call_llm` передают фейковый `client`. Модели и провайдеры для тестов — `new_provider`/`new_model`/`route`/`env_settings` из `tests/test_llm_registry.py`; сидовая модель (`deepseek-flash`) есть в каждой тестовой базе. Образец — `FakeClient` и `make_response` в `tests/test_llm_client.py`: клиент с `chat.completions.create(**kwargs)` отдаёт по очереди ответы или исключения и копит `calls`. Вместе с ним передают `now=` (пик или нет) и `sleep=lambda s: None`, чтобы паузы не ждали.
- Без `client` вызов уйдёт в `get_client()` — на настоящий API; клиент `openai.OpenAI` в тестах подменяют `monkeypatch.setattr(client_module.openai, "OpenAI", FakeOpenAI)` (образец — `fake_openai` в `tests/test_llm_client.py`). Фикстуры базы — `tests/CLAUDE.md`.
- `ping` в тестах — только с фейковым `client` (`tests/test_llm_ping.py`); настоящий запуск — только руками.

## Связи
- `docs/ARCHITECTURE.md`, «Шлюз LLM» — исключения и реакции, бюджет, `purpose`, `estimate_cost`.
- Ключи `settings` `monthly_limit_usd`, `reserve_usd` читает `core/db/settings.py`; пишет их `web/routes/settings.py`. `peak_hours_utc` и `llm_prices` шлюз не читает (цены и часы пик — у модели); `llm_routes` — `registry.py`.
- Вызывающие: `core/extraction/`, `core/metrics/`, `core/digest/`, `core/profile/`, `core/drafts.py`, `web/routes/`.
