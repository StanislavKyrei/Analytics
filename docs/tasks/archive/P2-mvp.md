# P2 — MVP: доводка сбора, извлечение, метрики, промпты, сводка, профиль канала, MCP, прогнозы, редакция

Ветка: task/P2-mvp

## Цель
Довести систему до рабочего MVP: новые посты автоматически разбираются DeepSeek по базовой схеме и по метрикам из админки; промпты и метрики меняются в админке с пробным прогоном и версиями; дважды в день — сводка по сюжетам с уведомлением ботом; каналы добавляются через админку с быстрым анализом, оценкой цены и профилем; Claude читает базу через MCP; прогнозы проверяются, у каналов есть рейтинг точности; черновик поста из сюжета после одобрения публикуется в канал автора.

## Контекст
- `CLAUDE.md` — правила проекта (обязательны).
- `docs/requests/P2.md` — постановка. Её раздел «Общие решения» (модель и цены, бюджет, таблицы, схема извлечения, шкала уверенности, проверка цитат, сборка промпта, метрики, сводка, правила админки) обязателен для всех подзадач; подзадачи ссылаются на него как «P2.md §<раздел>».
- Код: `core/db/models.py` (Setting, Channel, Post), миграции `core/db/migrations/versions/0001_empty.py`, `0002_channels_posts.py`; коллектор `core/collector/{telegram,channels,store,worker_tasks,cli,login}.py`; воркер `worker/main.py`; админка `web/app.py`, `web/deps.py`, `web/routes/{pages,channels}.py`, `web/templates/*.html`; тесты `tests/conftest.py` (фикстуры `db`, `migrated_db_url`), `tests/test_*.py`.

## Общие решения

### Команды (Python и make на хосте нет)
- Сборка и запуск: `docker compose up -d --build`. Тесты: `docker compose exec -T web pytest -q`. Линтер: `docker compose exec -T web sh -c "ruff check . && ruff format --check ."`. Форматирование — `ruff format` в контейнере, затем `docker compose cp web:/app/<файл> <файл>`.
- Из Git Bash пути контейнера писать с `MSYS_NO_PATHCONV=1`.
- Запросы к базе для проверок: `docker compose exec -T web python -c "..."` через `core.db.session.SessionLocal` (psql не использовать: учётные данные в `.env`).

### Миграции
- Пишутся вручную по образцу `0002_channels_posts.py` (`make revision` на Windows не работает). Номера: `0003` (п.1, channels), `0004` (п.3, llm_usage + settings), `0005` (п.4, prompts/prompt_snapshots/extractions/forecasts), `0006` (п.5, metrics/metric_values + стартовые метрики), `0007` (п.6, metric_runs), `0008` (п.7, digests), `0009` (п.8, channels: review/быстрый анализ/профиль), `0010` (п.11, drafts). Каждая с `downgrade`.
- Модель SQLAlchemy в `core/db/models.py` обновляется в той же подзадаче, что и миграция; `tests/test_models.py` проверяет новые ограничения.
- Отступления от списка полей в P2.md (обоснованы ниже): `llm_usage.items`, `prompt_snapshots.prompt_id`, `metrics.history`, `channels.analyze_only`, `channels.quick`.

### Настройки (`settings`, ключ → JSON)
- Есть: `roles`, `schools`, `poll_interval_hours`, `request_pause_seconds`.
- Добавляет миграция 0004 (`INSERT … ON CONFLICT DO NOTHING`):
  - `llm_prices` = `{"input": 0.15, "input_cached": 0.003, "output": 0.60, "peak_multiplier": 2}` ($ за 1 млн токенов);
  - `peak_hours_utc` = `[[1, 4], [6, 10]]` (час начала включительно, час конца — нет);
  - `monthly_limit_usd` = 20, `reserve_usd` = 8;
  - `confidence_scale` = `[{"level": 6, "hedges": "неизбежно, точно, гарантированно", "probability": 0.95}, … , {"level": 0, "hedges": "исключено, точно нет", "probability": 0.05}]` — 7 строк из P2.md §Шкала уверенности;
  - `digest_times` = `["08:30", "19:00"]` (Asia/Tbilisi).
- Чтение/запись — только через `core/db/settings.py`: `get_setting(session, key, default=None)`, `set_setting(session, key, value)` (вызывающий коммитит).

### Шлюз LLM (`core/llm_gateway/`)
- `pricing.py` (чистые функции): `is_peak(now_utc, peak_hours) -> bool`; `call_cost(input_tokens, cached_tokens, output_tokens, prices, peak) -> float`; `check_budget(spent, limit, reserve, priority, peak)` — бросает `BudgetExceeded` / `PeakHoursDeferred`.
- `client.py`: `call_llm(session, *, purpose, priority, system, user, json_mode=True, thinking=False, items=None, client=None, now=None, sleep=time.sleep) -> LLMResult` (`text`, `data` — dict при json_mode, `cost_usd`, `usage` dict, `model`). `__init__.py` реэкспортирует `call_llm`, `LLMResult`, `BudgetExceeded`, `PeakHoursDeferred`, `LLMError`, `LLMBadResponse`.
- Модель `DEFAULT_MODEL = "deepseek-flash"`, base URL `https://api.deepseek.com`, клиент `openai.OpenAI(api_key, base_url, max_retries=0, timeout=120)`, создаётся лениво (`get_client()`); в тестах передаётся фейковый `client`.
- **Режим размышления у deepseek-flash по умолчанию ВКЛЮЧЁН** (сверено с api-docs.deepseek.com, ноябрь 2026). Поэтому всегда передаём `extra_body={"thinking": {"type": "disabled"}}`, при `thinking=True` — `{"type": "enabled"}`. JSON-режим: `response_format={"type": "json_object"}` (в промпте обязательно слово JSON).
- Usage: кешированные токены — `usage.prompt_tokens_details.prompt_cache_hit_tokens` (запасной вариант — `usage.prompt_cache_hit_tokens` на верхнем уровне); `llm_usage.input_tokens` = `prompt_tokens − cached` (вход без кеша); токены рассуждения — `usage.completion_tokens_details.reasoning_tokens` (только в лог/`usage`).
- Перед вызовом: расход за текущий календарный месяц UTC (`sum(llm_usage.cost_usd)`), `check_budget`. Повторы: 2 повтора с паузами 2 и 5 с при `APIConnectionError`, `APITimeoutError`, `RateLimitError`, `InternalServerError`. Каждый вызов (успешный или окончательно неудачный) — строка в `llm_usage`; шлюз сам делает `session.commit()` после записи (поэтому вызывающий код делает вызов LLM до своих изменений в базе).
- `items` — число постов в вызове (для средней цены на пост).
- Приоритеты: `daily` | `backfill`. Purpose: `ping`, `extraction`, `extraction_trial`, `metric_trial`, `metric_run`, `digest`, `channel_quick`, `profile`, `draft`.

### Промпты (`core/prompts.py`)
- Файлы `prompts/<kind>_v<N>.md`; kind ∈ extraction, metric_only, digest, channel_quick, profile, draft. `sync_prompt_files(session, directory)` вставляет отсутствующие (kind, version) и делает активной, если у kind нет активной; вызывается при старте воркера и в lifespan web. `active_prompt(session, kind) -> Prompt` (нет — `LookupError`). `save_snapshot(session, text, prompt_id) -> hash` (sha256 hex, вставка один раз).
- Ровно одна активная версия — частичный уникальный индекс `prompts(kind) WHERE is_active`.

### Извлечение (`core/extraction/`)
- `schema.py` — pydantic-модели ответа по P2.md §Схема базового извлечения + `schema_description() -> str`; `prefilter.py` — `skip_reason(text) -> str | None`; `quotes.py` — `normalize`, `quote_found(quote, text)`, `annotate_quotes(item, text) -> float | None` (ставит `quote_ok` у каждого claim/event/number, возвращает долю; цитат нет — None); `build.py` — `build_prefix(prompt_text, metrics_block) -> str`, `build_user(posts) -> str`, `prefix_hash(prefix)`; `run.py` — `extract_posts(...)` (вызов + валидация + цитаты, без записи) и `save_results(...)`; `step.py` — `extraction_step(session, max_batches)`.
- Пачка — до 8 постов одного канала; `post.is_backfill` → приоритет `backfill`, иначе `daily`. Порядок выбора: сначала не-backfill (свежие первыми), затем backfill.
- В `extractions.data` хранится ответ по посту с добавленными `quote_ok`; `cost_usd` = цена вызова / число постов. Прогнозы копируются в `forecasts` только для claims `kind = forecast` с `quote_ok = true`; `probability` — по `settings.confidence_scale`.
- Прогнозы, рейтинг и сводка используют только извлечения `is_current` (уникальный частичный индекс `extractions(post_id) WHERE is_current`).
- Модель ответила `skip: true` → извлечение сохраняется, пост `skipped`.

### Метрики (`core/metrics/`)
- `types.py` — `validate_params(type, params)`, `validate_value(metric, value)` (ValueError при неверном), `applies(metric, channel)` (роли сверяются с `role_main` и `role_extra`).
- `store.py` — `create_metric`, `update_metric` (изменение instruction/type/params → version+1, прежние значения дописываются в `metrics.history` — CLAUDE.md правило 7), `set_status`, `active_metrics_for(session, channel)`, `metrics_block(metrics) -> str`, `save_values(...)`.
- `only.py` — `run_metric_only(session, metric, posts, priority, purpose)` → `{post_id: значение}`; пачка до 20 постов.
- `aggregate.py`, `runs.py` — графики и пересчёт истории.

### Воркер
- `worker/main.py`, `tick()`: (1) сбор Telegram — `run_tick` (как сейчас; без файла сессии пропускается); (2) шаги LLM по порядку — быстрый анализ каналов (п.8), извлечение, пересчёт метрик (п.6), сводка (п.7), профиль (п.8). Каждый шаг — в своём try/except; без `DEEPSEEK_API_KEY` шаги LLM пропускаются с предупреждением. `BudgetExceeded` — шаг прекращается до следующего тика; `PeakHoursDeferred` — пропускается только backfill-работа.
- За тик — не более `EXTRACTION_BATCHES_PER_TICK = 10` пачек извлечения и 10 пачек пересчёта метрик.

### Админка
- Общий модуль `web/templating.py` (появляется в п.3): один объект `templates`, фильтры `local_dt`, `clip`, `usd`, глобалы `menu`, `status_label`, `budget_banner()`. Все роуты используют его.
- Действия, которые тратят деньги и нужны сразу (пробный прогон, «Извлечь заново», «Построить сейчас», «Пересчитать профиль», черновик), выполняются синхронно в запросе web (обработчик — обычный `def`, HTMX с индикатором). Админка вызывает DeepSeek только через шлюз и никогда — Telegram.
- Перед действием, которое тратит деньги, — оценка цены: число постов × средняя цена поста по `llm_usage` (`sum(cost_usd)/sum(items)` по нужному purpose), без данных — 0.0005 $ на пост для извлечения и 0.0001 $ для metric_only. Функция `estimate_cost(session, purpose, n_posts)` — в `core/llm_gateway/stats.py` (п.3).
- JS-библиотеки — локальные файлы: `web/static/htmx.min.js` (2.0.4), `web/static/echarts.min.js` (5.5.1), скачиваются `curl -L` с unpkg/jsdelivr. Внешних CDN в шаблонах нет.
- Время — UTC в базе, показ по Asia/Tbilisi; таблицы — по 50 строк.

### Бот (`core/bot.py`)
- `send_message(chat_id, text, *, token=None, client=None) -> int` (message_id) — `POST https://api.telegram.org/bot<token>/sendMessage`, `disable_web_page_preview`, текст до 4096 символов; ошибка Bot API → `BotError`. Тесты — `httpx.MockTransport`.
- Новые переменные окружения (в `core/config.py` и `.env.example`, значения вписывает пользователь): `ADMIN_URL` (по умолчанию `http://127.0.0.1:8000`), `PUBLISH_CHAT_ID`, `MCP_DB_PASSWORD`.

### Зависимости
Разрешены только `openai` (п.3), `rapidfuzz` (п.4), `mcp` (п.9) — добавляются в `pyproject.toml` в указанных подзадачах.

## Допущения
- Постановка лежала в `docs/tasks/P2.md`, а ссылается на `docs/requests/P2.md` — перенесена в `docs/requests/`.
- Ветка `task/P2-mvp` уже была создана (с коммитом постановки) — план в ней, slug `mvp`.
- `normalize_username` переносится из `core/collector/telegram.py` в `core/collector/channels.py`, который перестаёт импортировать Telethon; Telegram-часть добавления канала уходит в `worker_tasks.py`. Username хранится в нижнем регистре до ответа Telegram, затем — канонический.
- Для оценки цены добавлена колонка `llm_usage.items` (в списке полей P2.md её нет).
- Чтобы считать долю цитат и отметки «ошибка» по версиям промпта, `prompt_snapshots.prompt_id` ссылается на версию промпта извлечения.
- Старые версии метрик хранятся в `metrics.history` (JSONB) — так выполняется правило 7 CLAUDE.md без отдельной таблицы.
- Пробный прогон есть только у extraction и metric_only (для остальных kind P2.md его не описывает). «Старый результат» в пробном прогоне extraction — сохранённое текущее извлечение поста (без нового вызова).
- «Извлечь заново», пробные прогоны и «Построить сейчас» — синхронно в web (проще очереди); воркер для этого не нужен.
- Повторное извлечение: прогнозы старого извлечения остаются в таблице, но в списках и рейтинге участвуют только прогнозы текущих извлечений.
- Страны проверяются по формату (`^[A-Z]{2}$` или `EU`), без полного списка ISO.
- Вход сводки ограничен 400 последними постами периода (с предупреждением в логе), чтобы не выйти за контекст модели.
- Быстрый анализ: последние 50 постов в `posts` не сохраняются — только образец текстов в `channels.quick`; полный сбор начинается после «Добавить».
- Роль `mcp_reader` создаёт не миграция, а идемпотентная команда `python -m mcp_server.db_role` (пароль из `MCP_DB_PASSWORD`); права на будущие таблицы — через `ALTER DEFAULT PRIVILEGES`. Тест использует отдельную временную роль, чтобы не менять пароль настоящей.
- Ссылка на сводку в уведомлении — `ADMIN_URL/digests/<id>` (админка доступна только на 127.0.0.1).
- Цены DeepSeek в стартовых настройках взяты из P2.md; пользователь сверяет их на странице «Расходы и настройки».

## Чего не делать
- Индикаторы, индексы, причинные карты, сценарии, ACH, консенсус-вероятность, чат на сайте, авторизация, VPS.
- Векторный поиск, pgvector, эмбеддинги, внешние очереди и планировщики, Node и сборка фронта, внешние CDN.
- Включать стартовые метрики самостоятельно — только создать черновиками.
- Читать или выводить `.env` и `secrets/`; трогать другие проекты в D:\Project и их контейнеры.
- Тратить деньги на LLM в тестах: только моки. Реальные вызовы — только в подзадачах проверки после СТОП.
- Обращаться к Telegram из web; отправлять что-либо аккаунтом-коллектором; публиковать в канал без явного действия пользователя в админке.
- Добавлять зависимости, кроме `openai`, `rapidfuzz`, `mcp`.

## Пункт 1. Доводка сбора
Результат: админка и CLI только ставят канал в очередь (`new`), воркер сам получает данные из Telegram; web не импортирует Telethon и не монтирует `secrets/`; HTMX — локальный файл.
Проверка пункта: тесты и линтер зелёные; в `docker-compose.yml` у сервиса web нет `secrets/` и `TG_SESSION_PATH`; `docker compose exec -T web python -c "import web.app, sys; print('telethon' in sys.modules)"` печатает `False`.

- [x] 1.1 Миграция 0003: channels без обязательного tg_id
  Файлы: `core/db/migrations/versions/0003_channel_queue.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: `channels.tg_id` → nullable (уникальность сохраняется); добавить `channels.error` (Text, null); частичный уникальный индекс `uq_channels_username_live` по `lower(username)` WHERE `status <> 'rejected'`. Обновить модель (`tg_id: Mapped[int | None]`).
  Готово, когда: миграции применяются на чистой базе (тесты), тест: два канала с одним username (разный регистр) не-rejected → IntegrityError; если один rejected — вставка проходит; два канала с `tg_id = NULL` — проходит.

- [x] 1.2 Постановка канала в очередь без Telegram
  Файлы: `core/collector/channels.py`, `core/collector/telegram.py`, `core/collector/cli.py`, `tests/test_channels.py`.
  Что сделать: перенести `normalize_username` из `telegram.py` в `channels.py` (telegram.py импортирует её оттуда); `channels.py` не должен импортировать `core.collector.telegram`. Вместо `add_channel` — `queue_channel(session, username, months, role=None, purpose=None) -> QueueResult(channel, created)`: нормализует (`normalize_username(...).lower()`), проверяет формат (`^[a-z][a-z0-9_]{3,31}$`, иначе ValueError с русским текстом), `months ≥ 1`; если есть не-rejected канал с таким username — возвращает его, `created=False`; иначе создаёт строку `status='new'`, `backfill_months`, роль, цель (`backfill_since` пока не ставится). CLI `add-channel` вызывает `queue_channel` и не требует Telegram (сообщение «Канал поставлен в очередь, данные получит воркер»).
  Готово, когда: тесты — создание `new`, повтор не создаёт дубль, повтор после rejected создаёт новую строку, неверный username и months<1 → ошибка, CLI без коллектора; тесты и линтер зелёные.

- [x] 1.3 Воркер: `new` → `backfill` / `rejected`
  Файлы: `core/collector/telegram.py`, `core/collector/worker_tasks.py`, `worker/main.py`, `tests/test_worker_tasks.py`, `tests/test_telegram.py`.
  Что сделать: в `telegram.py` исключения `ChannelNotFound` и `NotAChannel` (подклассы ValueError); `get_channel_info` бросает их (ValueError от `get_entity`, `UsernameInvalidError`, `UsernameNotOccupiedError` → ChannelNotFound). В `worker_tasks.py` — `resolve_step(session, collector, channel, now)`: получить info; успех → tg_id, канонический username, title, description, `backfill_since = subtract_months(now, backfill_months)`, `backfill_total`, `status='backfill'`, `error=None`; ChannelNotFound → `rejected`, `error="Канал не найден"`; NotAChannel → `rejected`, «Это не канал (чат или пользователь)»; tg_id уже у другого не-rejected канала → `rejected`, «Уже добавлен как @<username>». Прочие ошибки — канал остаётся `new`, ошибка в лог. В `run_tick` сначала каналы `new` (с учётом их в проверке «есть работа»), `TickResult.resolved`; лог в `worker/main.py`. Каналы с `analyze_only` (появится в п.8) не трогать — пока условия нет.
  Готово, когда: тесты с фейковым коллектором на все четыре исхода и на ошибку сети; тесты и линтер зелёные.

- [x] 1.4 Форма «Добавить канал» без Telegram
  Файлы: `web/routes/channels.py`, `web/deps.py`, `web/templates/channels.html`, `tests/test_web_channels.py`.
  Что сделать: POST `/channels` вызывает `queue_channel`; дубль → сообщение «Канал @x уже добавлен (статус: …)»; неверный ввод → 400 с текстом. Из `web/deps.py` убрать `CollectorFactory`, `TelegramUnavailable`, `default_collector_factory`, `get_collector_factory` и импорты коллектора. В списке: у `new` подпись «ожидает воркера», у `rejected` — `channels.error`. Канал без tg_id отображается по username.
  Готово, когда: тесты — форма создаёт `new` без сетевых вызовов, дубль, валидация, подписи статусов; тест в подпроцессе `python -c "import web.app, sys; assert 'telethon' not in sys.modules"`; `grep -rn "telethon\|collector.telegram" web/` пусто; тесты и линтер зелёные.

- [x] 1.5 Compose без secrets у web и локальный HTMX
  Файлы: `docker-compose.yml`, `web/static/htmx.min.js`, `web/templates/base.html`, `tests/test_health.py`.
  Что сделать: у web убрать монтирование `./secrets:/secrets` и переменную `TG_SESSION_PATH` (с комментариями). Скачать `curl -L https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js -o web/static/htmx.min.js`, подключать `/static/htmx.min.js`. Тест: главная страница не содержит `unpkg.com`, `/static/htmx.min.js` отдаётся 200.
  Готово, когда: `docker compose up -d --build` поднимает все сервисы; проверка пункта 1 выполнена; тесты и линтер зелёные.

## Пункт 2. Проверка сбора на настоящих каналах
Результат: три настоящих канала собраны за 12 месяцев, повторный опрос не создаёт дублей.
Проверка пункта: три канала `active`; поиск на странице канала находит пост по слову; повторный опрос без новых строк.

- [ ] 2.1 **СТОП**: доступ к Telegram и список каналов
  Что сделать пользователю: (1) вписать `TG_API_ID` и `TG_API_HASH` в `.env` (получить на my.telegram.org → API development tools) и выполнить `docker compose up -d`; (2) выполнить вход: `docker compose run --rm worker python -m core.collector.login` (телефон, код, пароль 2FA); (3) прислать три канала: @username, роль (из списка ролей), цель.

- [ ] 2.2 Добавление трёх каналов и разбор истории
  Файлы: — (только операции).
  Что сделать: добавить каналы через админку: `curl -s -X POST http://127.0.0.1:8000/channels -d "username=@x&months=12&role=...&purpose=..."`; ждать, пока воркер переведёт их `new → backfill → active` (`docker compose logs worker --since 10m`, статусы — через `docker compose exec -T web python -c ...`). Зафиксировать: время начала и конца разбора по каждому каналу, число постов, были ли FloodWait (`grep FloodWait` в логах), ошибки.
  Готово, когда: три канала `active`, у каждого > 0 постов; данные для отчёта собраны.

- [ ] 2.3 Повторный опрос и поиск
  Файлы: — (только операции).
  Что сделать: число постов до; `docker compose stop worker`; `docker compose run --rm worker python -m worker.main --once --force-poll` (воркер остановлен, чтобы не было двух подключений одной сессии); `docker compose start worker`; число постов после (разница = только действительно новые посты, повторный запуск — 0). Взять слово из текста поста и проверить `curl -s "http://127.0.0.1:8000/channels/<id>/posts?q=<слово>"` — пост найден.
  Готово, когда: повторный опрос не создал дублей (уникальный ключ, второй запуск +0); поиск находит пост; отчёт: постов по каналу, время разбора, FloodWait, ошибки.

## Пункт 3. Шлюз LLM и расходы
Результат: все вызовы DeepSeek идут через шлюз с бюджетом, пиковыми часами и учётом расхода; страница «Расходы и настройки».
Проверка пункта: страница `/settings` показывает настоящий тестовый вызов с ценой; токенов рассуждения 0.

- [x] 3.1 Миграция 0004: llm_usage и стартовые настройки
  Файлы: `core/db/migrations/versions/0004_llm_usage.py`, `core/db/models.py`, `core/db/settings.py`, `pyproject.toml`, `tests/test_models.py`, `tests/test_settings_store.py`.
  Что сделать: таблица `llm_usage` по P2.md §Новые таблицы + `items` (int, null), индекс по `ts`, check `priority IN ('daily','backfill')`; модель `LlmUsage`. Настройки из «Общих решений» (ON CONFLICT DO NOTHING). `core/db/settings.py`: `get_setting`, `set_setting` (upsert). Перевести `request_pause` и `poll_interval` в `core/collector/` на `get_setting`. Добавить зависимость `openai` в `pyproject.toml`.
  Готово, когда: тесты на настройки после миграции и на get/set; `docker compose up -d --build` собирает образ с openai; тесты и линтер зелёные.

- [x] 3.2 Цены, пиковые часы, бюджет
  Файлы: `core/llm_gateway/pricing.py`, `tests/test_llm_pricing.py`.
  Что сделать: `is_peak`, `call_cost`, `check_budget`, `month_start(now)`, исключения `BudgetExceeded`, `PeakHoursDeferred` (по «Общим решениям» и P2.md §Бюджет): daily — до полного лимита; backfill — только вне пика и пока расход < лимит − резерв.
  Готово, когда: тесты — цена с кешем, цена в пик ×2, границы пиковых интервалов, стоп daily по лимиту, отказ backfill в пик и сверх резерва; тесты и линтер зелёные.

- [x] 3.3 Функция вызова `call_llm`
  Файлы: `core/llm_gateway/client.py`, `core/llm_gateway/__init__.py`, `tests/test_llm_client.py`.
  Что сделать: по «Общим решениям» (Шлюз LLM): проверка бюджета до вызова, `extra_body` с thinking, json-режим, разбор usage (оба формата cached), стоимость, запись `llm_usage` (ok/error), 2 повтора с паузой (`sleep` инъецируется), `LLMBadResponse` при невалидном JSON (usage записан), `LLMError` после исчерпания повторов. Без `DEEPSEEK_API_KEY` и без `client` — `LLMError("DEEPSEEK_API_KEY не задан")`.
  Готово, когда: тесты с фейковым клиентом — по умолчанию отправлен `thinking: disabled`, `thinking=True` — enabled; стоимость и запись; повтор при 429/5xx и успех на третьей попытке; BudgetExceeded без вызова клиента; PeakHoursDeferred для backfill в пик; тесты и линтер зелёные.

- [x] 3.4 Общие шаблоны и баннер лимита
  Файлы: `web/templating.py`, `web/routes/pages.py`, `web/routes/channels.py`, `web/templates/base.html`, `core/llm_gateway/stats.py`, `tests/test_llm_stats.py`, `tests/test_web_channels.py`.
  Что сделать: `web/templating.py` — один `templates` с фильтрами `local_dt`, `clip`, `usd` и глобалами `menu`, `status_label`, `budget_banner()`; перевести `pages.py` и `channels.py` на него. `core/llm_gateway/stats.py`: `month_spent(session, now)`, `spent_by_purpose`, `spent_by_day`, `avg_cost_per_item(session, purpose)`, `estimate_cost(session, purpose, n_posts)` (запасные цены из «Общих решений»), `cache_share(session, purpose)`. В `base.html` — баннер «Лимит исчерпан» при расходе ≥ лимита.
  Готово, когда: тесты stats и баннера (виден/не виден); прежние тесты web зелёные; линтер зелёный.

- [x] 3.5 Страница «Расходы и настройки»: просмотр
  Файлы: `web/routes/settings.py`, `web/templates/settings.html`, `web/static/echarts.min.js`, `web/app.py`, `web/routes/pages.py`, `tests/test_web_settings.py`.
  Что сделать: GET `/settings` (убрать из заглушек): расход за месяц всего и по purpose, остаток до лимита и до резерва, средняя цена поста и доля кеша по extraction, последние 50 вызовов, график по дням (ECharts; файл скачать `curl -L https://cdn.jsdelivr.net/npm/echarts@5.5.1/dist/echarts.min.js`).
  Готово, когда: тест страницы с данными llm_usage (суммы, остатки); тесты и линтер зелёные.

- [x] 3.6 Страница «Расходы и настройки»: редактирование
  Файлы: `web/routes/settings.py`, `web/templates/settings.html`, `tests/test_web_settings.py`.
  Что сделать: формы (HTMX) для лимита, резерва, цен, пиковых часов (`1-4, 6-10`), времени сводок (`08:30, 19:00`), шкалы уверенности (вероятности по уровням), списков ролей и школ (по строке). Валидация с русскими сообщениями; сохранение через `set_setting`.
  Готово, когда: тесты — корректные значения сохраняются, неверные (резерв > лимита, час вне 0–24, время не ЧЧ:ММ, вероятность вне 0–1) — 400 и без изменений; тесты и линтер зелёные.

- [x] 3.7 Команда пробного вызова
  Файлы: `core/llm_gateway/ping.py`, `tests/test_llm_ping.py`.
  Что сделать: `python -m core.llm_gateway.ping` — один короткий вызов (`purpose="ping"`, daily, json-режим, просьба вернуть `{"ok": true}`), печатает модель, токены (вход, кеш, выход, рассуждение) и цену; код возврата 1 при ошибке. Ключ не печатать.
  Готово, когда: тест с фейковым клиентом (вывод, запись llm_usage); тесты и линтер зелёные.

- [ ] 3.8 **СТОП**: ключ DeepSeek
  Что сделать пользователю: вписать `DEEPSEEK_API_KEY` в `.env`, выполнить `docker compose up -d`; по желанию сверить цены на https://api-docs.deepseek.com/quick_start/pricing.

- [ ] 3.9 Настоящий тестовый вызов
  Файлы: — (только операции).
  Что сделать: `docker compose exec -T web python -m core.llm_gateway.ping`; проверить строку в `llm_usage` (ok, cost > 0) и что `reasoning_tokens` = 0; открыть `curl -s http://127.0.0.1:8000/settings` — вызов виден.
  Готово, когда: вызов записан, рассуждения нет, страница показывает расход.

## Пункт 4. Базовое извлечение
Результат: каждый новый пост автоматически разбирается по базовой схеме; результат виден и проверяется на странице канала.
Проверка пункта: на 3 каналах извлечено ≥ 20 постов, доля найденных цитат ≥ 95%; в отчёте — средняя цена поста и доля кеша.

- [x] 4.1 Миграция 0005: prompts, snapshots, extractions, forecasts
  Файлы: `core/db/migrations/versions/0005_extraction.py`, `core/db/models.py`, `pyproject.toml`, `tests/test_models.py`.
  Что сделать: таблицы по P2.md §Новые таблицы; `prompts`: unique (kind, version), частичный уникальный индекс `(kind) WHERE is_active`, check kind; `prompt_snapshots` + `prompt_id` (FK prompts, null); `extractions`: FK post, FK snapshot, частичный уникальный `(post_id) WHERE is_current`, check review; `forecasts`: FK post/extraction, check outcome, индекс по deadline. Модели `Prompt`, `PromptSnapshot`, `Extraction`, `Forecast`. Добавить `rapidfuzz` в `pyproject.toml`.
  Готово, когда: тесты ограничений (две активные версии одного kind, два current у поста → ошибка); тесты и линтер зелёные.

- [x] 4.2 Промпты в базе: загрузка и снимки
  Файлы: `core/prompts.py`, `web/app.py`, `worker/main.py`, `tests/test_prompts.py`.
  Что сделать: `sync_prompt_files`, `active_prompt`, `save_snapshot` по «Общим решениям»; вызов `sync_prompt_files` в lifespan web и при старте воркера (идемпотентно). Каталог по умолчанию — `prompts/` от корня приложения.
  Готово, когда: тесты на временном каталоге — загрузка, повторная загрузка без дублей, новая версия файла не меняет активную, снимок вставляется один раз; тесты и линтер зелёные.

- [x] 4.3 Схема ответа извлечения
  Файлы: `core/extraction/schema.py`, `tests/test_extraction_schema.py`.
  Что сделать: pydantic-модели по P2.md §Схема (topics — таксономия; countries — `^[A-Z]{2}$`|`EU`; kind claims — перечисление; confidence 0–6; `forecast` только у kind=forecast, иначе отбрасывается; даты ISO или null; `metrics` — dict). `parse_batch(data, expected_ids)` — ошибка, если пост из запроса отсутствует или лишний. `schema_description()` — текстовое описание схемы на русском для промпта.
  Готово, когда: тесты — валидный ответ, неверная тема, лишний/недостающий post_id, forecast у не-forecast; тесты и линтер зелёные.

- [x] 4.4 Стартовый промпт извлечения
  Файлы: `prompts/extraction_v1.md`.
  Что сделать: текст на русском: роль (аналитик, разбирающий посты Telegram-каналов о геополитике и экономике), правила атомарности утверждений, виды claims, шкала уверенности с оговорками (P2.md §Шкала), таксономия тем, коды стран, правила цитат (дословно из поста), вычисление срока прогноза от даты поста, skip для пустых/рекламных постов, «верни только JSON» в формате `{"posts": [...]}`.
  Готово, когда: файл загружается `sync_prompt_files` (тест из 4.2 на реальном каталоге `prompts/`); линтер зелёный.

- [x] 4.5 Предфильтр и проверка цитат
  Файлы: `core/extraction/prefilter.py`, `core/extraction/quotes.py`, `tests/test_prefilter.py`, `tests/test_quotes.py`.
  Что сделать: `skip_reason(text)` по P2.md пункт 4 (короче 40 символов без цифр и ссылок; `erid`, «реклама», «партнёрский пост», «#реклама» без учёта регистра); `normalize`, `quote_found` (`rapidfuzz.fuzz.partial_ratio ≥ 90`), `annotate_quotes` по P2.md §Проверка цитат.
  Готово, когда: тесты — кавычки «»/""/„“, ё/е, тире, пробелы, искажённая цитата не найдена, доля; реклама и короткие посты; тесты и линтер зелёные.

- [x] 4.6 Сборка промпта
  Файлы: `core/extraction/build.py`, `tests/test_extraction_build.py`.
  Что сделать: `build_prefix(prompt_text, metrics_block)` = текст промпта + `schema_description()` + блок метрик (пустая строка, если метрик нет) в постоянном порядке; `build_user(posts)` — список постов (id, дата поста в формате ГГГГ-ММ-ДД по UTC, текст) в конце; `prefix_hash` (sha256).
  Готово, когда: тесты — хеш стабилен при разных постах, меняется при другом блоке метрик; тесты и линтер зелёные.

- [x] 4.7 Извлечение пачки и сохранение
  Файлы: `core/extraction/run.py`, `core/forecasts.py`, `tests/test_extraction_run.py`.
  Что сделать: `extract_posts(session, posts, priority, purpose, prompt=None, llm=call_llm) -> ExtractionBatch` (активный промпт или переданный; снимок префикса; вызов; `parse_batch`; при ошибке валидации — один повтор; цитаты) — без записи результатов; `save_results(session, batch)` — `extractions` (is_current, прежний current → false), `cost_usd` на пост, прогнозы в `forecasts` (только forecast с quote_ok), статус поста done/skipped. `core/forecasts.py`: `probability_for(level, scale)`. Повторная ошибка валидации → `ExtractionFailed`.
  Готово, когда: тесты с фейковым llm — сохранение, is_current при повторе, прогнозы с вероятностью по шкале, ненайденная цитата не попадает в forecasts, повтор при ошибке валидации; тесты и линтер зелёные.

- [x] 4.8 Шаг воркера: извлечение
  Файлы: `core/extraction/step.py`, `worker/main.py`, `tests/test_extraction_step.py`.
  Что сделать: `extraction_step(session, max_batches=10, llm=call_llm) -> int`: предфильтр новых постов → skipped; выбор пачек (≤ 8 постов одного канала, сначала не-backfill свежие, потом backfill); priority по `is_backfill`; `ExtractionFailed` → посты `error`; `BudgetExceeded` → стоп; `PeakHoursDeferred` → пропуск backfill-пачек. Встроить в `tick()` воркера по «Общим решениям» (шаги LLM, проверка ключа).
  Готово, когда: тесты — порядок выбора, группировка по каналу, error после двух неудач, остановка по бюджету, пропуск backfill в пик; тесты и линтер зелёные.

- [x] 4.9 Блок «Извлечено» у поста
  Файлы: `web/routes/posts.py`, `web/templates/_extraction.html`, `web/templates/_posts.html`, `web/app.py`, `tests/test_web_posts.py`.
  Что сделать: раскрывающийся блок (HTMX `GET /posts/{id}/extraction`): summary, темы, страны, утверждения с цитатами (ненайденные помечены), прогнозы со сроком и вероятностью, цифры, события, хеш снимка (первые 8 символов), цена. Кнопки: «Верно», «Ошибка + комментарий» (`POST /posts/{id}/review`), «Извлечь заново» (`POST /posts/{id}/reextract` — синхронно, `extract_posts` + `save_results`, priority daily, оценка цены в подписи кнопки).
  Готово, когда: тесты — блок с данными, отметки пишутся, «Извлечь заново» с фейковым llm создаёт новое current-извлечение; тесты и линтер зелёные.

- [x] 4.10 Фильтры ленты
  Файлы: `web/routes/channels.py`, `web/templates/channel.html`, `web/templates/_posts.html`, `tests/test_web_channels.py`.
  Что сделать: фильтры «есть прогноз», тема (из таксономии), «с отметкой» (review не null) — по текущему извлечению; сохраняются в пагинации.
  Готово, когда: тесты на каждый фильтр и их сочетание; тесты и линтер зелёные.

- [ ] 4.11 Проверка на настоящих постах
  Файлы: — (только операции).
  Что сделать: `docker compose up -d --build`; ждать, пока воркер извлечёт ≥ 20 постов (свежие идут с приоритетом daily; история — backfill, только вне пиковых часов 05:00–08:00 и 10:00–14:00 по Тбилиси); посчитать среднюю `quote_ok_share`, среднюю цену поста и долю кеша (`core/llm_gateway/stats.py`), посты в `error`. Открыть страницу канала — блок «Извлечено» виден.
  Готово, когда: ≥ 20 постов done, доля найденных цитат ≥ 95% (если меньше — СТОП с примерами ненайденных цитат); цифры для отчёта собраны.

## Пункт 5. Метрики
Результат: метрики создаются, проверяются пробным прогоном и включаются в админке; значения считаются у новых постов и видны на графиках.
Проверка пункта: пользователь включает метрику в админке, и она появляется у новых постов без перезапуска.

- [x] 5.1 Миграция 0006: metrics, metric_values, стартовые метрики
  Файлы: `core/db/migrations/versions/0006_metrics.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: таблицы по P2.md §Новые таблицы + `metrics.history` (JSONB, default `[]`); checks type/status; unique (post_id, metric_id, metric_version). Пять стартовых метрик в статусе `draft` по P2.md пункт 5 (коды `tone`, `argument_type`, `has_primary_source`, `country_needs`, `sanctions_vs_russia_effective`; группа «Позиции» у последней; инструкции на русском). Модели `Metric`, `MetricValue`.
  Готово, когда: тесты — 5 метрик draft после миграции, уникальность значений; тесты и линтер зелёные.

- [x] 5.2 Типы и проверка значений
  Файлы: `core/metrics/types.py`, `tests/test_metric_types.py`.
  Что сделать: `validate_params`, `validate_value`, `applies` по P2.md §Метрики и «Общим решениям».
  Готово, когда: тесты всех шести типов (граничные значения, целые для scale, choice вне списка, text > 200, list > 10 или строка > 100), applies_to all/roles/channel_ids; тесты и линтер зелёные.

- [x] 5.3 Хранилище метрик и блок промпта
  Файлы: `core/metrics/store.py`, `tests/test_metric_store.py`.
  Что сделать: `create_metric`, `update_metric` (version+1 и запись в history при изменении instruction/type/params; name/group без повышения), `set_status`, `active_metrics_for`, `metrics_block` (код, тип, параметры, инструкция — стабильный порядок по коду), `save_values(session, post, metric_values: dict, extraction_id)` — неверные значения в лог, не сохраняются; upsert по (post, metric, version).
  Готово, когда: тесты — повышение версии, history, неактивная/неподходящая метрика не в блоке, сохранение и отбрасывание; тесты и линтер зелёные.

- [x] 5.4 Метрики в извлечении
  Файлы: `core/extraction/run.py`, `core/extraction/step.py`, `tests/test_extraction_run.py`.
  Что сделать: префикс извлечения строится с `metrics_block(active_metrics_for(channel))`; блок `metrics` ответа — только коды переданных метрик, сохраняются через `save_values` с `extraction_id`. Включение метрики действует на следующую пачку без перезапуска (метрики читаются при каждой сборке).
  Готово, когда: тесты — активная метрика попадает в префикс (и меняет хеш), значение сохраняется, чужой код и неверное значение отброшены; тесты и линтер зелёные.

- [x] 5.5 Режим «только метрика»
  Файлы: `prompts/metric_only_v1.md`, `core/metrics/only.py`, `tests/test_metric_only.py`.
  Что сделать: промпт (русский: одна метрика, пачка постов, ответ `{"values": {"<post_id>": значение}}`, нет значения — ключа нет, «только JSON»); `run_metric_only(...)` — сборка (префикс: промпт + описание метрики; посты в конце), вызов шлюза с `items`, проверка значений по типу, возврат `{post_id: value}` без записи.
  Готово, когда: тесты с фейковым llm — значения проверены, чужие post_id отброшены; тесты и линтер зелёные.

- [x] 5.6 Страница «Метрики»: список и редактирование
  Файлы: `web/routes/metrics.py`, `web/templates/metrics.html`, `web/templates/metric_form.html`, `web/app.py`, `web/routes/pages.py`, `tests/test_web_metrics.py`.
  Что сделать: `/metrics` — список по группам (название, тип, статус, версия, где считается); создание и редактирование (название, код, инструкция, тип, параметры как JSON, где считать: все / роли / каналы, группа); «Включить» / «Выключить» (HTMX).
  Готово, когда: тесты — создание, ошибка параметров, редактирование повышает версию, включение/выключение; тесты и линтер зелёные.

- [x] 5.7 Пробный прогон метрики
  Файлы: `web/routes/metrics.py`, `web/templates/_metric_trial.html`, `tests/test_web_metrics.py`.
  Что сделать: на странице метрики `/metrics/{id}`: выбор канала и выборки (10 последних постов или посты с отметкой review), оценка цены (`estimate_cost`), «Запустить» → `run_metric_only(..., priority="daily", purpose="metric_trial")` → таблица «пост (ссылка) — значение» и фактическая цена; в `metric_values` не пишется.
  Готово, когда: тест с фейковым llm — таблица показана, `metric_values` пуст; тесты и линтер зелёные.

- [x] 5.8 Значения у поста и графики на странице канала
  Файлы: `core/metrics/aggregate.py`, `web/templates/_extraction.html`, `web/routes/channels.py`, `web/templates/channel.html`, `tests/test_metric_aggregate.py`.
  Что сделать: в блоке «Извлечено» — значения метрик поста. `monthly(session, channel_id, metric)` по текущей версии: среднее для number/scale, доли для boolean/choice, число упоминаний для list (text — не графикуется). На странице канала — график ECharts по каждой метрике, у которой есть значения.
  Готово, когда: тесты агрегации для всех типов и фильтра по версии; тесты и линтер зелёные.

- [x] 5.9 Сравнение каналов на странице метрики
  Файлы: `core/metrics/aggregate.py`, `web/routes/metrics.py`, `web/templates/metric.html`, `tests/test_metric_aggregate.py`.
  Что сделать: `compare_channels(session, metric, date_from, date_to)` — по каждому каналу то же агрегирование за период + число постов; таблица и столбчатый график на `/metrics/{id}`.
  Готово, когда: тесты сравнения; тесты и линтер зелёные.

- [ ] 5.10 **СТОП**: включить метрику
  Что сделать пользователю: на `/metrics` проверить стартовые метрики, при желании сделать пробный прогон и включить одну или несколько.

- [ ] 5.11 Проверка метрик на новых постах
  Файлы: — (только операции).
  Что сделать: дождаться извлечения постов после включения (или «Извлечь заново» на 2–3 постах); проверить `metric_values` с текущей версией и график на странице канала.
  Готово, когда: у постов, извлечённых после включения, есть значения; отчёт: цена извлечения до/после.

## Пункт 6. Промпты в админке и пересчёт истории
Результат: версии промптов редактируются, сравниваются пробным прогоном и активируются; метрики пересчитываются по истории.
Проверка пункта: новая версия промпта извлечения сравнена со старой на одних и тех же постах и сделана активной.

- [x] 6.1 Миграция 0007: metric_runs
  Файлы: `core/db/migrations/versions/0007_metric_runs.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: таблица `metric_runs` по P2.md §Новые таблицы, check status; модель `MetricRun`.
  Готово, когда: миграция применяется, тест модели; тесты и линтер зелёные.

- [x] 6.2 Версии промптов
  Файлы: `core/prompts.py`, `core/llm_gateway/stats.py`, `tests/test_prompts.py`.
  Что сделать: `create_version(session, kind, text, note)` (version = max+1, не активна); `activate(session, prompt_id)` (в одной транзакции снять прежнюю активную); `version_stats(session)` — по каждой версии extraction: средняя `quote_ok_share` и число `review='wrong'` (через `prompt_snapshots.prompt_id`). Старые версии не удаляются.
  Готово, когда: тесты — ровно одна активная после activate, номера версий, статистика; тесты и линтер зелёные.

- [x] 6.3 Страница «Промпты»
  Файлы: `web/routes/prompts.py`, `web/templates/prompts.html`, `web/app.py`, `web/routes/pages.py`, `tests/test_web_prompts.py`.
  Что сделать: `/prompts` — по каждому kind список версий (активная отмечена, note, дата, для extraction — доля цитат и число ошибок), просмотр текста; «Новая версия» — форма с текстом активной для правки → `create_version`; «Сделать активной».
  Готово, когда: тесты — создание версии, активация; тесты и линтер зелёные.

- [x] 6.4 Пробный прогон промпта извлечения
  Файлы: `web/routes/prompts.py`, `web/templates/_prompt_trial.html`, `tests/test_web_prompts.py`.
  Что сделать: для версии extraction: выбор канала и выборки (до 20 постов с отметкой review или последние посты канала), оценка цены, «Запустить» → `extract_posts(..., prompt=<версия>, priority="daily", purpose="extraction_trial")` без `save_results`; рядом по каждому посту — текущее сохранённое извлечение и новый результат (summary, claims с отметкой цитат, прогнозы), доля цитат и цена.
  Готово, когда: тест с фейковым llm — сравнение показано, `extractions` и `forecasts` не изменились; тесты и линтер зелёные.

- [x] 6.5 Пересчёт метрики по истории: логика
  Файлы: `core/metrics/runs.py`, `worker/main.py`, `tests/test_metric_runs.py`.
  Что сделать: `create_run(session, metric, channel_ids, since) -> MetricRun` (total = посты done без значения этой версии); `metric_runs_step(session, max_batches=10, llm=...)`: берёт pending/running (pending → running), пачки по 20 постов без значения, `run_metric_only(priority="backfill", purpose="metric_run")`, `save_values(extraction_id=None)`, обновляет done/cost; нечего считать → done; stopped пропускается; PeakHoursDeferred/BudgetExceeded — ждать следующего тика. Встроить в `tick()`.
  Готово, когда: тесты — прогресс, продолжение после «перезапуска» (новая сессия подхватывает running), остановка, пропуск в пик; тесты и линтер зелёные.

- [x] 6.6 Пересчёт по истории: интерфейс
  Файлы: `web/routes/metrics.py`, `web/templates/metric.html`, `web/templates/_metric_runs.html`, `tests/test_web_metrics.py`.
  Что сделать: на `/metrics/{id}` форма «Посчитать для истории» (каналы, с даты) → оценка цены (`estimate_cost("metric_run", total)`) → «Подтвердить» → `create_run`; список запусков с прогрессом в % (HTMX обновление раз в 5 с) и кнопкой «Остановить». Только для активной метрики.
  Готово, когда: тесты — оценка, создание, остановка; тесты и линтер зелёные.

- [ ] 6.7 **СТОП**: сравнение и активация версии промпта
  Что сделать пользователю: на `/prompts` создать новую версию промпта извлечения, сделать пробный прогон на постах с отметками, при удовлетворительном результате — «Сделать активной». Сообщить, что готово; после этого проверить, что новые извлечения ссылаются на снимок новой версии.

## Пункт 7. Сводка и уведомление
Результат: дважды в день строится сводка по сюжетам; главная показывает её со ссылками на посты; бот присылает уведомление.
Проверка пункта: сводка за сутки по 3 каналам на главной, у каждого тезиса ссылка на пост, уведомление пришло.

- [x] 7.1 Миграция 0008 и бот
  Файлы: `core/db/migrations/versions/0008_digests.py`, `core/db/models.py`, `core/bot.py`, `core/config.py`, `.env.example`, `tests/test_bot.py`, `tests/test_models.py`.
  Что сделать: таблица `digests` по P2.md; модель `Digest`. `core/bot.py` по «Общим решениям». В config: `admin_url` (по умолчанию `http://127.0.0.1:8000`), `publish_chat_id`; в `.env.example` — `ADMIN_URL`, `PUBLISH_CHAT_ID`.
  Готово, когда: тесты бота с `httpx.MockTransport` (успех → message_id, ошибка Bot API → BotError, нет токена → BotError); тесты и линтер зелёные.

- [x] 7.2 Вход сводки и стартовый промпт
  Файлы: `core/digest/input.py`, `prompts/digest_v1.md`, `tests/test_digest_input.py`.
  Что сделать: `collect_input(session, period_from, period_to) -> dict` по P2.md §Сводка (посты done с текущим извлечением; только claims с quote_ok; каналы с названием и ролью; заголовки и key сюжетов прошлой сводки; не более 400 постов — последние, с предупреждением). Промпт (русский): собрать сюжеты, позиции каналов со ссылками post_ids, расхождения, что нового, продолжение сюжетов прошлой сводки, формат `{"stories": [...]}`, «только JSON».
  Готово, когда: тесты формата входа (неподтверждённые цитаты не попадают, период, прошлые сюжеты); тесты и линтер зелёные.

- [x] 7.3 Построение сводки
  Файлы: `core/digest/build.py`, `tests/test_digest_build.py`.
  Что сделать: pydantic-схема ответа; `build_digest(session, now, llm=call_llm) -> Digest | None`: период — от `period_to` прошлой сводки (или now − 24 ч) до now; нет новых постов — None без вызова; вызов (daily, purpose digest, один повтор при невалидном ответе); удалить post_ids, которых не было во входе (и позиции без постов); сортировка: число различных каналов, затем свежесть (макс. дата поста); сохранить `content`, `cost_usd`.
  Готово, когда: тесты — чужие post_id отброшены, сортировка, пустой период без вызова; тесты и линтер зелёные.

- [x] 7.4 Расписание и уведомление
  Файлы: `core/digest/schedule.py`, `worker/main.py`, `tests/test_digest_schedule.py`.
  Что сделать: `due_slot(now_utc, times, tz, last_created_at) -> datetime | None` — последний слот по `settings.digest_times` (Asia/Tbilisi), не покрытый последней сводкой; `digest_step(session, llm, send)` — при наступлении слота `build_digest`, затем уведомление `NOTIFY_CHAT_ID`: «Сводка <дата время>» + заголовки сюжетов + `ADMIN_URL/digests/<id>`; `sent_at`. Ошибка бота не отменяет сводку (лог). Без BOT_TOKEN — только лог. Встроить в `tick()`.
  Готово, когда: тесты — слоты 08:30/19:00 по Тбилиси, пропущенный слот после простоя строится один раз, нет постов — нет сводки и уведомления, отправка с моком; тесты и линтер зелёные.

- [x] 7.5 Страница «Сводка»
  Файлы: `web/routes/digests.py`, `web/templates/digest.html`, `web/routes/pages.py`, `web/app.py`, `tests/test_web_digests.py`.
  Что сделать: `/` и `/digests` — последняя сводка, `/digests/{id}` — выбранная: сюжеты с заголовком, «что произошло», позициями (канал, роль, текст, ссылки на посты `posts.url`), «расхождения», «что нового»; список прошлых сводок (50 на страницу); «Построить сейчас» (синхронно, с оценкой цены по числу постов периода). Нет сводок — пояснение.
  Готово, когда: тесты — рендер со ссылками, список, «Построить сейчас» с фейковым llm; тесты и линтер зелёные.

- [ ] 7.6 **СТОП**: бот для уведомлений
  Что сделать пользователю: создать бота у @BotFather (`/newbot`), вписать токен в `BOT_TOKEN`; написать боту любое сообщение, открыть в браузере `https://api.telegram.org/bot<токен>/getUpdates` и взять `message.chat.id` → `NOTIFY_CHAT_ID`; выполнить `docker compose up -d`.

- [ ] 7.7 Проверка сводки
  Файлы: — (только операции).
  Что сделать: «Построить сейчас» (`curl -X POST`) за последние сутки; проверить: сюжеты по 3 каналам, у каждой позиции ссылки на посты, уведомление отправлено (`sent_at` заполнен, ответ Bot API ok). Попросить пользователя подтвердить, что сообщение пришло.
  Готово, когда: сводка на главной, `sent_at` заполнен; отчёт: цена сводки, число сюжетов.

## Пункт 8. Добавление канала через админку и профиль
Результат: новый канал проходит путь «быстрый анализ → проверка и выбор периода с ценой → разбор → профиль» целиком в админке; админка не обращается к Telegram.
Проверка пункта: новый канал добавлен целиком через админку, профиль построен.

- [x] 8.1 Миграция 0009: статус review, быстрый анализ, профиль
  Файлы: `core/db/migrations/versions/0009_channel_review.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: check статусов channels + `review`; колонки `analyze_only` (bool, default false), `quick` (JSONB), `profile` (JSONB), `profile_text` (Text), `profile_updated_at`, `profile_verdict` (check: confirmed / partial / not_confirmed / null). `CHANNEL_STATUSES` в модели.
  Готово, когда: тесты ограничений; тесты и линтер зелёные.

- [x] 8.2 Коллектор: образец постов и счётчики по периодам
  Файлы: `core/collector/telegram.py`, `core/collector/worker_tasks.py`, `core/collector/channels.py`, `tests/test_telegram.py`, `tests/test_worker_tasks.py`, `tests/test_channels.py`.
  Что сделать: `TelegramCollector.count_since(username, since)` (`get_messages(limit=0)` всего минус `get_messages(limit=0, offset_date=since)`); `queue_channel(..., analyze_only=False)`. В `worker_tasks.py` — `quick_fetch_step(session, collector, channel, now)` для `new` + `analyze_only`: как `resolve_step` (те же причины rejected), плюс `quick = {"counts": {"1": n, "3": n, "6": n, "12": n}, "sample": [до 50 последних текстов с датами и id], "suggestion": null}`, статус `review`. `resolve_step` теперь пропускает `analyze_only`.
  Готово, когда: тесты с фейковым клиентом — счётчики, переход в review, rejected; тесты и линтер зелёные.

- [x] 8.3 Быстрый анализ моделью
  Файлы: `prompts/channel_quick_v1.md`, `core/profile/__init__.py`, `core/profile/quick.py`, `worker/main.py`, `tests/test_profile_quick.py`.
  Что сделать: промпт (русский: по описанию и 50 постам предложить роль из списка ролей, темы из таксономии, сторону, цель; «только JSON»); `analyze_quick(session, channel, llm)` → `quick.suggestion`; `quick_analysis_step` для каналов `review` с пустым suggestion (daily, purpose channel_quick). Встроить в `tick()` первым шагом LLM.
  Готово, когда: тесты с фейковым llm — suggestion сохранён, роль вне списка отброшена; тесты и линтер зелёные.

- [x] 8.4 Страница канала в статусе review
  Файлы: `web/routes/channels.py`, `web/templates/channel_review.html`, `web/templates/channels.html`, `tests/test_web_channels.py`.
  Что сделать: в форме добавления вторая кнопка «Быстрый анализ» (`analyze_only=True`). Страница канала `review`: пока анализа нет — «Анализ…» с обновлением HTMX раз в 5 с; затем редактируемые поля (роль, темы, сторона, цель), выбор периода 1/3/6/12 месяцев с числом сообщений и оценкой цены (`estimate_cost("extraction", counts[period])`); «Добавить» → `backfill` (`backfill_months`, `backfill_since`, `backfill_total`, роль и цель из полей), «Отклонить» → `rejected`.
  Готово, когда: тесты — оценка цены, переходы review → backfill / rejected, прямое добавление из п.1 работает; тесты и линтер зелёные.

- [x] 8.5 Прогресс-бар сбора и извлечения
  Файлы: `web/routes/channels.py`, `web/templates/_progress.html`, `web/templates/channel.html`, `tests/test_web_channels.py`.
  Что сделать: `GET /channels/{id}/progress` — фрагмент: этап «сбор истории» (`progress_percent`), затем «извлечение» (доля постов канала не в статусе new); HTMX `every 5s`, пока не 100% по обоим.
  Готово, когда: тесты процентов на обоих этапах; тесты и линтер зелёные.

- [x] 8.6 Статистика профиля
  Файлы: `core/profile/stats.py`, `tests/test_profile_stats.py`.
  Что сделать: `channel_stats(session, channel) -> dict` (SQL): постов в день, доля репостов (`fwd_from_chat_id`), доля рекламы и пропущенных (skipped), распределение тем и стран, число прогнозов, средняя доля найденных цитат, средние значения включённых метрик (текущая версия).
  Готово, когда: тесты на тестовых данных; тесты и линтер зелёные.

- [x] 8.7 Профиль канала моделью
  Файлы: `prompts/profile_v1.md`, `core/profile/profile.py`, `worker/main.py`, `tests/test_profile.py`.
  Что сделать: промпт (русский: статистика + заявленная роль + выборка 30 постов с их summary → фактическая роль против заявленной, вердикт confirmed/partial/not_confirmed с предложенной ролью, сильные и слабые стороны, примеры постов по id; «только JSON»); `build_profile(session, channel, llm)` → `profile` (stats + ответ, post_ids вне выборки отброшены), `profile_text`, `profile_verdict`, `profile_updated_at`; `profile_step` — каналы `active` с законченной историей, без постов `new`, без профиля. Встроить в `tick()` последним.
  Готово, когда: тесты с фейковым llm; тесты и линтер зелёные.

- [x] 8.8 Профиль на странице канала
  Файлы: `web/routes/channels.py`, `web/templates/_profile.html`, `web/templates/channel.html`, `tests/test_web_channels.py`.
  Что сделать: блок профиля (статистика, текст, вердикт, примеры со ссылками на посты); «Пересчитать профиль» (синхронно), «Принять роль» (role_main = предложенная), «Сменить роль» (выбор из списка ролей).
  Готово, когда: тесты кнопок; тесты и линтер зелёные.

- [ ] 8.9 **СТОП**: новый канал через админку
  Что сделать пользователю: на `/channels` ввести @username нового канала и нажать «Быстрый анализ», проверить предложения, выбрать период и нажать «Добавить». Сообщить username.

- [ ] 8.10 Проверка полного пути канала
  Файлы: — (только операции).
  Что сделать: следить за статусами и прогрессом канала до окончания сбора и извлечения (история — вне пиковых часов), дождаться профиля; проверить, что в логах web нет обращений к Telegram.
  Готово, когда: канал `active`, профиль построен; отчёт: время, число постов, фактическая цена против оценки.

## Пункт 9. MCP-сервер для Claude (только чтение)
Результат: Claude Code видит сервер `geo` и читает базу под ролью только с SELECT.
Проверка пункта: из Claude Code запрос «покажи последние 5 постов канала X» отвечает данными из базы.

- [x] 9.1 Роль только для чтения
  Файлы: `mcp_server/db_role.py`, `core/config.py`, `.env.example`, `pyproject.toml`, `tests/test_mcp_role.py`.
  Что сделать: зависимость `mcp`. `ensure_reader_role(conn, role, password)` — идемпотентно: CREATE ROLE … LOGIN (или ALTER ROLE … PASSWORD), GRANT CONNECT на базу, USAGE на schema public, SELECT на все таблицы, `ALTER DEFAULT PRIVILEGES … GRANT SELECT ON TABLES`. `python -m mcp_server.db_role` — роль `mcp_reader`, пароль из `MCP_DB_PASSWORD` (в config `mcp_db_password: SecretStr | None`), пароль не печатать. `.env.example`: `MCP_DB_PASSWORD=`. Тест: временная роль `mcp_test_<uuid>` на временной базе — SELECT работает, INSERT падает; роль удаляется в конце.
  Готово, когда: тест зелёный; тесты и линтер зелёные.

- [x] 9.2 Запросы MCP: каналы и посты
  Файлы: `mcp_server/queries.py`, `tests/test_mcp_queries.py`.
  Что сделать: чистые функции над Session, возвращают компактные dict/list (даты ISO по Тбилиси, тексты обрезаны до 1500 символов): `list_channels`, `channel_posts(channel, date_from, date_to, query, limit)` (канал — id или @username), `get_post(post_id)` (пост + текущее извлечение + значения метрик), `search_posts(query, date_from, date_to, channels, limit)` (tsvector ru+en, как в `web/routes/channels.py`). Лимит по умолчанию 20, максимум 100.
  Готово, когда: тесты каждой функции на тестовых данных; тесты и линтер зелёные.

- [x] 9.3 Запросы MCP: метрики, сводки, прогнозы
  Файлы: `mcp_server/queries.py`, `tests/test_mcp_queries.py`.
  Что сделать: `list_metrics`, `metric_values(code, channels, date_from, date_to, by_month)` (переиспользовать `core/metrics/aggregate.py`), `latest_digests(n)` (заголовки), `get_digest(id)`, `forecasts(channel, status)` (status: open / due / resolved / unverifiable; только текущие извлечения).
  Готово, когда: тесты каждой функции; тесты и линтер зелёные.

- [x] 9.4 Сервер MCP и сервис compose
  Файлы: `mcp_server/server.py`, `mcp_server/__main__.py`, `docker-compose.yml`, `.mcp.json`, `tests/test_mcp_server.py`.
  Что сделать: FastMCP (`mcp.server.fastmcp`) со stdio, девять инструментов поверх `queries.py` с русскими описаниями; логи — только в stderr. Сервис `mcp` в compose: `profiles: ["tools"]`, `build: .`, `command: python -m mcp_server`, без `env_file`; `environment: DATABASE_URL: postgresql+psycopg://mcp_reader:${MCP_DB_PASSWORD}@db:5432/${POSTGRES_DB}`, `APP_TZ`; `stdin_open: true`; `depends_on: db`. `.mcp.json`: сервер `geo`, команда `docker` с аргументами `compose --profile tools run --rm -T mcp` (из корня репозитория).
  Готово, когда: тест — сервер регистрирует 9 инструментов с нужными именами; `docker compose config` валиден; тесты и линтер зелёные.

- [ ] 9.5 **СТОП**: пароль роли MCP
  Что сделать пользователю: вписать `MCP_DB_PASSWORD` (любой длинный пароль) в `.env`, выполнить `docker compose up -d`.

- [ ] 9.6 Создание роли и проверка сервера из командной строки
  Файлы: — (только операции).
  Что сделать: `docker compose exec -T web python -m mcp_server.db_role`; `docker compose --profile tools build mcp`; передать в `docker compose --profile tools run --rm -T mcp` JSON-RPC `initialize`, `notifications/initialized`, `tools/list`, `tools/call list_channels` — ответ содержит каналы.
  Готово, когда: инструменты отвечают данными; под ролью `mcp_reader` INSERT отклоняется.

- [ ] 9.7 **СТОП**: подключение в Claude Code
  Что сделать пользователю: перезапустить Claude Code в `D:\Project\Analytics`, разрешить сервер `geo` из `.mcp.json`, проверить в `/mcp`, что он подключён, и спросить «покажи последние 5 постов канала X».

## Пункт 10. Прогнозы и рейтинг
Результат: прогнозы проверяются в админке, у каналов считается рейтинг точности.
Проверка пункта: исходы отмечены, рейтинг считается.

- [x] 10.1 Исходы и рейтинг: логика
  Файлы: `core/forecasts.py`, `tests/test_forecasts.py`.
  Что сделать: `set_outcome(session, forecast_id, outcome)` (yes/no/void/None → resolved_at); выборки `due`, `unverifiable`, `all_forecasts(channel, status)` — только текущие извлечения; `brier(pairs)`, `smoothed(n, b, b_mean, k=10)`, `channel_ratings(session)` — по P2.md пункт 10: Brier по исходам yes/no, показ при n ≥ 10, сглаживание к среднему по всем каналам (с n ≥ 1), доля сбывшихся.
  Готово, когда: тесты — Brier, сглаживание, порог n, void не учитывается, прогнозы неактуальных извлечений не учитываются; тесты и линтер зелёные.

- [x] 10.2 Страница «Прогнозы»
  Файлы: `web/routes/forecasts.py`, `web/templates/forecasts.html`, `web/templates/_forecast_row.html`, `web/app.py`, `web/routes/pages.py`, `tests/test_web_forecasts.py`.
  Что сделать: вкладки «К проверке» (срок прошёл, исхода нет: текст, критерий, вероятность, канал, ссылка на пост; кнопки «Да», «Нет», «Аннулировать» через HTMX), «Все» (фильтры канал, статус), «Непроверяемые» (без срока); по 50 на страницу.
  Готово, когда: тесты вкладок, фильтров и кнопок; тесты и линтер зелёные.

- [x] 10.3 Рейтинг каналов
  Файлы: `web/routes/forecasts.py`, `web/templates/forecasts.html`, `web/templates/channel.html`, `web/routes/channels.py`, `tests/test_web_forecasts.py`.
  Что сделать: вкладка «Рейтинг»: канал, n, Brier, сглаженный, доля сбывшихся (при n < 10 — «мало данных»); подпись «точность высказанных прогнозов, а не предсказательная сила». Такой же блок на странице канала.
  Готово, когда: тесты таблицы и блока; тесты и линтер зелёные.

- [ ] 10.4 **СТОП**: отметить исходы
  Что сделать пользователю: на `/forecasts` во вкладке «К проверке» отметить исходы прогнозов. После этого проверить, что рейтинг считается (для каналов с n ≥ 10 — значения, для остальных — «мало данных»).

## Пункт 11. Редакция и публикация
Результат: из сюжета сводки делается черновик, он редактируется, одобряется и только по кнопке пользователя публикуется в его канал.
Проверка пункта: черновик из сюжета отредактирован, одобрен и опубликован.

- [x] 11.1 Миграция 0010: drafts
  Файлы: `core/db/migrations/versions/0010_drafts.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: таблица `drafts` по P2.md; check status (draft/approved/published); модель `Draft`.
  Готово, когда: тест модели; тесты и линтер зелёные.

- [x] 11.2 Черновик из сюжета
  Файлы: `prompts/draft_v1.md`, `core/drafts.py`, `tests/test_drafts.py`.
  Что сделать: промпт (русский: пост для Telegram-канала по сюжету, позициям, цитатам и ссылкам; раздел «Как я пишу» — заглушка «(заполнить в админке)»; ответ `{"text": "..."}`, до 4000 символов, «только JSON»); `create_draft(session, digest, story_key, llm)` — вход: сюжет, позиции, quote_ok-цитаты постов, ссылки; daily, purpose draft.
  Готово, когда: тест с фейковым llm — черновик со статусом draft, неизвестный story_key → ошибка; тесты и линтер зелёные.

- [x] 11.3 Статусы и публикация
  Файлы: `core/drafts.py`, `tests/test_drafts.py`.
  Что сделать: `update_text` (только draft или approved; правка approved возвращает в draft), `approve` (draft → approved), `publish(session, draft, send)` — только approved, отправка `PUBLISH_CHAT_ID` через `core/bot.py`, `published_msg_id`, статус published; повторная публикация запрещена. Ошибки — понятные исключения на русском.
  Готово, когда: тесты переходов, запрет публикации без approved и повторной, отправка с моком; тесты и линтер зелёные.

- [x] 11.4 Страница «Редакция» и кнопка в сводке
  Файлы: `web/routes/drafts.py`, `web/templates/drafts.html`, `web/templates/draft.html`, `web/templates/digest.html`, `web/routes/pages.py`, `web/app.py`, `tests/test_web_drafts.py`.
  Что сделать: в сводке у сюжета кнопка «Черновик поста» (синхронно, с оценкой цены) → переход к черновику. Меню: «Редакция» (`/drafts`). Список черновиков (статус, сюжет, даты); редактор: textarea, превью (HTMX), «Сохранить», «Одобрить», «Опубликовать» — только для approved, с `hx-confirm` «Опубликовать в канал?». Нет `PUBLISH_CHAT_ID` — кнопка неактивна с подсказкой.
  Готово, когда: тесты — создание из сюжета, правка, одобрение, публикация с моком бота, запрет без approved; тесты и линтер зелёные.

- [ ] 11.5 **СТОП**: канал для публикации
  Что сделать пользователю: назвать канал; добавить бота администратором с правом публикации; узнать chat id канала (переслать пост канала боту @userinfobot или взять из `getUpdates` после публикации в канале — вида `-100…`), вписать `PUBLISH_CHAT_ID` в `.env`; `docker compose up -d`.

- [ ] 11.6 **СТОП**: публикация черновика
  Что сделать пользователю: в последней сводке нажать «Черновик поста», отредактировать, одобрить и опубликовать. После этого проверить `published_msg_id` и статус published, затем выполнить «Готово, когда (весь план)».

## Готово, когда (весь план)
- Сбор работает на трёх настоящих каналах; web не обращается к Telegram и не монтирует `secrets/`.
- Новые посты разбираются автоматически; метрики создаются, проверяются и включаются из админки без правки кода.
- Сводка строится дважды в день, видна на главной и приходит в Telegram.
- Новый канал добавляется через админку с быстрым анализом, оценкой цены и профилем.
- MCP-сервер `geo` отвечает из Claude Code под ролью только для чтения.
- Прогнозы проверяются, рейтинг считается.
- Черновик прошёл путь до публикации.
- Расход за месяц виден на `/settings` и не превышает лимит.
- `docker compose exec -T web pytest -q` и `docker compose exec -T web sh -c "ruff check . && ruff format --check ."` зелёные; миграции применяются на чистой базе (фикстура `migrated_db_url`).

## Отчёт
В конце каждого пункта /auto пишет (3–6 строк): подзадачи → коммиты; что проверено и как; начиная с пункта 4 — фактическая средняя цена извлечения поста и доля кеша; что упрощено; сомнения и вопросы к пользователю (в том числе отступления субагентов от текста подзадач). В конце плана — итог по всем пунктам и предложение слить `task/P2-mvp` в `main` (слияние делает пользователь).
