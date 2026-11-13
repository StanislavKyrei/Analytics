# P8 — выбор LLM-модели в админке + эксплуатационные правки перед переездом на сервер

Ветка: task/P8-llm-models

## Цель
1. Автор в админке заводит провайдеров LLM (OpenAI-совместимые API) и модели, видит их список со статистикой за 30 дней, включает и выключает их, назначает модель на каждую задачу и сравнивает модели в пробных прогонах на одних и тех же постах.
2. Закрыть эксплуатационные дыры перед переездом на VPS (Ubuntu 24.04 + Docker): пульс воркера и healthcheck, внешний пульс `HEALTHCHECK_URL`, ротация логов, событие «мало места на диске», бэкап, проверка восстановления, деплой, инструкция `docs/DEPLOY.md`.

## Контекст
- Постановка — текст команды `/task P8` (отдельного `docs/requests/P8.md` нет; копия постановки — в отчёте подзадачи 4.4).
- Корневой `CLAUDE.md` (правила 1–13); `docs/ARCHITECTURE.md`: «Тик воркера», «Шлюз LLM», «Настройки», «Состояние системы», «Срочные уведомления», «Миграции».
- CLAUDE.md папок: `core/llm_gateway/`, `core/db/`, `web/`, `tests/`, `mcp_server/`.
- Ключевой код:
  - шлюз: `core/llm_gateway/client.py` (`call_llm`, `get_client`, `_record`, `parse_usage`, `MAX_TOKENS`, `_DEFAULT_PRICES`), `pricing.py` (`is_peak`, `call_cost`, `check_budget`), `stats.py` (`base_purpose`, `avg_cost_per_item`, `estimate_cost`), `ping.py`, `errors.py`;
  - воркер: `worker/main.py` (`run_llm_steps`, `_has_llm_key`, `record_status`, `_send_alerts`, `tick`);
  - статус и уведомления: `core/worker_status.py` (`_secret_values`, `redact`, `_deepseek_code`, `DEEPSEEK_LABELS`, `build_status`), `core/alerts.py` (`EVENTS`, `evaluate`, `_plan`, `RECOVERY_TEXTS`);
  - секреты: `core/secrets_box.py` (`encrypt`, `decrypt`, `SecretUnreadable`), образец хранения — `core/telegram_setup.py` (`create_bot`, `bot_token`, `known_secrets`, `SetupError`);
  - веб: `web/routes/settings.py` (`apply`, `respond`, `parse_prices`, `parse_peak_hours`, `PRICE_FIELDS`, `system_state`, `DEEPSEEK_HINTS`), `web/routes/dev.py` (образец раздела с HTMX-частями), `web/routes/prompts.py` (пробные прогоны: `trial` ~стр. 335, `trial/digest` ~475, `trial/profile` ~563, `trial/draft` ~640), `web/routes/metrics.py` (`trial_run` ~стр. 525), `web/deps.py` (`LlmDep`), `web/templating.py` (`MENU`, `MENU_GROUPS`, баннер бюджета с «DeepSeek» ~стр. 204);
  - инфраструктура: `docker-compose.yml`, `core/config.py`, `.env.example`, `.gitignore`, `.dockerignore`, `mcp_server/db_role.py` (`READER_TABLES`).
- Тесты, которые затронет: `tests/test_llm_client.py` (ставит `llm_prices`/`peak_hours_utc` в настройки), `test_llm_stats.py`, `test_llm_ping.py`, `test_models.py`, `test_web_settings.py`, `test_worker_status.py`, `test_alerts.py`, тесты `worker/main.py` (найти `grep -rln "run_llm_steps" tests`), `test_web_ui.py` (дымовой тест меню).

## Общие решения

### Таблицы (миграция `0016_llm_models.py`)
- `llm_providers`: `id`, `name` (String, UNIQUE `uq_llm_providers_name`), `kind` (String, CHECK `ck_llm_providers_kind` — `deepseek` | `openai_compat`; константа `LLM_PROVIDER_KINDS` в `core/db/models.py`), `base_url` (String), `api_key_enc` (Text, NULL — ключа в базе нет), `is_enabled` (bool, default true), `last_check_at` (timestamptz NULL), `last_check_result` (Text NULL), `created_at`, `updated_at` (оба `server_default=now()`; `updated_at` — `onupdate=func.now()` в модели и явно в каждом изменении в `registry.py`).
- `llm_models`: `id`, `provider_id` (FK `llm_providers.id` `ON DELETE RESTRICT`), `model_name` (String), `label` (String), `prices` (JSONB: `input`, `input_cached`, `output`, `peak_multiplier` — USD за 1 млн токенов), `peak_hours_utc` (JSONB, `[]` — пиков нет), `json_mode` (bool, default true), `max_output_tokens` (Integer NULL), `is_enabled` (bool, default true), `note` (Text NULL), `created_at`, `updated_at`; UNIQUE `uq_llm_models_provider_model` (`provider_id`, `model_name`).
- `llm_usage.model_id` — Integer NULL, FK `llm_models.id` `ON DELETE SET NULL`, индекс `ix_llm_usage_model_id`.
- Сид: провайдер `DeepSeek` (`kind=deepseek`, `https://api.deepseek.com`, без ключа), модель `deepseek-flash` (label `DeepSeek Flash`, `json_mode=true`, `prices` = значение `settings.llm_prices`, если это JSON-объект, иначе `{"input":0.15,"input_cached":0.003,"output":0.60,"peak_multiplier":2}`; `peak_hours_utc` = `settings.peak_hours_utc`, если это массив, иначе `[[1,4],[6,10]]`). `UPDATE llm_usage SET model_id = <id> WHERE model = 'deepseek-flash'`. Ключ `settings.llm_routes` — `ON CONFLICT (key) DO NOTHING`.
- Ключи `llm_prices` и `peak_hours_utc` миграция не удаляет; после P8 их никто не читает. `downgrade`: удалить `llm_routes`, колонку `model_id`, таблицы `llm_models`, `llm_providers`.
- `READER_TABLES` не меняется: `llm_providers` (ключи) — никогда, `llm_models` — не добавляем (MCP не нужна).

### Настройка `settings.llm_routes`
`{"default": <model_id>, "extraction": id|null, "metric_run": id|null, "digest": id|null, "draft": id|null, "channel_quick": id|null, "profile": id|null}`; `null` — значит `default`. Ключи маршрутов — константа `ROUTE_KEYS` (порядок как выше) и подписи `ROUTE_LABELS`: «По умолчанию», «Извлечение», «Пересчёт метрик», «Сводка», «Черновик», «Быстрый анализ канала», «Профиль канала». `purpose` → ключ маршрута: `base_purpose(purpose)`, если он в `ROUTE_KEYS`, иначе `default` (так `ping` и неизвестные).

### Модуль `core/llm_gateway/registry.py` (новый; без `openai`, без сети, ничего не коммитит)
- `class LLMSetupError(ValueError)` — ошибка ввода и запретов, текст по-русски, без значений секретов.
- `@dataclass(frozen=True) class ResolvedModel`: `model_id`, `model_name`, `label`, `prices`, `peak_hours`, `json_mode`, `max_output_tokens`, `provider_id`, `provider_name`, `provider_kind`, `base_url`, `provider_updated_at`.
- Чтение: `llm_routes(session) -> dict` (с дефолтом: все `null`), `route_key(purpose) -> str`, `routed_model_id(session, purpose) -> int | None`, `resolve_model(session, purpose, model_id=None) -> ResolvedModel` — явный `model_id` → маршрут → `default`; модели нет, модель выключена, провайдер выключен → `LLMError` с русским текстом (имя модели/провайдера); на другую модель не переключается.
- Ключ: `provider_api_key(provider, settings) -> str | None` — расшифровка `api_key_enc` (`SecretUnreadable` → `None`); ключа в базе нет и `kind == "deepseek"` → `DEEPSEEK_API_KEY` из окружения; у `openai_compat` запасного ключа нет. `model_ready(session, model_id, settings) -> str | None` — `None`, если модель и провайдер включены и ключ читается, иначе причина по-русски. `provider_secrets(session) -> list[str]` — все читаемые ключи провайдеров (для `redact`).
- Изменение (флашат, не коммитят): `validate_base_url(raw) -> str` (только `https://`; `http://` — только хосты `localhost`, `127.0.0.1`, `host.docker.internal`; без пользователя/пароля в URL; длина ≤ 300), `create_provider(session, *, name, kind, base_url, api_key)`, `update_provider(session, provider_id, *, name, base_url)` (смена `base_url` стирает `api_key_enc`), `set_provider_key(session, provider_id, api_key)`, `set_provider_enabled(session, provider_id, enabled)`, `delete_provider(session, provider_id)` (только без моделей), `set_provider_check(session, provider_id, text, now)`, `create_model(session, *, provider_id, model_name, label, prices, peak_hours, json_mode, max_output_tokens, note)`, `update_model(session, model_id, ...)`, `set_model_enabled(session, model_id, enabled)`, `delete_model(session, model_id)` (только если нет строк `llm_usage` с этим `model_id`), `save_routes(session, routes: dict)` (все ключи из `ROUTE_KEYS`, `default` обязателен, каждая модель существует и включена). `kind` после создания не меняется. Длины: `name`, `label`, `model_name` ≤ 200, `note` ≤ 1000, ключ ≤ 500 (после `strip`, пустой ключ — ошибка).
- Запреты: выключить или удалить модель, которая есть в `llm_routes` (в т. ч. `default`), и выключить провайдера, у которого такая модель есть, — `LLMSetupError("Модель «X» назначена на задачу «Y». Сначала назначьте другую модель.")`. Веб отвечает 400.

### Шлюз
- `call_llm(..., model_id: int | None = None)`; `client=` в тестах по-прежнему подменяет SDK: с переданным `client` ключ не проверяется и не расшифровывается (включённость модели и провайдера — проверяется).
- Клиенты: `_clients: dict[tuple[int, datetime], openai.OpenAI]` по (`provider_id`, `provider_updated_at`); `get_client(model: ResolvedModel, settings) -> openai.OpenAI` — нет ключа → `LLMError("У провайдера «X» нет ключа")`, без записи в `llm_usage`.
- Порядок в `call_llm`: `resolve_model` → пик по `peak_hours` модели → `check_budget` (общий, логика не меняется) → клиент → вызов. `max_tokens` = явный или `MAX_TOKENS[...]`, затем `min(..., max_output_tokens)`, если тот задан. `extra_body.thinking` — только при `provider_kind == "deepseek"`. `response_format` — только если вызывающий просит JSON и у модели `json_mode`. JSON разбирается из текста после снятия обёртки ```` ```json … ``` ```` (`_strip_fence`); невалидный — `LLMBadResponse`, как сейчас.
- `parse_usage`: кеш — `prompt_tokens_details.prompt_cache_hit_tokens`, затем `usage.prompt_cache_hit_tokens`, затем `prompt_tokens_details.cached_tokens` (OpenAI).
- `llm_usage.model` = `model_name`, `llm_usage.model_id` = id; `LLMResult.model` = `model_name`, новое поле `LLMResult.model_id`.
- Тексты: `Ключ провайдера «X» не принят (HTTP 401)`, `Запрос отклонён провайдером «X» (HTTP …): …`; для `LLMAuthError` текст API не пишется — как сейчас. `DEFAULT_MODEL`, `BASE_URL`, `_DEFAULT_PRICES` удаляются из `client.py` (значения сида — только в миграции).
- `stats.py`: `avg_cost_per_item(session, purpose, model_id=None)` и `cache_share(...)` фильтруют по `model_id`, если он задан; `estimate_cost(session, purpose, n_posts, model_id=None)` — без `model_id` берёт `routed_model_id(session, purpose)`; нет истории — `FALLBACK_COST_*`. `model_stats(session, now, days=30) -> dict[int, dict]`: `calls`, `ok_share`, `cost`, `avg_post_cost` (только `purpose='extraction'`, ok, `items > 0`), `avg_input` (`input_tokens + cached_tokens`), `avg_output` — по успешным вызовам.

### Воркер, статус, уведомления
- `worker/main.py`: `_has_llm_key` убрать; `STEP_ROUTES = {"channel_quick": "channel_quick", "extraction": "extraction", "metric_runs": "metric_run", "digest": "digest", "profile": "profile"}`. Перед шагами в своей сессии — `model_ready` для модели каждого шага; не готов → шаг пропускается, `log.warning` один раз за процесс на пару (шаг, причина) (`_warned: set`). Сбой самой проверки (нет базы) — `log.exception`, шаги пропускаются.
- `worker_status`: поле `deepseek` остаётся (имя не меняем): `no_key` — хоть одна модель из `llm_routes` не готова (`model_ready`), `rejected` — `auth_failed`, иначе `ok`. Подписи и подсказки — «LLM», ведут в «Модели LLM» (`/llm`). `redact` получает `extra=[*known_secrets(session), *provider_secrets(session)]`.
- Новые поля статуса: `disk_free_pct` (float, 1 знак), `disk_free_gb` (float, 1 знак), `db_size_bytes` (int, `pg_database_size(current_database())`); сбой измерения — `None`, статус всё равно пишется. `build_status(..., disk_usage=shutil.disk_usage)` — подменяется в тестах.
- `core/alerts.py`: событие `disk` (в `EVENTS`, `EVENT_PATH["disk"] = "/settings"`): `disk_free_pct` — число и `< DISK_FREE_MIN_PCT` (15) → `bad`, `sig = "low"`; антиспам — общий `_plan`; «восстановлено» — есть. Тексты `deepseek`/`budget` — «LLM» вместо «DeepSeek».
- Пульс: `HEARTBEAT_PATH = "/tmp/heartbeat"`, `touch_heartbeat(path=HEARTBEAT_PATH)` (ошибки глотаются) — после сбора, после каждого шага LLM (внутри `run_llm_steps`, параметр `heartbeat: Callable[[], None]`), после `record_status`.
- `HEALTHCHECK_URL` (`core/config.py`: `healthcheck_url: SecretStr | None = None`): `ping_healthcheck(settings, status, *, client=None)` в конце `tick()` — GET `<url>` или `<url>/fail` (статус `None`, `telegram != "ok"` или `deepseek != "ok"`), таймаут 5 с; любое исключение глотается, в лог — только имя класса, URL не логируется. Значение — в `_secret_values`.

### Веб
- Раздел «Модели LLM»: `web/routes/llm.py`, страница `GET /llm` (`llm.html`), HTMX-части `_llm_providers.html`, `_llm_models.html`, `_llm_routes.html`; цели HTMX `#llm-providers`, `#llm-models`, `#llm-routes`. Пункт меню `("/llm", "Модели LLM")` в `MENU` и в группе `MENU_GROUPS` рядом с `/settings`.
- POST-роуты (все под `web/security.py`): `/llm/providers`, `/llm/providers/{id}` (имя, base_url), `/llm/providers/{id}/key`, `/llm/providers/{id}/enable`, `/llm/providers/{id}/disable`, `/llm/providers/{id}/delete`, `/llm/models`, `/llm/models/{id}`, `/llm/models/{id}/enable`, `/llm/models/{id}/disable`, `/llm/models/{id}/delete`, `/llm/models/{id}/check`, `/llm/routes`.
- Ответ: HTMX — часть с сообщением (200) или ошибкой (400, `p.status.fail`); обычная форма — 303 на `/llm` (успех) или вся страница с ошибкой (400). `LLMSetupError` и `IntegrityError` (дубль имени/модели) → `session.rollback()` + 400.
- Ключ: только `<input type="password" autocomplete="off">` без `value`; в шаблоне — «задан» / «нет» / «не читается» (пробная расшифровка, результат выбрасывается) / «из окружения» (kind `deepseek` без ключа в базе и `DEEPSEEK_API_KEY` задан).
- Цены и пики модели: `parse_prices` и `parse_peak_hours` из `web/routes/settings.py` (те же сообщения); `max_output_tokens` — пусто или целое 1…1 000 000.
- Выбор модели в пробных прогонах: `model_choices(session, purpose) -> (list[(id, label)], selected_id)` в `web/routes/llm.py` (только включённые модели; выбрана назначенная на `base_purpose`). Поле формы `model_id: int | None = Form(None)`; задано — модель проверяется (`resolve_model`, ошибка → 400) и в ядро уходит `functools.partial(llm, model_id=model_id)`; не задано — как раньше (`llm` без изменений, фейки тестов не ломаются). В результате — «Модель: <label> (<model_name>)» и цена.
- Тексты ошибок роутов: «Месячный лимит расходов на LLM исчерпан.», «Ошибка обращения к LLM: …».

### Ops
- `ops/backup.sh`, `ops/restore-check.sh`, `ops/deploy.sh` — bash, `set -euo pipefail`, запуск из корня репозитория (`cd "$(dirname "$0")/.."`). `.env` скрипты не читают: `pg_dump`/`pg_restore` выполняются внутри контейнера через `sh -c '... -U "$POSTGRES_USER" -d "$POSTGRES_DB"'`; дамп пишется в файл внутри контейнера и забирается `docker compose cp` (без перенаправления двоичного потока).
- Переменные скриптов (не из `.env`): `HC_BACKUP_URL`, `HC_RESTORE_URL` (нет — без пингов; пинг — `curl -fsS -m 10 --retry 3 … || true`), `BACKUP_REMOTE` (по умолчанию `remote:geo-backups/`; пустое значение — загрузка пропускается с сообщением, для проверки на ПК), `KEEP_LOCAL_DAYS=7`, `KEEP_REMOTE_DAYS=60`, `HEALTH_URL=http://127.0.0.1:8000/health`.
- `backups/` — в `.gitignore` и `.dockerignore`.

## Допущения
- **Модель без ключа и `client=`.** В тестах с подставным `client` ключ не проверяется — иначе все тесты шлюза зависят от `DEEPSEEK_API_KEY` в контейнере.
- **Воркер и несколько моделей.** Не готова модель одного шага — пропускается только этот шаг (а не все шаги LLM); статус `deepseek = no_key`, если не готова хоть одна назначенная модель.
- **Ollama и подобные без ключа.** У `openai_compat` ключ обязателен (SDK `openai` требует непустой `api_key`); для локального Ollama вводится любая строка. Это пишется в `docs/CHECKLIST.md`.
- **`kind` провайдера** после создания не меняется (смена `kind` поменяла бы источник ключа). Сменить — удалить и создать заново.
- **Между пунктами 2 и 3** формы «Цены» и «Часы пик» на `/settings` ещё видны, но шлюз их уже не читает (берёт цены модели). Пункт 3 их убирает; правка цен между пунктами ни на что не влияет.
- **Пробная оценка цены.** Оценка на странице пробного прогона считается по назначенной модели; при выборе другой модели в select оценка не пересчитывается (без JS). Настоящая цена показывается в результате.
- **`HEALTHCHECK_URL` и `flood_wait`.** По постановке `/fail` — если Telegram или LLM не «ok»; `flood_wait` тоже даёт `/fail` (это видно во внешнем мониторе, сам воркер работает).
- **Healthcheck воркера** — `python -c` по `os.path.getmtime('/tmp/heartbeat')` (файла нет → unhealthy после `start_period`), `interval: 60s`, `timeout: 10s`, `retries: 3`, `start_period: 120s`.
- **Имя проекта compose `geo`.** Не задаём `name:` в `docker-compose.yml` (на ПК проект называется `analytics`, смена имени создала бы новый том `pgdata` без данных). `docs/DEPLOY.md` клонирует репозиторий в `/opt/geo`, поэтому на сервере проект — `geo` и фильтр cron `label=com.docker.compose.project=geo` работает.
- **Хранение копий.** На сервере удаляются `backups/geo-*.dump` старше 7 дней (`find -mtime +7 -delete`), во внешнем — `rclone delete --min-age 60d`.
- **Диск** — `shutil.disk_usage('/')` внутри контейнера воркера (overlay на диске хоста; для VPS с одним диском это и есть диск сервера).
- **MCP** не получает новых таблиц.

## Чего не делать
- Автоматическое переключение на другую модель при сбоях, не-OpenAI-совместимые API, новые зависимости, логин в админке, автодеплой и CI.
- Переименование поля статуса `deepseek` и события `deepseek` в коде (только подписи и тексты).
- Удаление ключей `llm_prices`, `peak_hours_utc` из базы; удаление `DEEPSEEK_API_KEY` из окружения.
- `name:` в `docker-compose.yml`; публикация порта 8000 наружу.
- Чтение `.env`, `secrets/`, `*.session`, `web/static/*.min.js`; скрипты `ops/` тоже не читают `.env`.
- Настоящие вызовы LLM из тестов и подзадач (кроме шагов СТОП, которые делает автор).

## Пункт 1. Эксплуатация: пульс, логи, диск, бэкапы, деплой
Результат: воркер обновляет `/tmp/heartbeat` и становится `unhealthy`, если завис; при заданном `HEALTHCHECK_URL` пингует внешний монитор; логи всех контейнеров ротируются; при свободном месте < 15% приходит срочное уведомление, в «Состоянии системы» видны диск и размер базы; есть скрипты бэкапа, проверки восстановления и деплоя и инструкция `docs/DEPLOY.md`.
Проверка пункта: все тесты и линтер зелёные; после пересборки `docker compose ps` показывает `worker` `healthy`; на `/settings` есть строки «Диск» и «Размер базы»; `ops/backup.sh` и `ops/restore-check.sh` отработали на ПК.

- [x] 1.1 Пульс воркера и `HEALTHCHECK_URL`
  Файлы: `worker/main.py`, `core/config.py`, `core/worker_status.py` (`_secret_values`), `.env.example`, тесты `tests/test_worker_health.py` (новый).
  Что сделать: по «Общим решениям» (Пульс, `HEALTHCHECK_URL`). `touch_heartbeat` — `Path(path).touch()` в `try`; в `tick()` — после сбора, после `record_status`; в `run_llm_steps` — параметр `heartbeat` (по умолчанию `touch_heartbeat`), вызывается после каждого шага (и при исключении шага). `ping_healthcheck` — `httpx.get` (или `client.get`) с `timeout=5`; `HEALTHCHECK_URL` в `.env.example` пустым с комментарием по-русски. Тесты: `touch_heartbeat` в `tmp_path` создаёт и обновляет mtime, на недоступном пути не бросает; `run_llm_steps` зовёт `heartbeat` после каждого шага, в том числе упавшего; `ping_healthcheck` через `httpx.MockTransport`: ok → путь без `/fail`, `telegram="no_account"` / `deepseek="no_key"` / статус `None` → `/fail`; исключение транспорта не пробрасывается и URL не попадает в лог (`caplog`); без URL запросов нет; `redact` прячет значение `HEALTHCHECK_URL`.
  Готово, когда: новые тесты, все тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` «Тик воркера» (пульс, пинг в конце тика), «Состояние системы» (`HEALTHCHECK_URL` в списке секретов `redact`); корневой `CLAUDE.md` — `HEALTHCHECK_URL` в списке переменных окружения правила 2.

- [x] 1.2 docker-compose: healthcheck воркера, ротация логов; `backups/` в ignore
  Файлы: `docker-compose.yml`, `.gitignore`, `.dockerignore`.
  Что сделать: YAML-якорь `x-logging: &default-logging` (`driver: json-file`, `options: {max-size: "10m", max-file: "5"}`) и `logging: *default-logging` во всех сервисах (`db`, `web`, `worker`, `mcp`). У `worker` — `healthcheck` из «Допущений». `backups/` — в оба ignore-файла. Порт `127.0.0.1:8000:8000` не трогать.
  Готово, когда: `docker compose config` без ошибок; `docker compose up -d --build`; через ~2 мин `docker compose ps` показывает `worker` `(healthy)`; `docker inspect` у любого контейнера показывает `LogConfig` с `max-size 10m`.
  Документация: `docs/ARCHITECTURE.md` «Тик воркера» — строка про healthcheck воркера (30 мин); `web/CLAUDE.md`, «Ловушки» про compose — без изменений.

- [x] 1.3 Событие `disk`, строки «Диск» и «Размер базы»
  Файлы: `core/worker_status.py`, `core/alerts.py`, `web/routes/settings.py` (`system_state`), `tests/test_worker_status.py`, `tests/test_alerts.py`, `tests/test_web_settings.py`.
  Что сделать: по «Общим решениям» (новые поля статуса, событие `disk`). Текст: «Мало места на диске сервера: свободно N% (M ГБ). Освободите место: старые бэкапы, `docker image prune`.» + ссылка; «Восстановлено: на диске снова достаточно места.». `system_state`: строка «Диск» — «свободно N% (M ГБ)», `ok` при ≥ 15%, тон `warn` ниже; «Размер базы» — в МБ/ГБ, без тона; у старого статуса без полей строк нет. Тесты: `build_status` с подменённым `disk_usage` пишет поля, сбой `disk_usage` → `None`; `db_size_bytes > 0` на тестовой базе; `evaluate`: 14.9% → bad, 15% → ok, `None` → ok; антиспам (повтор не раньше 6 ч, «восстановлено»); `/settings` показывает обе строки.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` «Состояние системы» (поля), «Срочные уведомления» (`disk`).

- [x] 1.4 `ops/backup.sh` и `ops/restore-check.sh`
  Файлы: `ops/backup.sh`, `ops/restore-check.sh` (новые), `.gitattributes` (новый или дополнить: `*.sh text eol=lf`, иначе на Windows скрипты получат CRLF).
  Что сделать: по «Общим решениям» (Ops).
  - `backup.sh`: пинг `start` → `docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/geo.dump'` → `docker compose cp db:/tmp/geo.dump backups/geo-<UTC %Y%m%dT%H%M%SZ>.dump` → удалить файл в контейнере → проверка `-s` (пустой → ошибка) → `rclone copy` файла в `$BACKUP_REMOTE` (если не пусто) → удаление локальных старше `KEEP_LOCAL_DAYS` и удалённых старше `KEEP_REMOTE_DAYS` (`rclone delete --min-age`) → пинг `ok`. `trap` на ERR: пинг `/fail` и код 1.
  - `restore-check.sh`: последний `backups/geo-*.dump` (нет — ошибка); `docker run -d --rm --name geo-restore-check-<pid> -e POSTGRES_PASSWORD=<случайный> postgres:16`; ждать `pg_isready` до 60 с; `docker cp` дампа в контейнер; `pg_restore --no-owner --no-privileges -d postgres`; `SELECT count(*) FROM posts` > 0; `trap` на EXIT удаляет контейнер; пинги `HC_RESTORE_URL` (`/start`, ok, `/fail`).
  В Git Bash контейнерные пути — с `MSYS_NO_PATHCONV=1` внутри скриптов (безвредно на Linux).
  Готово, когда: `bash -n` обоих скриптов без ошибок; на ПК в Git Bash `BACKUP_REMOTE= bash ops/backup.sh` создаёт непустой `backups/geo-*.dump`, код 0; `bash ops/restore-check.sh` — код 0 и печатает число постов; временный контейнер удалён (`docker ps -a` его не показывает); `git status` не показывает `backups/`.
  Документация: нет (описание — в 1.5).

- [x] 1.5 `ops/deploy.sh` и `docs/DEPLOY.md`
  Файлы: `ops/deploy.sh` (новый), `docs/DEPLOY.md` (новый), `README.md`, корневой `CLAUDE.md`.
  Что сделать: `deploy.sh`: `bash ops/backup.sh` → `git pull --ff-only` → `docker compose up -d --build` → `docker image prune -f` → цикл до 90 с `curl -fsS $HEALTH_URL`; не дождались — сообщение и код 1. `docs/DEPLOY.md` по-русски — всё из пункта 6 постановки: требования (2 vCPU / 4 ГБ / 40+ ГБ, ЕС); Ubuntu 24.04: пользователь `deploy` с uid 1000, вход только по ключу (`PasswordAuthentication no`, `PermitRootLogin no`), ufw — только SSH, unattended-upgrades с `Automatic-Reboot "true"` и `Automatic-Reboot-Time "23:30"` (UTC), swap 2 ГБ, Docker из официального репозитория (`docker-ce`, `docker-compose-plugin`), ротация логов (уже в compose — сослаться); клон в `/opt/geo` через deploy key (только чтение); `.env` (`chmod 600`; при переносе — прежние `POSTGRES_*` и `SECRETS_KEY`, иначе секреты в базе не прочитаются); `chown 1000:1000 secrets core/db/migrations/versions`; перенос базы с ПК: `pg_dump -Fc` внутри контейнера + `docker compose cp`, предупреждение «не `>` в PowerShell (UTF-16 портит дамп)», на сервере `docker compose up -d db` → `cp` → `pg_restore --no-owner --no-privileges --clean --if-exists` → `up -d`; предупреждение «никогда не запускать воркер одновременно на ПК и на сервере с одной сессией Telegram» (перед стартом сервера — `docker compose stop worker` на ПК); доступ к админке — SSH-туннель `ssh -N -L 8001:127.0.0.1:8000 deploy@<host>` (`ADMIN_URL=http://127.0.0.1:8001`) или `tailscale serve` (`ADMIN_URL=https://geo.<tailnet>.ts.net`); почему нельзя публиковать порт 8000 наружу (Docker пишет свои правила iptables в обход ufw; авторизации нет); cron (`crontab -e` пользователя `deploy`, время UTC): бэкап `0 23 * * *`, restore-check `30 3 * * 0`, `*/5 * * * * docker ps -q -f health=unhealthy -f label=com.docker.compose.project=geo | xargs -r docker restart`, переменные `HC_*` в начале crontab; rclone (`rclone config`, remote с именем `remote`); пример `.mcp.json` с сервером `geo-prod`: `ssh -T deploy@<host> "cd /opt/geo && docker compose --profile tools run --rm -T mcp"`; `HEALTHCHECK_URL` (healthchecks.io); чек-лист первого запуска (≈10 пунктов: `ps` healthy, `/health` через туннель, «Состояние системы» без красного, тестовое уведомление, `ops/backup.sh` + `restore-check.sh` вручную, пинги дошли, воркер на ПК остановлен). Ссылка на `docs/DEPLOY.md` — в `README.md` и в корневом `CLAUDE.md` (раздел «Где что читать» и «Структура»: `ops/`).
  Готово, когда: `bash -n ops/deploy.sh` без ошибок; `docs/DEPLOY.md` покрывает каждый пункт из «Что сделать» (проверить по списку в отчёте); ссылки есть в обоих файлах.
  Документация: `README.md`, корневой `CLAUDE.md` (сама подзадача).

## Пункт 2. Таблицы, миграция и шлюз (интерфейс не меняется)
Результат: провайдеры и модели — в базе; шлюз выбирает модель по задаче или явному `model_id`, берёт её цены, пики, ключ, параметры; работает на засеянной модели DeepSeek с ключом из `.env`, как раньше.
Проверка пункта: все тесты и линтер зелёные; миграции применяются на чистой базе и на копии рабочей; после `docker compose up -d --build` воркер работает (в логах нет «LLM steps are skipped», новые строки `llm_usage` с `model_id`).

- [x] 2.1 Миграция 0016 и модели
  Файлы: `core/db/migrations/versions/0016_llm_models.py`, `core/db/models.py` (`LlmProvider`, `LlmModel`, `LlmUsage.model_id`, `LLM_PROVIDER_KINDS`), `tests/test_models.py`.
  Что сделать: по «Общим решениям» (Таблицы). Образец шапки — `0015_draft_publishing.py`; ключ настроек — `ON CONFLICT DO NOTHING` (образец `0004_llm_usage.py`). Тесты: сид на чистой базе (провайдер, модель, `llm_routes.default` = id модели, остальные `null`); CHECK `kind`; уникальность имени провайдера и пары (провайдер, model_name); FK `RESTRICT` (провайдер с моделью не удаляется); `SET NULL` у `llm_usage.model_id`; на `temp_database()`: `upgrade 0015` → строки `llm_usage` с `model='deepseek-flash'` и другой моделью + свои `llm_prices`/`peak_hours_utc` → `upgrade head` → у первой `model_id` проставлен, у второй `NULL`, цены и пики модели взяты из настроек; с повреждённым `llm_prices` (строка) — запасные цены; `downgrade 0015` убирает таблицы, колонку, `llm_routes`, а `llm_prices` остаётся; снова `head`.
  Готово, когда: тесты `tests/test_models.py` и все тесты зелёные, линтер зелёный.
  Документация: `docs/ARCHITECTURE.md` «Миграции» (строка 0016, цепочка до 0016), «Настройки» (`llm_routes`; у `llm_prices`, `peak_hours_utc` — «после 0016 не читаются»); `core/db/CLAUDE.md` (последняя миграция 0016, новые уникальные и FK в «Идемпотентность держится на индексах»).

- [x] 2.2 `core/llm_gateway/registry.py`
  Файлы: `core/llm_gateway/registry.py` (новый), `core/llm_gateway/__init__.py` (экспорт `LLMSetupError`, `resolve_model`), `tests/test_llm_registry.py` (новый).
  Что сделать: всё из «Общих решений» (Модуль registry). Шифрование ключа — `core.secrets_box.encrypt`/`decrypt` (как `create_bot`/`bot_token` в `core/telegram_setup.py`). Тесты: `resolve_model` — явный id, маршрут по `purpose` и по `*_trial` (`extraction_trial` → `extraction`), `null` → default, `ping` → default; выключенная модель / выключенный провайдер / несуществующий id → `LLMError`; `provider_api_key`: ключ из базы, `kind=deepseek` без ключа → из окружения (подменить `Settings`), `openai_compat` без ключа → `None`, нечитаемый шифротекст → `None`; `validate_base_url` (https ок; `http://localhost:11434/v1`, `http://127.0.0.1`, `http://host.docker.internal` ок; `http://example.com`, `ftp://`, `https://user:pass@host`, пустой, длинный → `LLMSetupError`); `update_provider` со сменой `base_url` стирает ключ, без смены — нет; `updated_at` меняется при каждом изменении; запреты: выключить/удалить назначенную модель (в т. ч. default), выключить провайдера назначенной модели, удалить провайдера с моделями, удалить модель с историей `llm_usage`; `save_routes` (без default, выключенная модель, неизвестная → ошибка); `provider_secrets` возвращает ключи и пропускает нечитаемые; ключ не встречается в тексте ни одной `LLMSetupError`.
  Готово, когда: новые тесты, все тесты и линтер зелёные.
  Документация: `core/llm_gateway/CLAUDE.md` — точка входа `registry.py` и её инварианты (не коммитит, ключ только шифротекстом, смена `base_url` стирает ключ, запасной ключ окружения только для `deepseek`).

- [x] 2.3 `call_llm` по модели
  Файлы: `core/llm_gateway/client.py`, `tests/test_llm_client.py`.
  Что сделать: всё из «Общих решений» (Шлюз). Существующие тесты, которые пишут `llm_prices`/`peak_hours_utc` в `settings`, переписать на цены и пики модели (сидовой или созданной в тесте через `registry`). Новые тесты (на `FakeClient`): маршрут по `purpose` и `default`; явный `model_id` важнее маршрута; выключенная модель / провайдер → `LLMError`, `FakeClient.calls` пуст, строки `llm_usage` нет; без `client` и без ключа → `LLMError` без записи (подменить `get_client`-путь: `openai_compat` без ключа); цены и пики берутся у модели (модель без пиков: `backfill` в 2:00 UTC не откладывается); `extra_body.thinking` есть у `deepseek` и нет у `openai_compat`; `json_mode=false` у модели → нет `response_format`, ответ в обёртке ```` ```json ```` разбирается, мусор → `LLMBadResponse`; кеш из `prompt_tokens_details.cached_tokens`; `max_output_tokens` модели уменьшает `max_tokens`; `llm_usage.model`/`model_id` и `LLMResult.model`/`model_id`; текст `LLMAuthError` содержит имя провайдера и не содержит текста API; кеш клиентов: смена `updated_at` провайдера даёт новый клиент (проверить через подмену `openai.OpenAI` фабрикой-фейком, без сети).
  Готово, когда: `tests/test_llm_client.py`, все тесты и линтер зелёные.
  Документация: `core/llm_gateway/CLAUDE.md` — переписать инварианты «Модель одна» (→ модель по маршруту), «thinking передаётся всегда» (→ только `deepseek`), JSON-режим (→ по `json_mode` модели, иначе снятие обёртки), ловушку «нет `DEEPSEEK_API_KEY`» (→ нет ключа у провайдера); `docs/ARCHITECTURE.md` «Шлюз LLM» — выбор модели, цены и пики модели, бюджет общий, таблица исключений (`LLMError` — «нет ключа у провайдера модели»).

- [x] 2.4 Статистика и оценка по модели
  Файлы: `core/llm_gateway/stats.py`, `tests/test_llm_stats.py`.
  Что сделать: `avg_cost_per_item`, `cache_share`, `estimate_cost` с `model_id`; `model_stats(session, now, days=30)` — по «Общим решениям». Импорт `routed_model_id` из `registry` (без циклического импорта: `registry` не импортирует `stats`). Тесты: история двух моделей — оценка по назначенной на задачу и по явному `model_id`; нет истории у модели → `FALLBACK_COST_*` даже при истории другой; `model_stats` — вызовы, доля ok, расход, средняя цена поста извлечения, средние токены; строки старше 30 дней не входят; модель без вызовов отсутствует в словаре.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` «Шлюз LLM», абзац «Оценка в админке» (по модели задачи).

- [x] 2.5 Воркер, статус и уведомления по моделям
  Файлы: `worker/main.py`, `core/worker_status.py`, `core/alerts.py`, тесты воркера (найти `grep -rln "run_llm_steps\|_has_llm_key" tests`), `tests/test_worker_status.py`, `tests/test_alerts.py`.
  Что сделать: по «Общим решениям» (Воркер, статус, уведомления). `run_llm_steps(settings, session_factory, steps=None, heartbeat=...)` сохраняет сигнатуру из 1.1. `_deepseek_code(settings, session, auth_failed)` — по `model_ready` моделей из `llm_routes`. `DEEPSEEK_LABELS`: `no_key` → «модель не готова (нет ключа или выключена)». Тексты `core/alerts.py`: «Ключ LLM не принят…», «Месячный бюджет LLM исчерпан…», «Восстановлено: ключ LLM снова принимается.», ссылка для `deepseek` — `/llm`. Тесты: шаг с готовой моделью идёт, шаг с моделью без ключа пропускается, предупреждение одно за процесс; сидовая модель + `DEEPSEEK_API_KEY` → все шаги идут; `build_status` — `deepseek=no_key`, если у модели маршрута `extraction` (не default) нет ключа; ключ провайдера в тексте ошибки шага заменён на `***`; тексты уведомлений без «DeepSeek».
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` «Тик воркера» (вместо «Без `DEEPSEEK_API_KEY`…» — проверка моделей по шагам), «Состояние системы» (`deepseek` = состояние LLM, `provider_secrets` в `redact`), «Срочные уведомления» (тексты, ссылка `/llm`).

- [x] 2.6 Тексты «DeepSeek» в админке
  Файлы: `web/routes/channels.py`, `digests.py`, `drafts.py`, `metrics.py`, `posts.py`, `prompts.py`, `settings.py` (`system_state`: подпись «LLM», `DEEPSEEK_HINTS` → «Проверьте ключ и включённость назначенных моделей в разделе «Модели LLM» (/llm)»), `web/templating.py` (баннер бюджета), тесты, которые проверяют эти строки (`grep -rn "DeepSeek" tests`).
  Что сделать: заменить тексты на «Месячный лимит расходов на LLM исчерпан.» и «Ошибка обращения к LLM: …»; поправить тесты. Логику не трогать. Найти все места: `grep -rn "DeepSeek" web core --include=*.py --include=*.html` (комментарии про кеш DeepSeek в `core/extraction/build.py` — оставить).
  Готово, когда: `grep -rn "DeepSeek" web` находит только комментарии; тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` — тексты в таблице исключений «Шлюз LLM».

## Пункт 3. Раздел «Модели LLM»
Результат: на `/llm` автор добавляет провайдеров и модели, меняет ключ, включает и выключает, удаляет (по правилам), видит статистику за 30 дней, назначает модели на задачи, проверяет модель платным пингом; на `/settings` нет «Цен» и «Часов пик», в последних вызовах видна модель.
Проверка пункта: тесты и линтер зелёные; страница `/llm` открывается, сидовая модель DeepSeek видна и назначена по умолчанию; ключ нигде не выводится.

- [x] 3.1 Страница `/llm`: провайдеры
  Файлы: `web/routes/llm.py` (новый), `web/app.py` (роутер), `web/templating.py` (меню), `web/templates/llm.html`, `web/templates/_llm_providers.html` (новые), `tests/test_web_llm.py` (новый), `tests/test_web_ui.py` (дымовой тест: `/llm`).
  Что сделать: страница с тремя картами (провайдеры; модели и назначения — заглушки-части, которые наполнят 3.2 и 3.3); таблица провайдеров (имя, тип, base_url, ключ — состояние из «Общих решений», вкл/выкл, последняя проверка через `local_dt` и текст); формы «Добавить» (имя, тип select, base_url, ключ), «Изменить» (имя, base_url; подсказка «смена адреса сотрёт ключ»), «Заменить ключ», «Включить/Выключить», «Удалить» (`hx-confirm` — только на кнопке удаления в строке). Роуты и ответы — по «Общим решениям» (Веб), функции — из `registry`. Образец HTMX-частей и ответов — `web/routes/dev.py` + `_dev_bots.html`. Тесты (`client` как в `tests/test_web_dev.py`): добавить провайдера (ключ зашифрован в базе: `api_key_enc != ключ`), ключ не встречается ни в одном ответе (страница, частичный ответ, ответ с ошибкой валидации, у которой форма вернула ввод — поле ключа без `value`); смена base_url стирает ключ; `http://evil.example` → 400; удаление провайдера с моделью → 400; выключение провайдера назначенной модели → 400 «Сначала назначьте другую модель»; дубль имени → 400; POST с чужим `Origin` → 403.
  Готово, когда: тесты (включая дымовой) и линтер зелёные.
  Документация: `web/CLAUDE.md` — точка входа `routes/llm.py`, инвариант «ключи провайдеров в шаблоны не попадают».

- [x] 3.2 Модели и статистика
  Файлы: `web/routes/llm.py`, `web/templates/_llm_models.html` (новый), `web/templates/llm.html`, `tests/test_web_llm.py`.
  Что сделать: таблица моделей (название, провайдер, model_name, цены через `fmt_num`, пики «1-4, 6-10» или «нет», json_mode, max_output_tokens, вкл/выкл, «где используется» — подписи `ROUTE_LABELS` по `llm_routes`) + статистика `model_stats` (вызовов, доля ok в %, расход через `usd`, средняя цена поста извлечения, средний вход/выход); формы «Добавить» (провайдер из списка, model_name, label, 4 цены, часы пик, json_mode checkbox, max_output_tokens, note), «Изменить» (те же поля; в `<details>` у строки), «Включить/Выключить», «Удалить». Разбор — `parse_prices`, `parse_peak_hours` из `web/routes/settings.py` (значения — из их словарей `llm_prices`/`peak_hours_utc`). Тесты: добавить и изменить модель; цена 0 у `output` → 400 с текстом `parse_prices`; пики «4-1» → 400; удалить модель без истории — ок, с историей → 400 «только выключить»; выключить назначенную → 400; статистика на странице для модели с вызовами.
  Готово, когда: тесты и линтер зелёные.
  Документация: нет (покрыто 3.1 и 4.4).

- [x] 3.3 Назначения и кнопка «Проверить»
  Файлы: `web/routes/llm.py`, `web/templates/_llm_routes.html` (новый), `web/templates/_llm_models.html`, `tests/test_web_llm.py`.
  Что сделать: форма назначений — select на каждый ключ `ROUTE_KEYS` (для `default` — только модели; для остальных — первая опция «как по умолчанию» = `null`), в списках только включённые модели; `POST /llm/routes` → `save_routes` одной транзакцией (образец — `apply` в `web/routes/settings.py`), ошибка ничего не меняет. Кнопка «Проверить» у модели (`button.paid`, `hx-confirm` «Платный вызов…»): `llm(session, purpose="ping", priority="daily", system=…, user=…, json_mode=True, max_tokens=50, model_id=…)` через `LlmDep` (тексты `SYSTEM`/`USER` — из `core/llm_gateway/ping.py`); результат «ок: <model_name>, $<цена>» или текст ошибки (через `redact` с `provider_secrets`) → `set_provider_check` + `commit` (после `rollback` при ошибке); ответ — часть моделей с результатом. Тесты: сохранить назначения (в `llm_routes` id), выключенная модель в форме → 400 и ничего не изменилось; «Проверить» с фейковым `llm` — передан `model_id`, `max_tokens=50`, `purpose="ping"`; `LLMAuthError` → результат в `last_check_result`, без ключа; `BudgetExceeded` → 400.
  Готово, когда: тесты и линтер зелёные.
  Документация: нет.

- [x] 3.4 `/settings`: убрать цены и пики, модель в последних вызовах
  Файлы: `web/routes/settings.py`, `web/templates/settings.html`, `web/templates/_settings_forms.html`, `tests/test_web_settings.py`.
  Что сделать: убрать `prices` и `peak` из `SECTIONS`, роуты `save_prices`, `save_peak`, ветки `section_form`; `parse_prices`, `parse_peak_hours`, `PRICE_FIELDS` оставить (их зовёт `/llm`). На месте секций — строка «Цены и часы пик — в карточке модели: «Модели LLM» (/llm)». В таблице «Последние вызовы» — колонка «Модель» (`llm_usage.model`). Тесты: старые тесты цен/пиков перенести на чистые функции или удалить (роутов нет → POST 404/405), колонка модели видна; бюджет сохраняется как раньше.
  Готово, когда: тесты и линтер зелёные; `grep -rn "llm_prices\|peak_hours_utc" core web` находит только миграции/комментарии (и `parse_*`, возвращающие эти ключи-словари).
  Документация: `docs/ARCHITECTURE.md` «Настройки» (кто пишет `llm_prices`/`peak_hours_utc` — никто), «Шлюз LLM» (границы ввода цен — форма модели); `web/CLAUDE.md` при необходимости.

- [ ] 3.5 **СТОП.** Проверка автором: вторая модель
  Что сделать автору: `docker compose up -d --build`; открыть `http://127.0.0.1:8000/llm`; убедиться, что DeepSeek виден, ключ — «из окружения»; добавить второго провайдера (например, OpenRouter: `https://openrouter.ai/api/v1`, тип «OpenAI-совместимый», свой ключ) и модель (точное имя модели у провайдера, цены с сайта провайдера за 1 млн токенов, часы пик пусто, json_mode — по документации провайдера); нажать «Проверить» у обеих моделей (два платных вызова по ~$0.0001); назначить новую модель на «Быстрый анализ канала» или «Профиль канала» и через тик посмотреть строки в «Последних вызовах» (`/settings`); вернуть назначение, если нужно. Попробовать выключить назначенную модель — должна быть ошибка. Убедиться, что ключ нигде не виден (страница, «Последняя проверка», «Состояние системы»).
  Готово, когда: автор подтвердил или прислал замечания.

## Пункт 4. Пробные прогоны с выбором модели, `ping --model`, документация
Результат: в пробных прогонах промптов (извлечение, сводка, профиль, черновик) и метрики есть select «Модель» (по умолчанию — назначенная), в результате видны модель и цена; `python -m core.llm_gateway.ping --model <id>`; документация и чек-лист описывают работу с моделями.
Проверка пункта: тесты и линтер зелёные; на пробном прогоне видны select и подпись модели.

- [x] 4.1 Выбор модели: пробный прогон извлечения и метрики
  Файлы: `web/routes/llm.py` (`model_choices`, `trial_llm(session, llm, model_id) -> (llm, ResolvedModel)`), `web/routes/prompts.py` (только `trial` и его `_render_trial`), `web/routes/metrics.py` (`trial_run` и его `_render_trial`), шаблоны `_prompt_trial.html`, `_metric_trial.html` и формы пробного прогона в `prompt.html`/`metric.html` (найти `grep -n "trial" web/templates/*.html`), `tests/test_web_prompts.py`, `tests/test_web_metrics.py`.
  Что сделать: по «Общим решениям» (Веб, выбор модели). Select «Модель» в форме прогона; оценка цены — `estimate_cost(..., model_id=выбранной по умолчанию)`. В результате — «Модель: label (model_name)» и цена. Тесты: без `model_id` фейк вызван без него (как раньше); с `model_id` фейк получил `model_id`; выключенная или несуществующая модель → 400, вызова нет; в результате подпись модели; select содержит только включённые модели, выбрана назначенная.
  Готово, когда: тесты и линтер зелёные.
  Документация: нет (4.4).

- [x] 4.2 Выбор модели: пробные прогоны сводки, профиля, черновика
  Файлы: `web/routes/prompts.py` (`trial/digest`, `trial/profile`, `trial/draft`), шаблоны `_prompt_trial_digest.html`, `_prompt_trial_profile.html`, `_prompt_trial_draft.html` и их формы, `tests/test_web_prompts.py`.
  Что сделать: то же, что в 4.1, через `model_choices`/`trial_llm` (purpose `digest_trial`, `profile_trial`, `draft_trial`). Если результат сейчас не показывает цену — добавить (`usd`).
  Готово, когда: тесты и линтер зелёные.
  Документация: нет.

- [x] 4.3 `ping --model`
  Файлы: `core/llm_gateway/ping.py`, `tests/test_llm_ping.py`.
  Что сделать: `argparse` с `--model <id>` (int); без него — `default`; `call_llm(..., model_id=…)`; печатать «Модель: label (model_name), провайдер X». Неизвестный или выключенный id → сообщение и код 1. Тесты с фейковым `client`: без параметра — сидовая модель; `--model` другой созданной модели — в `llm_usage.model_id` её id; несуществующий id → код 1.
  Готово, когда: тесты и линтер зелёные.
  Документация: `core/llm_gateway/CLAUDE.md` (точка входа `ping.py`).

- [x] 4.4 Документация
  Файлы: корневой `CLAUDE.md`, `docs/CHECKLIST.md`, `web/CLAUDE.md`, `docs/ARCHITECTURE.md`, `core/llm_gateway/CLAUDE.md`, `README.md`.
  Что сделать: корневой `CLAUDE.md` — «Что это» (LLM — по выбору автора), стек («LLM: OpenAI-совместимые API через SDK `openai`, по умолчанию DeepSeek — только через `core/llm_gateway`»), правило 1 («Вызовы LLM — только через `core/llm_gateway`; режим размышления — только у провайдера `deepseek` и только явным параметром»), правило 2 (ключи провайдеров LLM — в базе зашифрованными; `DEEPSEEK_API_KEY` — запасной ключ провайдера типа `deepseek`), структура (`registry.py`, `web/routes/llm.py`, `ops/`); `docs/CHECKLIST.md` — раздел «Модели LLM»: добавить провайдера и модель (где взять model_name и цены, Ollama — любой ключ и `http://host.docker.internal:11434/v1`), «Проверить», назначить, сравнить в пробном прогоне на одних постах (режим выборки «последние», та же выборка, разные модели, сравнить цену и качество); `web/CLAUDE.md` — раздел «Модели LLM» и select модели в пробных прогонах; финальная сверка: `grep -rn "DeepSeek\|DEEPSEEK" docs CLAUDE.md core/*/CLAUDE.md web/CLAUDE.md` — каждое упоминание либо про провайдера DeepSeek как пример/запасной ключ, либо исправлено. Копию постановки (текст `/task P8`) — в раздел «Отчёт» плана.
  Готово, когда: сверка выполнена (список оставленных упоминаний — в отчёте); линтер и тесты зелёные.
  Документация: сама подзадача.

- [ ] 4.5 **СТОП.** Проверка автором: сравнение моделей
  Что сделать автору: `docker compose up -d --build`; на `/prompts` открыть активную версию извлечения → «Пробный прогон» на одном канале, 10 постов, модель DeepSeek; затем тот же канал и режим — вторая модель; сравнить цену в результате и качество (итоги, утверждения, цитаты). То же для пробного прогона метрики (`/metrics/<id>`). На `/llm` убедиться, что статистика моделей выросла. Решить, на какие задачи назначить вторую модель. По желанию — `docker compose exec -T web python -m core.llm_gateway.ping --model <id>`.
  Готово, когда: автор подтвердил или прислал замечания.

## Готово, когда (весь план)
- Все подзадачи отмечены (СТОП — подтверждены автором); тесты и линтер зелёные; `alembic upgrade head` на чистой базе и `downgrade 0015` → `upgrade head` проходят (тесты миграций).
- Ключи провайдеров нигде не выводятся: страницы, частичные ответы, ошибки, `worker_status`, `llm_usage.error`, логи (тесты 2.2, 2.5, 3.1, 3.3).
- Шлюз не переключается на другую модель сам; бюджет общий.
- `worker` в `docker compose ps` — `healthy`; логи ротируются; `ops/backup.sh` и `ops/restore-check.sh` проверены на ПК; `docs/DEPLOY.md` есть и на него ссылаются `README.md` и `CLAUDE.md`.
- Документация обновлена (ARCHITECTURE, CLAUDE.md корня и папок, CHECKLIST).

## Отчёт
`/auto` в конце каждого пункта и в конце плана пишет сюда:
- подзадачи → коммиты (хеш, заголовок);
- что проверено: команды (сборка, тесты, линтер, `bash -n`, запуски `ops/`) и результат (число тестов);
- что упрощено относительно постановки и почему;
- сомнения и вопросы автору;
- для СТОП-подзадач — что именно ждёт автора.

### Итоги /auto (2026-11-13)
**Подзадачи → коммиты**
История ветки свёрнута в 4 коммита по пунктам (после слияния; хеши отдельных подзадач больше не действуют):
- «P8.1: эксплуатация» — подзадачи 1.1–1.5 (и файл плана)
- «P8.2: таблицы, миграция 0016 и шлюз» — 2.1–2.6
- «P8.3: раздел «Модели LLM»» — 3.1–3.4 (3.5 — за автором)
- «P8.4: пробные прогоны с выбором модели, ping --model, документация» — 4.1–4.4 (4.5 — за автором), отчёт и статус

**Проверено:** после каждой подзадачи — пересборка образа, `pytest -q` (итог: 2120 passed), `ruff check` и `ruff format --check` чистые; миграция 0016 применена к рабочей базе; `/llm` отдаёт 200 с сидовой моделью; `worker`/`web`/`db` healthy; `bash -n` всех `ops/*.sh`; `ops/backup.sh` создал дамп на ПК.

**Пропущено (по указанию «если не сможешь — пропускай»)**
- 3.5 и 4.5 (СТОП, проверка автором: второй провайдер, платные вызовы, сравнение моделей) — остаются невыполненными, ждут автора.
- Копия постановки (текст `/task P8`) в этот раздел: текста у оркестратора нет — добавить вручную.
- Проверка «в логах воркера нет пропусков шагов, появились строки `llm_usage` с `model_id`» не подтверждена вживую: у провайдера DeepSeek в dev-окружении нет ключа (шаги пропускаются «У провайдера «DeepSeek» нет ключа»). Подтверждена только тестами.
- `restore-check.sh` на ПК завершился кодом 1: в dev-базе 0 постов (по постановке нужно > 0). Успешный путь проверен на копии скрипта с условием «-lt 0»; предупреждение — в `docs/DEPLOY.md`.

**Отступления и сомнения**
- `get_client(model, settings, session)` вместо `(model, settings)`: `ResolvedModel` ключа не хранит.
- `base_purpose` вынесен в `core/llm_gateway/purposes.py` (иначе цикл импортов `stats` ↔ `registry`).
- `updated_at` провайдеров/моделей ставится явно (`datetime.now(UTC)`), а не `func.now()`.
- Ключ окружения `DEEPSEEK_API_KEY` из одних пробелов теперь считается «готовым» (раньше — «нет ключа»); при необходимости — `.strip()` в `registry.provider_api_key`.
- `validate_base_url` допускает `http://` для любого loopback-IP, не только перечисленных хостов.
- `POST /llm/providers` требует непустой ключ у `kind != deepseek` (SDK не принимает пустой).
- Статистика моделей — отдельной таблицей под таблицей моделей (15 колонок не помещались); `hx-confirm` стоит на форме, а не на кнопке.
- Ошибка «Проверить» (`LLMError`) сохраняется в `last_check_result` и отдаёт 400; колонка «Последняя проверка» в карточке провайдеров обновляется после перезагрузки страницы.
- В `trial_llm` добавлен параметр `purpose`; в select пробных прогонов не попадают модели выключенных провайдеров.
- Правки за пределами списка файлов: `web/routes/pages.py` (`/llm` в `IMPLEMENTED`), `tests/test_llm_ping.py`, `tests/test_web_{channels,metrics,posts}.py` (`model_id` в тестовых `LlmUsage`), `core/*/CLAUDE.md`, `prompts/CLAUDE.md`, `tests/CLAUDE.md`, `docs/README.md`, `docs/DEPLOY.md` (замена «DeepSeek» → «LLM»).
- Старые тестовые строки ошибок вида «Запрос отклонён DeepSeek» не приведены к новому формату шлюза («провайдером «X»»): на проверки не влияют.
- В `docs/CHECKLIST.md` пример имени модели `deepseek-chat` написан по памяти, с тарифами провайдера не сверен.
- Шаги автора из P7 (ключи, лимит DeepSeek, `_v2` промпты) по-прежнему не выполнены.
- Часть шага 3.5 проверена оркестратором без платных вызовов (2026-11-13, curl к работающей админке): `/llm` отдаёт 200; поля ключа — `type="password"` без `value`; выключение назначенной модели и провайдера с такой моделью → 400 «Сначала назначьте другую модель.», в базе без изменений; POST с чужим `Origin` → 403; на `/settings` есть «Диск», «Размер базы» и ссылка на `/llm`, форм цен нет. Не проверено: платная «Проверить», второй провайдер, назначение на задачу, сравнение в пробных прогонах (нужны ключи).
