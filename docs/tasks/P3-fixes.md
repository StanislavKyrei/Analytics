# P3 — исправления после P2 и недостающие функции MVP (без новых ключей)

Ветка: task/P3-fixes

## Цель
Убрать ошибки, из-за которых на реальных данных система теряет посты, застревает или тратит деньги впустую (отказы DeepSeek, жёсткая проверка ответа, бесконечные повторы, потеря постов в сводке, пересчёт метрик, исходы прогнозов); запуск без ручных шагов (миграции и роль MCP — автоматически, без нового пароля); блок «Состояние системы»; доделать карточку канала, расход по каналам и пробные прогоны промптов сводки, профиля и черновика. Без новых ключей и без настоящих вызовов DeepSeek, Telegram и Bot API.

## Контекст
- `CLAUDE.md` — правила проекта (обязательны).
- `docs/requests/P3.md` — постановка (подзадачи ссылаются на неё как «P3.md §Пункт N»). `docs/requests/P2.md` — постановка P2 (схема извлечения, шкала уверенности, сводка), `docs/tasks/P2-mvp.md` §Общие решения — договорённости, на которых построен код.
- Ключевой код:
  - шлюз: `core/llm_gateway/{client,errors,__init__,stats}.py`;
  - извлечение: `core/extraction/{schema,run,step,quotes}.py`;
  - сводка: `core/digest/{input,build,schedule}.py`;
  - метрики: `core/metrics/{runs,only,types,store}.py`;
  - прогнозы: `core/forecasts.py`, `mcp_server/queries.py` (`forecasts`);
  - профиль и быстрый анализ: `core/profile/{profile,quick}.py`; черновики `core/drafts.py`;
  - воркер `worker/main.py` (`run_llm_steps`, `tick`), сбор `core/collector/worker_tasks.py` (`run_tick`, `TickResult`), `core/collector/telegram.py`;
  - MCP: `mcp_server/{db_role,server}.py`; запуск: `docker-compose.yml`, `Dockerfile`, `.env.example`; настройки `core/config.py`, `core/db/settings.py`;
  - админка: `web/templating.py` (`budget_banner` — образец баннера), `web/routes/{channels,posts,prompts,digests,metrics,forecasts,settings}.py`, `web/templates/*.html`;
  - тесты: `tests/conftest.py` (фикстуры `db`, `migrated_db_url`), `tests/dbutil.py`, тесты `run_llm_steps` — в `tests/test_extraction_step.py`.

## Общие решения

### Команды (Python и make на хосте нет)
- Сборка и запуск: `docker compose up -d --build`. Тесты: `docker compose exec -T web pytest -q`. Линтер: `docker compose exec -T web sh -c "ruff check . && ruff format --check ."`. Форматирование — `ruff format` в контейнере, затем `docker compose cp web:/app/<файл> <файл>`.
- Из Git Bash пути контейнера писать с `MSYS_NO_PATHCONV=1`.
- Запросы к базе для проверок — `docker compose exec -T web python -c "..."` через `core.db.session.SessionLocal` (psql не использовать).
- Том `pgdata` не удалять (`docker compose down -v` запрещён): «чистая база» проверяется тестами (временная база в `tests/dbutil.py`).

### Миграции
Вручную по образцу `0010_drafts.py`, каждая с `downgrade`; модель в `core/db/models.py` и проверка в `tests/test_models.py` — в той же подзадаче.
- `0011_post_error` (п.1): `posts.error` Text NULL — причина статуса `error`.
- `0012_post_digest` (п.2): `posts.digest_id` Integer NULL FK `digests.id`, индекс `ix_posts_digest_id`. Заполнение для уже построенных сводок: `UPDATE posts SET digest_id = d.id FROM digests d WHERE posts.status='done' AND NOT posts.is_backfill AND posts.date >= d.period_from AND posts.date < d.period_to AND posts.digest_id IS NULL`.
- `0013_metric_run_cursor` (п.3): `metric_runs.cursor_date` timestamptz NULL, `metric_runs.cursor_post_id` Integer NULL, `metric_runs.values_saved` Integer NOT NULL default 0. Смысл `done` меняется: число отправленных постов.

### Ошибки шлюза (`core/llm_gateway/errors.py`, реэкспорт в `core/llm_gateway/__init__.py`)
- `LLMRejected(LLMError)` — запрос отклонён: `openai.APIStatusError` с кодом 4xx, кроме 401/403/429 (400, 404, 409, 422 …). Сообщение: `"Запрос отклонён DeepSeek (HTTP <код>): <текст ответа API, до 500 символов>"`.
- `LLMAuthError(LLMError)` — 401/403. Сообщение: `"Ключ DeepSeek не принят (HTTP <код>)"` — без текста ответа (в нём бывает часть ключа).
- Повторы — только `APIConnectionError`/`APITimeoutError`, `RateLimitError` (429), `InternalServerError` (5xx), как сейчас. Обе новые ошибки без повторов, строка `llm_usage` с `ok=false` пишется как сейчас.
- Нет ключа (`get_client`) — по-прежнему простой `LLMError`.

### Деление пачки при отказе (`core/llm_gateway/split.py`)
`split_on_reject(items, call, on_result, on_reject) -> None`: вызывает `call(items)`; при `LLMRejected` пачка из одного элемента → `on_reject(item, str(exc))`, иначе делится пополам (`items[:n//2]`, `items[n//2:]`) и каждая половина обрабатывается так же; успех → `on_result(items, result)` сразу (вызывающий сохраняет и коммитит готовую часть). Любое другое исключение пробрасывается — уже обработанные части к этому моменту сохранены.

### Остановка шагов при неверном ключе
Все шаги LLM пробрасывают `LLMAuthError` (не глотают её в `except LLMError`). `run_llm_steps` (`worker/main.py`) ловит её, пишет одно предупреждение, пропускает оставшиеся шаги тика и отмечает DeepSeek «ключ не принят» в `worker_status`. Следующий тик пробует снова.

### Мягкая проверка ответа извлечения (`core/extraction/schema.py`)
- `parse_batch(data, expected_ids) -> ParsedBatch` (dataclass): `items: list[PostExtraction]`, `missing: list[int]` (запрошены, но нет годного элемента), `warnings: dict[int, list[str]]`. `ExtractionSchemaError` — только если структура неверна (не объект `{"posts": [...]}`). Элемент не-объект или без целого `post_id` — пропускается с предупреждением в логе; пост не из запроса — игнорируется с предупреждением в логе; повтор `post_id` — берётся первый.
- Перед валидацией pydantic сырой элемент чистится функцией `clean_post(raw) -> (raw, warnings)`:
  - страны (`countries` и `numbers[].country`): `strip().upper()`, `UK` → `GB`; не `^[A-Z]{2}$` — в `countries` элемент отбрасывается, в `numbers[].country` ставится `null`; предупреждение;
  - тема вне `TOPICS` — отбрасывается, предупреждение;
  - утверждение неизвестного вида (или без `id`/`text`) — отбрасывается, предупреждение;
  - `confidence`: не целое → `null`; целое вне 0–6 → ограничить 0..6; у `kind=forecast` без `confidence` → 4 (предупреждение);
  - неверные даты (`events[].event_date`, `claims[].forecast.deadline`) → `null`;
  - если элемент поста после чистки всё равно не проходит pydantic — пост попадает в `missing`.
- Предупреждения — короткие русские строки («тема "x" не из списка — отброшена», «страна "Britain" — неверный код, отброшена», «утверждение c3 неизвестного вида "claim" — отброшено», «у прогноза c2 не было уверенности — поставлено 4»). В `extractions.data` они лежат в ключе `warnings` (только если список не пуст).
- Pydantic-модели и `schema_description()` не меняются: текст промпта и его хеш остаются прежними; поля JSON-схемы P2.md не меняются.

### Неудачные посты пачки (`core/extraction/run.py`)
- `ExtractionBatch.failed: dict[int, str]` — post_id → русская причина. `extract_posts`: посты из `missing` отправляются ещё раз одной пачкой (один повторный вызов); если их нет и во втором ответе — `failed[post_id] = "Модель не вернула результат по посту"`.
- `save_results` ставит постам из `failed` `status='error'`, `error=<причина>`; посты `done`/`skipped` получают `error=NULL`.
- Причины `posts.error`: `"Запрос отклонён DeepSeek (HTTP 400): …"` (из `LLMRejected`), `"Модель не вернула результат по посту"`, `"Модель ответила неверно дважды: …"` (`ExtractionFailed`).
- Повтор: `retry_errors(session, channel_id) -> int` в `core/extraction/step.py` — `error` → `new`, `error=NULL`; вызывающий коммитит.

### Быстрый анализ и сводка: без бесконечных повторов
- Быстрый анализ: при `LLMBadResponse` или `LLMRejected` по каналу — `quick["suggestion"] = {"error": "<текст>", "failed_at": "<ISO UTC>"}`, коммит, переход к следующему каналу. Шаг выбирает только каналы без `suggestion`, поэтому ошибка не повторяется. «Повторить анализ» (POST `/channels/{id}/quick/retry`) ставит `suggestion = null` — воркер возьмёт канал в следующем тике.
- Сводка: настройка `digest_attempts` = `{"slot": "<ISO UTC слота>", "count": N, "last_at": "<ISO UTC>", "error": "<текст>"}`. Константы в `core/digest/schedule.py`: `MAX_DIGEST_ATTEMPTS = 3`, `DIGEST_RETRY_PAUSE = timedelta(minutes=15)`. Счётчик сбрасывается при новом слоте. Попыткой считаются `DigestFailed` и `LLMRejected`; `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError` и сетевой `LLMError` пробрасываются как сейчас и попыткой не считаются. Кнопка «Построить сейчас» лимитом не ограничена; ошибка последней попытки текущего слота видна на главной рядом с кнопкой.

### Отбор постов в сводку (`core/digest/input.py`)
- Пост ждёт сводку, если: `status='done'`, `is_backfill = false`, есть текущее извлечение без `skip`, `digest_id IS NULL`, `created_at >= now − MAX_AGE` (`MAX_AGE = timedelta(hours=72)`). Дата публикации в отборе не участвует.
- `collect_input(session, now, *, digest=None) -> tuple[dict, list[int]]`: без `digest` — ждущие посты; с `digest` — посты с `digest_id = digest.id` (для пробного прогона), а `previous_stories` — из сводки до неё. Возвращает (данные для модели как сейчас, id всех отобранных постов, включая обрезанные `MAX_POSTS`). В данные для модели идут не больше `MAX_POSTS = 400` самых новых.
- `build_digest` после сохранения сводки ставит `digest_id` всем id из второго элемента (обрезанные тоже — в следующую сводку они не переходят). `period_from`/`period_to` по-прежнему считает `period_for` — только для показа.
- `estimate_input_posts` и «Построить сейчас» используют тот же `collect_input`. «Извлечь заново» `digest_id` не трогает.

### Пересчёт метрики по истории (`core/metrics/runs.py`)
- `applicable_channel_ids(session, metric, channel_ids) -> list[int]`: каналы прогона (пусто — все не-rejected), к которым метрика относится (`core.metrics.types.applies`). Используется в `count_pending`, `create_run` и в шаге.
- Порядок — `(Post.date desc, Post.id desc)`. Следующая пачка — посты строго «после» курсора: `tuple_(Post.date, Post.id) < (cursor_date, cursor_post_id)`; без курсора — с самого нового. Посты, у которых уже есть значение этой версии, не отбираются. После пачки курсор = последний пост пачки, `done += len(пачки)`, `values_saved += сохранено`, `cost_usd += цена`. Прогон `done`, когда за курсором постов нет. Пустой ответ модели прогон не завершает.
- `LLMRejected` — деление через `split_on_reject`; отклонённый пост пропускается (считается отправленным, статус поста не меняется).

### Исход прогноза (`core/forecasts.py`)
- `same_forecast(a, b) -> bool`: `rapidfuzz.fuzz.ratio(normalize(a), normalize(b)) >= QUOTE_THRESHOLD` (`normalize`, `QUOTE_THRESHOLD` — из `core/extraction/quotes.py`). Именно `ratio`, а не `partial_ratio`: сравниваются два целых текста.
- `carry_outcomes(session, post_id, new_forecasts) -> int`: прогнозы поста с исходом (`outcome IS NOT NULL`) из прошлых извлечений сопоставляются с новыми один к одному (лучшее совпадение выше порога). Исход и `resolved_at` **переносятся**: у нового ставятся, у старого очищаются — дублей нет. Вызывается в `save_results` после вставки прогнозов.
- Видимый прогноз (списки, рейтинг, MCP) = прогноз текущего извлечения **или** прогноз с исходом. `ForecastRow.from_previous = not extraction.is_current`; в админке — пометка «из прошлого извлечения».

### Состояние системы (`core/worker_status.py`)
- Ключ `settings.worker_status`, пишется воркером в конце каждого тика (`write_status(session, ...)`, upsert через `set_setting`):
  `{"ts": ISO UTC, "telegram": "ok"|"no_credentials"|"no_session"|"not_authorized", "deepseek": "ok"|"no_key"|"rejected", "bot": bool, "notify_chat": bool, "publish_chat": bool, "posts_new": int, "posts_error": int, "last_error": {"step": str, "text": str, "at": ISO UTC} | null}`.
- Русские подписи — словари `TELEGRAM_LABELS`, `DEEPSEEK_LABELS` в том же модуле: «ок», «не заданы TG_API_ID и TG_API_HASH», «нет файла сессии», «сессия не авторизована»; «ок», «нет ключа», «ключ не принят».
- `last_error` сохраняется между тиками, пока не появится новая ошибка шага. Текст проходит `redact(text)`: значения секретов из настроек (`deepseek_api_key`, `tg_api_hash`, `bot_token`, `postgres_password`, `mcp_db_password`) заменяются на `***`, длина до 300 символов. Значения ключей, токенов и chat id в `worker_status` не пишутся — только «задано/нет».
- Telegram: `TickResult` получает поле `telegram` (код выше). `run_tick` сначала проверяет `TG_API_ID`/`TG_API_HASH` (нет → `no_credentials`, предупреждение, выход — `make_client` не вызывается), затем файл сессии (`no_session`), `TelegramNotAuthorized` → `not_authorized`. Если работы для Telegram в тике нет, проверка авторизации не делается — статус `ok`.
- Баннер «Воркер не работает»: глобал `worker_banner()` в `web/templating.py` (по образцу `budget_banner`), показывается в `base.html`, если `worker_status` нет или `ts` старше `WORKER_STALE = timedelta(minutes=5)`. Ошибка базы баннер не ломает страницу.

### Запуск
- web при старте: `alembic upgrade head` (ошибка — контейнер завершается и перезапускается), затем `python -m mcp_server.db_role` (его ошибка не мешает запуску, печатает только класс ошибки), затем `exec uvicorn web.app:app --host 0.0.0.0 --port 8000`. Команда — в `command:` сервиса web (`sh -c "..."`).
- Healthcheck web: `python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"`, `interval: 10s`, `timeout: 5s`, `retries: 6`, `start_period: 60s`. Worker: `depends_on: web: condition: service_healthy`.
- Пароль `mcp_reader`: `reader_password(settings) -> str` в `mcp_server/db_role.py` — `MCP_DB_PASSWORD`, если задан, иначе `hmac.new(POSTGRES_PASSWORD.encode(), b"geo-analytics/mcp_reader", hashlib.sha256).hexdigest()`. Нет ни того, ни другого — `ValueError` с русским текстом. В `core/config.py` добавляется поле `postgres_password: SecretStr | None` — переменная `POSTGRES_PASSWORD` уже есть в `.env`, новой переменной это не создаёт.
- MCP-сервер подключается только как `mcp_reader`: `reader_url(settings)` = `DATABASE_URL` с заменёнными `username='mcp_reader'` и `password=reader_password(...)` (из `DATABASE_URL` берутся только хост, порт и имя базы); `mcp_server/server.py` создаёт свой engine по этому адресу и не импортирует `core.db.session`. Сервис `mcp` в compose: `env_file: .env`, без переопределения `DATABASE_URL`. Пароль нигде не печатается и не попадает в логи.

### Пробные прогоны промптов сводки, профиля, черновика
- Purpose `digest_trial`, `profile_trial`, `draft_trial`, приоритет `daily`; в `BASE_PURPOSE` (`core/llm_gateway/stats.py`) — к `digest`, `profile`, `draft` для оценки цены.
- В базу пишется только `llm_usage` (это делает шлюз). После прогона обработчик делает `session.rollback()` на случай случайных изменений; тест сравнивает число строк во всех таблицах, кроме `llm_usage`, до и после.
- Ядро: `trial_digest(session, prompt, llm) -> dict` (`core/digest/build.py`) — вход последней сводки (`collect_input(..., digest=last)`), ответ проходит `parse_digest` и `clean_stories`, ничего не сохраняет; `build_profile(..., prompt=None, purpose="profile", store=True)` — при `store=False` профиль возвращается без записи; `generate_draft_text(session, digest, story_key, prompt=None, purpose="draft", llm) -> str` (`core/drafts.py`), которым пользуется `create_draft`.

### Карточка канала и расход
- `update_card(session, channel, *, role_main, role_extra, purpose, side, school)` в `core/collector/channels.py`: роли — из `settings.roles`, школа — из `settings.schools` (пустое → NULL), иначе `ValueError` с русским текстом; `purpose` и `side` — обрезанные строки до 200 символов (пустое → NULL). Вызывающий коммитит. Метрики читаются на каждой пачке, поэтому новая роль действует со следующей пачки без дополнительного кода.
- Расход канала: `channel_costs(session, now) -> dict[channel_id, tuple[month, total]]` — `sum(extractions.cost_usd)` через `posts.channel_id`; месяц — с `month_start(now)` (`core/llm_gateway/pricing.py`) по `extractions.created_at`.

## Допущения
- Постановка передана текстом команды; сохраняется в `docs/requests/P3.md`, подзадачи ссылаются на неё.
- Slug — `fixes`, ветка `task/P3-fixes`.
- Деление пачки при отказе в пересчёте метрик делается в п.1 (п.1.9) и сохраняется при переделке на курсор в п.3.
- Исход прогноза **переносится** (у старого прогноза очищается), а не копируется: так нет дублей и не нужна миграция. Сопоставление — `fuzz.ratio` (целые тексты), порог 90. Исходы, потерянные до P3 (старый прогноз с исходом при новом извлечении), после п.4 снова видны как «из прошлого извлечения» — без автоматического сопоставления.
- Заполнение `posts.digest_id` для уже существующих сводок — по периоду сводки (в миграции 0012).
- Пустой ответ модели при пересчёте метрики — не повод заканчивать прогон: курсор идёт дальше.
- `done` в `metric_runs` теперь значит «отправлено постов»; полученные значения — `values_saved`. Для старых строк `values_saved = 0`.
- Статус Telegram «ок» при отсутствии работы означает «ключи и файл сессии на месте»; авторизация проверяется только когда воркер подключается.
- Попытки сводки хранятся в `settings.digest_attempts`, а не в новой таблице.
- MCP берёт из `DATABASE_URL` только адрес базы (хост, порт, имя); учётные данные владельца для подключения не используются.
- Отказ модели на одном посте при «Извлечь заново» — сообщение об ошибке в блоке поста; пост получает `status='error'` и причину.

## Чего не делать
- Новые переменные окружения, секреты, подзадачи СТОП, настоящие вызовы DeepSeek, Telegram и Bot API.
- Читать или выводить `.env`, `*.session`, содержимое `secrets/`; печатать пароли (в том числе выведенный пароль `mcp_reader`).
- Новые зависимости (нужные уже есть: `openai`, `rapidfuzz`, `mcp`, `httpx`).
- Менять поля JSON-схемы базового извлечения, `schema_description()`, таксономию тем, шкалу уверенности.
- Функции после MVP: индикаторы, индексы, причинные карты, сценарии, консенсус, чат на сайте, авторизация, VPS, резервные копии, подтягивание правок старых постов.
- Удалять том `pgdata` (`docker compose down -v`), трогать другие проекты в `D:\Project` и их контейнеры.
- Отдельные очереди, планировщики, новые таблицы там, где хватает поля или настройки.

## Пункт 1. Устойчивость вызовов LLM
Результат: отказ DeepSeek по одному посту не останавливает разбор (пачка делится, плохой пост — `error` с причиной); неверный элемент ответа отбрасывается с предупреждением, а не роняет пачку; пропущенные посты отправляются повторно; неверный ключ останавливает шаги LLM до следующего тика; быстрый анализ и сводка не повторяются бесконечно; посты с ошибкой можно повторить из админки.
Проверка пункта: тесты и линтер зелёные; новые тесты (деление до одного поста при 400; 401 останавливает шаги; нормализация и `warnings`; частичный ответ; повтор ошибок; лимит попыток сводки; быстрый анализ не зацикливается) проверяют поведение, которого в `main` нет (в отчёте пункта — какой тест какую ошибку закрывает).

- [x] 1.1 Миграция 0011: `posts.error`
  Файлы: `core/db/migrations/versions/0011_post_error.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: по «Общим решениям → Миграции»: колонка `posts.error` (Text, NULL), `downgrade` удаляет её; поле `error: Mapped[str | None]` в модели `Post`.
  Готово, когда: тест в `tests/test_models.py` сохраняет пост с `status='error'` и текстом ошибки и читает его обратно; миграции применяются на чистой базе (тесты); тесты и линтер зелёные.

- [x] 1.2 Шлюз: `LLMRejected`, `LLMAuthError` и деление пачки
  Файлы: `core/llm_gateway/errors.py`, `core/llm_gateway/__init__.py`, `core/llm_gateway/client.py`, `core/llm_gateway/split.py` (новый), `tests/test_llm_client.py`, `tests/test_llm_split.py` (новый).
  Что сделать: по «Общим решениям → Ошибки шлюза» и «Деление пачки при отказе». В `call_llm` ветку `except openai.OpenAIError` разделить: `openai.APIStatusError` с 401/403 → `LLMAuthError`, прочие 4xx (кроме 429, который уже в `RETRYABLE`) → `LLMRejected` с текстом ответа (`exc.message`/`exc.body`, до 500 символов), остальное — `LLMError` как сейчас. Строка `llm_usage` `ok=false` пишется во всех случаях. `split_on_reject` — чистая функция без базы.
  Готово, когда: тесты на фейковом клиенте: 400 и 422 → `LLMRejected` без повторов (пауз нет, 1 вызов) и с текстом ответа в сообщении; 401 и 403 → `LLMAuthError`, текст ответа в сообщение не попадает; 429 и 500 по-прежнему повторяются; `split_on_reject` на 8 элементах, где отказ даёт пачка с элементом №5: `on_reject` вызван один раз с этим элементом, остальные 7 переданы в `on_result`, число вызовов `call` ≤ 7; исключение `BudgetExceeded` во второй половине пробрасывается после `on_result` первой; тесты и линтер зелёные.

- [x] 1.3 Мягкая проверка ответа извлечения и повтор пропущенных постов
  Файлы: `core/extraction/schema.py`, `core/extraction/run.py`, `tests/test_extraction_schema.py`, `tests/test_extraction_run.py`.
  Что сделать: по «Общим решениям → Мягкая проверка ответа извлечения» и «Неудачные посты пачки»: `clean_post`, `ParsedBatch`, новый `parse_batch`; в `run.py` — `_call_and_parse` возвращает `ParsedBatch`, `extract_posts` один раз переспрашивает пропущенные посты отдельной пачкой (`items=len(missing)`), заполняет `ExtractionBatch.failed`, кладёт предупреждения в `data["warnings"]`; `save_results` ставит `status='error'` и `error` постам из `failed`, а `done`/`skipped` — `error=NULL`. `ExtractionFailed` остаётся для неверного JSON/структуры два раза подряд. Тексты `schema_description()` и pydantic-модели не менять (тест: хеш `schema_description()` тот же, что в `main` — сравнить со строкой, посчитанной до правки).
  Готово, когда: тесты: `gb` и `UK` → `GB`; `Britain` в `countries` отброшена с предупреждением; тема вне таксономии и утверждение вида `claim` отброшены, остальные элементы поста сохранены; `confidence = 7` → 6; прогноз без `confidence` → 4; дата `2026-13-45` → `null`; пачка из 8 постов с одним плохим элементом даёт 8 извлечений (на старом коде — ошибка всей пачки); ответ без двух постов → второй вызов только с ними; нет и во втором → оба `error` с причиной «Модель не вернула результат по посту», остальные `done`; лишний пост в ответе игнорируется; `data["warnings"]` сохранено в `extractions.data`; тесты и линтер зелёные.

- [x] 1.4 Шаг извлечения: деление при отказе, неверный ключ, повтор ошибок
  Файлы: `core/extraction/step.py`, `tests/test_extraction_step.py`.
  Что сделать: в `extraction_step` вызов `extract_posts` обернуть в `split_on_reject` (`core/llm_gateway/split.py`): `on_result` — `save_results` + `commit`; `on_reject` — пост `status='error'`, `error=<текст LLMRejected>` + `commit`. `ExtractionFailed` → посты пачки `error` с причиной «Модель ответила неверно дважды: …». `LLMAuthError` пробрасывается из шага (перед общим `except LLMError`). Вся пачка с делением считается одной пачкой лимита `max_batches`. Добавить `retry_errors(session, channel_id) -> int` («Общие решения → Неудачные посты пачки»). Обновить docstring модуля и функции.
  Готово, когда: тесты с фейковым `llm`: пачка из 8, где отказ (400) даёт любой запрос с постом X → X `error` с текстом отказа, 7 `done`; следующий тик не отправляет X снова (на старом коде все 8 остаются `new` и уходят снова); `LLMAuthError` выходит из `extraction_step`, посты остаются `new`; `retry_errors` переводит `error` → `new` и очищает `error` только у постов своего канала; тесты и линтер зелёные.

- [x] 1.5 Воркер: неверный ключ останавливает шаги LLM
  Файлы: `worker/main.py`, `core/metrics/runs.py`, `tests/test_extraction_step.py` (там тесты `run_llm_steps`).
  Что сделать: по «Общим решениям → Остановка шагов при неверном ключе». В `run_llm_steps` ловить `LLMAuthError`: одно предупреждение в лог, оставшиеся шаги тика не выполняются. `run_llm_steps` возвращает, кроме результатов, признак отказа ключа — сделать возвращаемое значение dataclass `LLMStepsResult(results: dict[str, int], auth_failed: bool, last_error: tuple[str, str] | None)` (имя шага и текст последнего исключения шага; нужен в п.5) и поправить вызов в `tick()`. В `metric_runs_step` `LLMAuthError` пробрасывать (перед общим `except LLMError`). Остальные шаги (`quick_analysis_step`, `digest_step`, `profile_step`) её уже пробрасывают — проверить тестом.
  Готово, когда: тест: шаг `extraction` бросает `LLMAuthError` → следующие шаги не вызваны, `auth_failed = True`; обычное исключение шага не останавливает следующие и попадает в `last_error`; `metric_runs_step` пробрасывает `LLMAuthError`; тесты и линтер зелёные.

- [x] 1.6 Лента канала: причина ошибки и «Повторить посты с ошибкой»
  Файлы: `web/routes/channels.py`, `web/templates/channel.html`, `web/templates/_posts.html`, `tests/test_web_channels.py`.
  Что сделать: на странице канала кнопка «Повторить посты с ошибкой (N)» (видна при N > 0; HTMX POST `/channels/{id}/retry-errors` → `retry_errors` + commit, ответ — обновлённая кнопка/сообщение «N постов поставлены в очередь»). В ленте у поста `error` — подпись «ошибка» и текст `posts.error`.
  Готово, когда: тесты: кнопка с числом ошибок; POST переводит посты в `new` и очищает `error`; у поста с ошибкой в ленте виден текст причины; несуществующий канал → 404; тесты и линтер зелёные.

- [x] 1.7 Блок «Извлечено», «Извлечь заново» и пробный прогон: предупреждения и отказы
  Файлы: `web/routes/posts.py`, `web/templates/_extraction.html`, `web/routes/prompts.py`, `tests/test_web_posts.py`, `tests/test_web_prompts.py`.
  Что сделать: в блоке «Извлечено» — список `data["warnings"]` («Отброшено при проверке: …»), если есть. «Извлечь заново» (`post_reextract`): если `batch.failed` содержит пост — сохранить (пост `error` с причиной) и показать причину как ошибку; `LLMRejected` → пост `error` с причиной, сообщение «Запрос отклонён DeepSeek: …». Пробный прогон извлечения (`trial_run`): посты из `batch.failed` показываются строкой с ошибкой; `LLMRejected` пачки — пачка делится через `split_on_reject`, отклонённые посты — строки с текстом отказа; в базу пробный прогон по-прежнему ничего не пишет, кроме `llm_usage`.
  Готово, когда: тесты: предупреждения видны в блоке; reextract при отказе → 400 с текстом, у поста `status='error'`; trial с одним отклонённым постом показывает остальные результаты и ошибку у одного; тесты и линтер зелёные.

- [x] 1.8 Быстрый анализ без бесконечных повторов
  Файлы: `core/profile/quick.py`, `web/routes/channels.py`, `web/templates/_channel_review.html`, `tests/test_profile_quick.py`, `tests/test_web_channels.py`.
  Что сделать: по «Общим решениям → Быстрый анализ и сводка». В `quick_analysis_step` ловить `LLMBadResponse` и `LLMRejected` по каждому каналу и сохранять отметку ошибки; прочие ошибки шлюза пробрасываются. В фрагменте review: если в `suggestion` есть `error` — текст ошибки, время (`local_dt`) и кнопка «Повторить анализ» (HTMX POST `/channels/{id}/quick/retry`, ставит `suggestion = null`, канал должен быть в `review`, иначе 400).
  Готово, когда: тесты: два канала в review, у первого модель дважды отвечает неверно → у первого `suggestion.error`, второй проанализирован в том же вызове шага (на старом коде шаг падает на первом); повторный вызов шага не обращается к модели по первому; `LLMRejected` — так же; «Повторить анализ» очищает отметку; ошибка и кнопка видны на странице; тесты и линтер зелёные.

- [x] 1.9 Сводка: не больше 3 попыток на слот; профиль и метрики при отказе
  Файлы: `core/digest/schedule.py`, `core/profile/profile.py`, `core/metrics/runs.py`, `tests/test_digest_schedule.py`, `tests/test_profile.py`, `tests/test_metric_runs.py`.
  Что сделать: (а) в `digest_step` — учёт попыток в `settings.digest_attempts` по «Общим решениям → Быстрый анализ и сводка»: перед вызовом, если для текущего слота `count >= 3` или с `last_at` прошло меньше 15 минут — шаг ничего не делает; `DigestFailed`/`LLMRejected` → запись попытки (count+1, last_at, error) + commit, исключение не пробрасывается (предупреждение в лог); успех — запись удаляется (`set_setting(..., None)` или ключ с `count=0`). Добавить `last_digest_error(session, now) -> str | None` (ошибка, если слот текущий и ещё не закрыт сводкой) для главной страницы. (б) `profile_step` ловит `LLMRejected` так же, как `LLMBadResponse` (профиль с `error`). (в) в `metric_runs_step` вызов `run_metric_only` обернуть в `split_on_reject`: отклонённый пост пропускается, остальные значения сохраняются; `LLMAuthError` пробрасывается (сделано в 1.5).
  Готово, когда: тесты: сводка падает `DigestFailed` → 3 попытки с интервалом ≥ 15 минут (передавая `now`), четвёртой нет; через 10 минут после неудачи вызова нет; новый слот снова даёт 3 попытки; `LLMRejected` считается попыткой; `last_digest_error` возвращает текст; профиль при `LLMRejected` сохраняет `error` и не повторяется; пересчёт метрики при отказе по одному посту сохраняет значения остальных 19; тесты и линтер зелёные.

- [x] 1.10 Главная: ошибка сводки рядом с «Построить сейчас»
  Файлы: `web/routes/digests.py`, `web/templates/digest.html`, `tests/test_web_digests.py`.
  Что сделать: в контекст главной добавить `last_digest_error(session, now)`; показать рядом с кнопкой «Построить сейчас» текст «Последняя попытка автоматической сводки не удалась: …». Проверить, что «Построить сейчас» при `LLMRejected` показывает ошибку (это `LLMError`) — тестом.
  Готово, когда: тесты: при записи `digest_attempts` с ошибкой текущего слота текст виден на главной; без неё — нет; «Построить сейчас» с `LLMRejected` → сообщение об ошибке, сводка не создана; тесты и линтер зелёные.

## Пункт 2. Сводка не теряет посты
Результат: в сводку попадают все разобранные посты текущего потока, которые ещё не были ни в одной сводке, независимо от даты публикации; пост не попадает в две сводки; история и обрезанные лимитом посты не переносятся.
Проверка пункта: тесты и линтер зелёные; тест «пост с датой до прошлой сводки, собранный после неё, попадает в следующую» падает на логике `main` (отбор по `Post.date`).

- [x] 2.1 Миграция 0012: `posts.digest_id`
  Файлы: `core/db/migrations/versions/0012_post_digest.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: по «Общим решениям → Миграции»: колонка, FK, индекс, заполнение для существующих сводок; `downgrade` удаляет колонку и индекс. Поле `digest_id: Mapped[int | None]` у `Post`.
  Готово, когда: тест: пост со ссылкой на сводку сохраняется, ссылка на несуществующую сводку → IntegrityError; миграции применяются на чистой базе; тесты и линтер зелёные.

- [x] 2.2 Отбор и пометка постов сводки
  Файлы: `core/digest/input.py`, `core/digest/build.py`, `tests/test_digest_input.py`, `tests/test_digest_build.py`.
  Что сделать: по «Общим решениям → Отбор постов в сводку»: новый `collect_input(session, now, *, digest=None)`; `build_digest` помечает все отобранные посты `digest_id`; `estimate_input_posts(session, now)` через тот же отбор. Обновить вызовы в `core/digest/schedule.py` и `web/routes/digests.py`, если меняется сигнатура (только вызов, без новой логики). Docstring модулей — под новую логику.
  Готово, когда: тесты: пост с `date` раньше прошлой сводки и `created_at` после неё попадает в следующую сводку; пост уже со `digest_id` не попадает; `is_backfill = true` не попадает; пост с `created_at` старше 72 часов не попадает; при 401 ждущем посте (лимит 400) сводка содержит 400, а помечены все 401, следующая сводка их не берёт; `estimate_input_posts` = числу постов во входе; повторный `save_results` для поста (новое извлечение) не очищает `digest_id`; тесты и линтер зелёные.

- [x] 2.3 «Построить сейчас» и оценка на главной на новом отборе
  Файлы: `web/routes/digests.py`, `tests/test_web_digests.py`.
  Что сделать: проверить и при необходимости поправить: число постов и цена на главной считаются `estimate_input_posts`; «Построить сейчас» строит сводку из ждущих постов и помечает их; повторное нажатие без новых постов — сообщение «Нет новых постов для сводки», без вызова модели.
  Готово, когда: тесты: на главной число постов совпадает с числом ждущих (включая пост со старой датой публикации, собранный недавно); после «Построить сейчас» число ждущих 0, повтор не вызывает `llm`; тесты и линтер зелёные.

## Пункт 3. Пересчёт метрики по истории
Результат: пересчёт идёт по курсору «новые → старые», каждый пост отправляется ровно один раз, только по каналам, к которым метрика относится; узкая метрика досчитывается до конца; после перезапуска воркера продолжается с курсора.
Проверка пункта: тесты и линтер зелёные; тест «узкая метрика досчитывается до конца» падает на логике `main` (там прогон заканчивается после пачки без значений).

- [x] 3.1 Миграция 0013: курсор `metric_runs`
  Файлы: `core/db/migrations/versions/0013_metric_run_cursor.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: по «Общим решениям → Миграции»: `cursor_date`, `cursor_post_id`, `values_saved`; поля модели `MetricRun` (комментарий: `done` — отправлено постов).
  Готово, когда: тест: прогон с курсором сохраняется и читается; `values_saved` по умолчанию 0; миграции на чистой базе; тесты и линтер зелёные.

- [x] 3.2 Пересчёт по курсору и с учётом «Где считать»
  Файлы: `core/metrics/runs.py`, `tests/test_metric_runs.py`.
  Что сделать: по «Общим решениям → Пересчёт метрики по истории»: `applicable_channel_ids`, отбор за курсором, обновление курсора, `done`/`values_saved`, завершение по отсутствию постов; сохранить деление при `LLMRejected` (1.9) и проброс `LLMAuthError` (1.5); статус «остановлен» перечитывается перед каждой пачкой, как сейчас. Docstring модуля переписать (убрать «Simplification (there is no cursor column)»).
  Готово, когда: тесты: метрика, у которой модель даёт значение одному посту из 60 → все 60 отправлены (3 пачки), прогон `done`, `values_saved = 1`; ни один пост не отправлен дважды (фейковый `llm` собирает id); канал вне `applies_to` (роль не совпадает) не участвует ни в `count_pending`, ни в отправке; новый вызов шага после «перезапуска» (новая сессия, тот же прогон) продолжает с курсора; `status = stopped` между тиками — следующая пачка не отправляется; тесты и линтер зелёные.

- [x] 3.3 Админка: прогресс и оценка пересчёта
  Файлы: `web/routes/metrics.py`, `web/templates/_metric_runs.html`, `tests/test_web_metrics.py`.
  Что сделать: прогресс прогона — «отправлено done из total (N %), получено значений values_saved, потрачено …»; для `done`-прогона — 100 %. Оценка цены перед запуском использует `count_pending` с учётом `applies_to` (после 3.2 это уже так — проверить тестом). Кнопка «Остановить» без изменений — тест.
  Готово, когда: тесты: строка прогона показывает отправленные и полученные значения; оценка для метрики с ролью считает только посты подходящих каналов; «Остановить» ставит `stopped`; тесты и линтер зелёные.

## Пункт 4. Исход прогноза не теряется
Результат: при новом извлечении поста исходы, отмеченные вручную, переходят на совпадающие новые прогнозы; прогноз с исходом без пары остаётся в рейтинге и виден во вкладке «Все» с пометкой «из прошлого извлечения»; дублей нет.
Проверка пункта: тесты и линтер зелёные; тест «перенос исхода при повторном извлечении» падает на коде `main`.

- [x] 4.1 Перенос исхода при сохранении извлечения
  Файлы: `core/forecasts.py`, `core/extraction/run.py`, `tests/test_forecasts.py`, `tests/test_extraction_run.py`.
  Что сделать: по «Общим решениям → Исход прогноза»: `same_forecast`, `carry_outcomes`; вызов в `save_results` после вставки прогнозов нового извлечения (импорт без циклов: `core.forecasts` не импортирует `core.extraction.run`).
  Готово, когда: тесты: прогноз с исходом `yes` и новый с тем же текстом (другие кавычки/регистр) → у нового `yes` и тот же `resolved_at`, у старого исход очищен; текст сильно отличается → исход остаётся у старого; два старых и два новых сопоставляются один к одному; повторное сохранение того же извлечения не создаёт лишних переносов; тесты и линтер зелёные.

- [x] 4.2 Видимые прогнозы: списки, рейтинг, MCP
  Файлы: `core/forecasts.py`, `mcp_server/queries.py`, `tests/test_forecasts.py`, `tests/test_mcp_queries.py`.
  Что сделать: заменить условие «только текущие извлечения» в `_current_forecasts` и в `mcp_server.queries.forecasts` на «текущее извлечение или есть исход»; `ForecastRow.from_previous`; в MCP — поле `from_previous` в ответе. Docstring модулей — под новое правило.
  Готово, когда: тесты: прогноз с исходом из нетекущего извлечения учитывается в `channel_ratings` и есть в `all_forecasts(status=None)` и `resolved` с `from_previous=True`; прогноз без исхода из нетекущего извлечения не виден; после переноса (4.1) в рейтинге одна пара, а не две; MCP `forecasts` ведёт себя так же; тесты и линтер зелёные.

- [x] 4.3 Пометка «из прошлого извлечения» в админке
  Файлы: `web/routes/forecasts.py`, `web/templates/_forecast_row.html`, `tests/test_web_forecasts.py`.
  Что сделать: во вкладке «Все» (и «Проверенные») у прогноза с `from_previous` — пометка «из прошлого извлечения»; отметка исхода у такого прогноза работает как у обычного.
  Готово, когда: тесты: пометка видна только у прогнозов из нетекущих извлечений; POST исхода для такого прогноза меняет его; тесты и линтер зелёные.

## Пункт 5. Запуск без ручных шагов и состояние системы
Результат: `docker compose up -d --build` сам применяет миграции и создаёт/обновляет роль `mcp_reader` (без `MCP_DB_PASSWORD`); воркер стартует после здорового web; воркер пишет `worker_status`; на «Расходы и настройки» — блок «Состояние системы», на всех страницах — баннер «Воркер не работает», если воркер молчит дольше 5 минут.
Проверка пункта: `docker compose up -d --build`; `docker compose ps` — web `healthy`, worker запущен; `docker compose logs web --since 5m` содержит вывод alembic и «Роль mcp_reader готова», пароля в логе нет; через 2 минуты `docker compose logs worker --since 3m` без `Traceback`; `curl -s http://127.0.0.1:8000/settings` содержит «Состояние системы»; тесты и линтер зелёные.

- [x] 5.1 Миграции при старте web, healthcheck, порядок запуска
  Файлы: `docker-compose.yml`.
  Что сделать: по «Общим решениям → Запуск»: `command` web (`alembic upgrade head` → `python -m mcp_server.db_role` → `exec uvicorn …`; на этом шаге `db_role` может завершиться ошибкой, пока нет 5.2 — запуск web это не останавливает), healthcheck через Python, у worker `depends_on: web: condition: service_healthy` (и `db`). Комментарии в compose обновить.
  Готово, когда: `docker compose up -d --build` → `docker compose ps` показывает web `healthy`; `docker compose logs web --since 5m` содержит строки alembic (`Running upgrade` или `Context impl PostgresqlImpl`); `docker compose exec -T web alembic current` показывает head; тесты и линтер зелёные.

- [x] 5.2 Пароль `mcp_reader` из `POSTGRES_PASSWORD`
  Файлы: `core/config.py`, `mcp_server/db_role.py`, `tests/test_mcp_role.py`, `tests/test_config.py`.
  Что сделать: по «Общим решениям → Запуск»: поле `postgres_password`; `reader_password(settings)`; `reader_url(settings)`; `main()` работает без `MCP_DB_PASSWORD` (берёт выведенный пароль), без обоих — понятное сообщение и код 1; пароль не печатается. Docstring модуля: роль создаётся автоматически при старте web.
  Готово, когда: тесты: `reader_password` стабилен для одного `POSTGRES_PASSWORD`, разный для разных, равен `MCP_DB_PASSWORD`, если тот задан, без обоих — `ValueError`; `reader_url` содержит пользователя `mcp_reader` и хост/базу из `DATABASE_URL`; временная роль, созданная `ensure_reader_role` с выведенным паролем, подключается и не может `INSERT`/`CREATE TABLE` (по образцу существующего теста); вывод `main()` (capsys) не содержит пароля; тесты и линтер зелёные.

- [x] 5.3 MCP-сервер подключается только как `mcp_reader`
  Файлы: `mcp_server/server.py`, `docker-compose.yml`, `.env.example`, `tests/test_mcp_server.py`.
  Что сделать: `default_session_factory()` создаёт свой engine по `reader_url(get_settings())` и не импортирует `core.db.session`; сервис `mcp`: `env_file: .env`, блок `environment` с `DATABASE_URL` убрать (оставить только `APP_TZ`, если нужно); в `.env.example` у `MCP_DB_PASSWORD` комментарий «необязательно: без него пароль выводится из POSTGRES_PASSWORD».
  Готово, когда: тест: URL engine фабрики по умолчанию — пользователь `mcp_reader` (пароль в тесте не печатать); `docker compose up -d --build` → `docker compose logs web --since 5m` содержит «Роль mcp_reader готова»; `docker compose --profile tools run --rm -T mcp python -c "from mcp_server.server import default_session_factory; from sqlalchemy import text; s=default_session_factory()(); print(s.execute(text('select current_user')).scalar())"` печатает `mcp_reader`; тесты и линтер зелёные.

- [x] 5.4 Статус Telegram в `run_tick`
  Файлы: `core/collector/worker_tasks.py`, `tests/test_worker_tasks.py`.
  Что сделать: по «Общим решениям → Состояние системы»: поле `TickResult.telegram`; проверка `TG_API_ID`/`TG_API_HASH` до файла сессии (без них `make_client` не вызывается — сейчас там `RuntimeError` с трассировкой каждый тик); предупреждения в лог — по одному разу на процесс для каждого кода (как `_warned_no_key` в `worker/main.py`).
  Готово, когда: тесты: нет ключей → `no_credentials` и фабрика коллектора не вызвана; ключи есть, нет файла → `no_session`; `TelegramNotAuthorized` → `not_authorized`; всё есть → `ok`; тесты и линтер зелёные.

- [x] 5.5 Модуль `worker_status` и запись в конце тика
  Файлы: `core/worker_status.py` (новый), `worker/main.py`, `tests/test_worker_status.py` (новый).
  Что сделать: по «Общим решениям → Состояние системы»: `build_status(settings, session, *, telegram, auth_failed, last_error, now) -> dict`, `redact(text, settings)`, `write_status(session, status)`, подписи `TELEGRAM_LABELS`, `DEEPSEEK_LABELS`. В `tick()`: взять `TickResult.telegram` (при исключении сбора — `last_error` со шагом `collector`), `LLMStepsResult` из 1.5, посчитать посты `new`/`error`, записать; ошибка записи статуса логируется и тик не роняет.
  Готово, когда: тесты: для каждого варианта (нет ключей Telegram, нет файла, не авторизована; нет ключа DeepSeek, ключ не принят; бот/каналы заданы и нет) `worker_status` пишется с нужными кодами; в JSON нет значений `deepseek_api_key`, `tg_api_hash`, `bot_token`, `notify_chat_id`, `publish_chat_id`, `postgres_password` (тестовые настройки с фиктивными значениями, проверка `not in json.dumps(status)`); `last_error` с ключом в тексте выходит с `***`; `last_error` прошлого тика сохраняется, если новой ошибки нет; тесты и линтер зелёные.

- [x] 5.6 Блок «Состояние системы» и баннер «Воркер не работает»
  Файлы: `web/routes/settings.py`, `web/templates/settings.html`, `web/templating.py`, `web/templates/base.html`, `tests/test_web_settings.py`.
  Что сделать: на `/settings` — блок «Состояние системы»: время последнего тика (`local_dt`), Telegram, DeepSeek, бот, канал уведомлений, канал публикации, постов в очереди и с ошибкой, последняя ошибка шага; у каждого «не задано/не работает» — подсказка, что сделать, со ссылкой на `docs/CHECKLIST.md` (текстом пути: админка не раздаёт файлы репозитория). Нет `worker_status` — «Воркер ещё не записал состояние». `worker_banner()` по «Общим решениям → Состояние системы», в `base.html` рядом с `budget_banner`.
  Готово, когда: тесты: блок показывает подписи для заданного `worker_status`; ключи в блоке не появляются; баннер есть при `ts` старше 5 минут и при отсутствии статуса, нет при свежем; ошибка базы баннер не ломает страницу; тесты и линтер зелёные.

- [x] 5.7 Проверка запуска без ключей
  Файлы: — (только операции; правки — только если проверка нашла ошибку, в файлах пункта 5).
  Что сделать: `docker compose up -d --build`; `docker compose ps`; `docker compose logs web --since 10m`; подождать 3 тика (`docker compose logs worker --since 5m`); `curl -s http://127.0.0.1:8000/health`, `curl -s http://127.0.0.1:8000/settings`; роль: `docker compose exec -T web python -c "from core.db.session import SessionLocal; from sqlalchemy import text; s=SessionLocal(); print(s.execute(text(\"select rolname from pg_roles where rolname='mcp_reader'\")).scalar())"`. Значения ключей не выводить.
  Готово, когда: web `healthy`, миграции применены сами; в логах воркера нет `Traceback`, есть только предупреждения о ключах (если ключей нет); `/settings` показывает «Состояние системы» с тем, чего не хватает; `mcp_reader` существует; результаты — в отчёте пункта.

## Пункт 6. Недостающее из актуального плана
Результат: у канала есть форма карточки (роли, цель, сторона, школа); в списке каналов — расход за месяц и всего; у промптов сводки, профиля и черновика есть пробный прогон «старое и новое рядом» с оценкой цены, который ничего не пишет, кроме `llm_usage`.
Проверка пункта: тесты и линтер зелёные; страницы `/channels`, `/channels/<id>`, `/prompts/<id>` для каждого вида открываются (`curl -s -o /dev/null -w "%{http_code}"` → 200).

- [x] 6.1 Карточка канала
  Файлы: `core/collector/channels.py`, `web/routes/channels.py`, `web/templates/channel.html` (или новый `web/templates/_channel_card.html`), `tests/test_channels.py`, `tests/test_web_channels.py`.
  Что сделать: по «Общим решениям → Карточка канала и расход»: `update_card`; на странице канала — форма HTMX (POST `/channels/{id}/card`): основная и дополнительная роль (select из `settings.roles` + «—»), цель, сторона, школа (select из `settings.schools` + «—»); ответ — обновлённая карточка с «Сохранено» или 400 с текстом ошибки.
  Готово, когда: тесты: значения сохраняются; роль/школа не из списка → 400 и ничего не меняется; пустые поля → NULL; после смены роли `active_metrics_for` для канала возвращает метрики новой роли; тесты и линтер зелёные.

- [x] 6.2 Колонка «Расход» в списке каналов
  Файлы: `web/routes/channels.py`, `web/templates/channels.html`, `tests/test_web_channels.py`.
  Что сделать: `channel_costs` по «Общим решениям → Карточка канала и расход»; колонка «Расход» — сумма за месяц (`usd`), всего — в `title` ячейки; один запрос на всю таблицу (без запроса на строку).
  Готово, когда: тесты: извлечения прошлого и текущего месяца у двух каналов → в колонке месяц, в подсказке всего; канал без извлечений — $0.0000; тесты и линтер зелёные.

- [x] 6.3 Ядро пробного прогона сводки
  Файлы: `core/digest/build.py`, `core/llm_gateway/stats.py`, `tests/test_digest_build.py`, `tests/test_llm_stats.py`.
  Что сделать: по «Общим решениям → Пробные прогоны»: `trial_digest(session, prompt, llm) -> dict` (`{"old": stories последней сводки, "new": stories нового ответа, "cost_usd", "input_posts"}`; без сводок — `LookupError` «Сводок ещё нет»; общий код вызова и повтора с `build_digest` — вынести во внутреннюю функцию, а не копировать); `BASE_PURPOSE` дополнить `digest_trial`, `profile_trial`, `draft_trial`.
  Готово, когда: тесты: вход пробного прогона — посты последней сводки (`digest_id`), `purpose="digest_trial"`; после прогона число строк в `digests`, `posts` (и `digest_id` постов) не изменилось, в `llm_usage` +1; `estimate_cost(session, "digest_trial", n)` использует статистику `digest`; тесты и линтер зелёные.

- [x] 6.4 Ядро пробного прогона профиля и черновика
  Файлы: `core/profile/profile.py`, `core/drafts.py`, `tests/test_profile.py`, `tests/test_drafts.py`.
  Что сделать: по «Общим решениям → Пробные прогоны»: `build_profile(..., prompt=None, purpose="profile", store=True)`; `generate_draft_text(...)`, `create_draft` вызывает его. Поведение по умолчанию не меняется.
  Готово, когда: тесты: `build_profile(store=False, purpose="profile_trial")` возвращает профиль, `channels.profile` не изменился; `generate_draft_text(purpose="draft_trial")` возвращает текст, строк в `drafts` не прибавилось; существующие тесты профиля и черновиков зелёные; тесты и линтер зелёные.

- [x] 6.5 Пробный прогон сводки в админке
  Файлы: `web/routes/prompts.py`, `web/templates/prompt.html`, `web/templates/_prompt_trial_digest.html` (новый), `tests/test_web_prompts.py`.
  Что сделать: на странице версии промпта `digest` — блок «Пробный прогон»: оценка цены (`estimate_cost(session, "digest_trial", число постов последней сводки)`), кнопка «Запустить» (HTMX POST `/prompts/{id}/trial/digest`), результат — две колонки «Сюжеты сводки от <дата>» и «Новая версия» (заголовок, что произошло, позиции каналов). Ошибки (`LookupError`, `DigestFailed`, `BudgetExceeded`, `PeakHoursDeferred`, `LLMError`) — текстом в блоке, 400. После прогона `session.rollback()`. Ограничение `_trial_prompt` «только extraction» заменить проверкой вида для каждого маршрута.
  Готово, когда: тесты: страница версии `digest` показывает оценку и кнопку; прогон с фейковым `llm` показывает старые и новые сюжеты; во всех таблицах, кроме `llm_usage`, число строк не изменилось; без сводок — понятная ошибка; пробный прогон извлечения работает как раньше; тесты и линтер зелёные.

- [x] 6.6 Пробный прогон профиля и черновика в админке
  Файлы: `web/routes/prompts.py`, `web/templates/prompt.html`, `web/templates/_prompt_trial_profile.html` (новый), `web/templates/_prompt_trial_draft.html` (новый), `tests/test_web_prompts.py`.
  Что сделать: так же, как 6.5. Профиль: выбор канала (каналы с профилем или `active`), рядом текущий профиль (`channels.profile.answer`) и новый; цена — `estimate_cost(session, "profile_trial", 1)`. Черновик: выбор сюжета последней сводки, рядом последний черновик этого сюжета (если есть) и новый текст; цена — `estimate_cost(session, "draft_trial", 1)`.
  Готово, когда: тесты: оба прогона показывают старое и новое; во всех таблицах, кроме `llm_usage`, число строк и `channels.profile` не изменились; нет канала/сюжета — понятная ошибка; тесты и линтер зелёные.

## Пункт 7. Документы и итоговая проверка
Результат: `docs/CHECKLIST.md` — что делает пользователь, когда появятся ключи; STATUS.md и CLAUDE.md обновлены; выполнена проверка «Готово, когда (весь план)».
Проверка пункта: файлы на месте; итоговая проверка выполнена.

- [x] 7.1 `docs/CHECKLIST.md`
  Файлы: `docs/CHECKLIST.md` (новый).
  Что сделать: по P3.md §Пункт 7: по порядку, с командами для Windows и docker compose (без make): Telegram (api_id и api_hash на my.telegram.org → `.env`, `docker compose up -d`, вход `docker compose run --rm worker python -m core.collector.login` при остановленном воркере, три первых канала — агрегатор, аналитик, статистик — через админку); DeepSeek (ключ в `.env`, `docker compose up -d`, `docker compose exec -T web python -m core.llm_gateway.ping`, токенов рассуждения 0); бот и `NOTIFY_CHAT_ID` (создать бота у @BotFather, написать боту, chat id — `https://api.telegram.org/bot<токен>/getUpdates` в браузере, поле `chat.id`); канал публикации и `PUBLISH_CHAT_ID` (бот — администратор канала, id канала вида `-100…`); MCP (`/mcp` в Claude Code, сервер `geo`, `MCP_DB_PASSWORD` не нужен). Для каждого шага — что должно появиться в блоке «Состояние системы». В конце — чек-лист невыполненных операционных проверок P2 (2.1–2.3, 3.8–3.9, 4.11, 5.10–5.11, 6.7, 7.6–7.7, 8.9–8.10, 9.5–9.7, 10.4, 11.5–11.6) по одной строке, текст брать из `docs/tasks/P2-mvp.md`; 9.5–9.7 — без шага с `MCP_DB_PASSWORD`.
  Готово, когда: файл есть, все перечисленные разделы и номера проверок P2 присутствуют; команды не содержат make и значений секретов.

- [x] 7.2 STATUS.md и CLAUDE.md
  Файлы: `docs/tasks/STATUS.md`, `CLAUDE.md`.
  Что сделать: строка P2: статус «выполнено (код)», коммит `fbcc1cb`, заметки — «проверки с ключами — docs/CHECKLIST.md». `CLAUDE.md`, раздел «Команды»: миграции применяются автоматически при старте web (`make migrate` — для ручного запуска); роль `mcp_reader` создаётся при старте web, `MCP_DB_PASSWORD` необязателен (без него пароль выводится из `POSTGRES_PASSWORD`). Больше ничего в CLAUDE.md не менять.
  Готово, когда: `git diff CLAUDE.md` — только раздел «Команды»; строка P2 обновлена.

- [x] 7.3 Итоговая проверка плана
  Файлы: — (только операции).
  Что сделать: выполнить «Готово, когда (весь план)» и записать результаты: тесты, линтер, `docker compose up -d --build`, `docker compose ps`, логи web и воркера (3 тика), `/health`, `/settings`, роль `mcp_reader`; перечислить тесты, которые закрывают ошибки пунктов 1–4.
  Готово, когда: все условия ниже выполнены, результаты в отчёте.

## Готово, когда (весь план)
- `docker compose exec -T web pytest -q` и линтер зелёные; все миграции (до `0013`) применяются на чистой базе (тесты на временной базе).
- `docker compose up -d --build` при пустых ключах: миграции применились сами, web `healthy` и открывается, воркер крутит тики без `Traceback` в логах (только предупреждения о ключах), блок «Состояние системы» показывает, чего не хватает.
- Роль `mcp_reader` создана автоматически, без `MCP_DB_PASSWORD`; MCP-сервер подключается как `mcp_reader`.
- Каждая ошибка из пунктов 1–4 закрыта тестом, который падал бы на старом коде: отказ 400 блокирует очередь; один неверный элемент роняет пачку; пропущенный пост роняет пачку; быстрый анализ и сводка повторяются бесконечно; пост, собранный после сводки, теряется; узкая метрика не досчитывается и посты отправляются повторно; `applies_to` не учитывается; исход прогноза пропадает после нового извлечения.

## Отчёт
В конце каждого пункта /auto пишет: подзадачи → коммиты; что проверено и как (команды и результат); что упрощено; сомнения (в том числе отступления субагентов от текста подзадачи); вопросы к пользователю. В конце плана — сводный отчёт по пунктам и список тестов, закрывающих ошибки пунктов 1–4. Ветку в `main` не сливать.
