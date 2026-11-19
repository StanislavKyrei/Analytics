# tests — pytest на реальном PostgreSQL, Telegram, LLM и Bot API подменены

Тестов много, многие файлы длиннее тысячи строк: целиком не читать, искать `grep -n "def test_" tests/<файл>` и читать диапазон. По ходу работы запускать файлы своего модуля (таблица ниже), весь набор — в конце.

## Точки входа
- `tests/conftest.py`: две фикстуры.
  - `migrated_db_url` (scope `session`): временная база с миграциями `alembic upgrade head`, одна на весь прогон. Заодно проверяет сами миграции.
  - `db` (на каждый тест): `Session`, привязанная к внешней транзакции с `join_transaction_mode="create_savepoint"`. `commit()` в тестируемом коде только закрывает savepoint, а в конце теста всё откатывается.
- `tests/dbutil.py`: `temp_database()` создаёт пустую базу `geo_test_<hex>` рядом с рабочей (адрес из `get_settings().database_url`) и удаляет её с `FORCE`; `alembic_config(url)` — конфиг Alembic под этот адрес. Нужны реальный PostgreSQL (JSONB, tsvector) и изоляция от данных запущенного приложения.
- Таблица «модуль → тесты» (по префиксу имени файла):

| Модуль | Файлы `tests/` |
|---|---|
| `core/llm_gateway/` | `test_llm_*.py` |
| `core/db/` (модели, миграции, `settings`) | `test_models.py`, `test_settings_store.py` |
| `core/collector/` | `test_telegram.py`, `test_channels.py`, `test_store.py`, `test_origins.py`, `test_login.py`, `test_accounts_login.py`, `test_worker_tasks.py`, `test_env_import.py` |
| `core/extraction/` | `test_extraction_*.py`, `test_prefilter.py`, `test_quotes.py` |
| `core/metrics/` | `test_metric_*.py` |
| `core/digest/` | `test_digest_*.py` |
| `core/profile/` | `test_profile*.py` |
| `core/questions/` | `test_questions_*.py` |
| `core/prompts.py`, `core/config.py`, `core/bot.py`, `core/topics.py` | `test_prompts.py`, `test_config.py`, `test_bot.py`, `test_topics.py` |
| `core/drafts.py`, `core/forecasts.py`, `core/worker_status.py` | `test_drafts.py`, `test_forecasts.py`, `test_worker_status.py` |
| `core/secrets_box.py`, `core/secrets_rekey.py`, `core/telegram_setup.py`, `core/alerts.py` | `test_secrets_box.py`, `test_secrets_rekey.py`, `test_telegram_setup.py`, `test_alerts.py` |
| `worker/` | `test_worker_health.py` (пульс, пинг монитора), `test_worker_status.py` (`record_status`); порядок шагов — `test_profile_quick.py`, шаги сводки, тезисов, `forecast_link` и `outcome_hint` в воркере — `test_digest_schedule.py` |
| `web/` | `test_web_*.py`, `test_health.py` |
| `mcp_server/` | `test_mcp_*.py` |
| `CLAUDE.md` всех папок, `docs/` | `test_docs.py` — страж: пути в документации существуют, миграции и тестовые файлы учтены, у каждой папки с кодом есть `CLAUDE.md` |

## Инварианты
- Схема тестовой базы строится из миграций, не из моделей (`Base.metadata.create_all` не используется): ограничения и индексы проверяются в том виде, в каком они в проде (`tests/test_models.py`).
- Telegram, LLM и Bot API — только моки, сети в тестах нет (корневой `CLAUDE.md`, правило 11). Образцы:
  - LLM-клиент (SDK): `FakeClient` и `make_response` — `tests/test_llm_client.py::test_retry_then_success_on_third_attempt`; паузы повторов подменяются `sleep=pauses.append`.
  - Вызов `call_llm` из кода-потребителя: `FakeLLM` с очередью ответов или исключений — `tests/test_extraction_step.py::test_batch_has_posts_of_one_channel`.
  - Telethon: `FakeClient` с `get_entity` и `get_messages` — `tests/test_telegram.py::test_get_channel_info`.
  - Bot API: `httpx.MockTransport` — `tests/test_bot.py::test_send_message_returns_message_id_and_builds_request`; в вебе `FakeSender` через `app.dependency_overrides[get_sender]` — `tests/test_web_drafts.py::test_publish_approved`.
- Раздел «Разработчик» в вебе (`tests/test_web_dev.py`): Bot API подменяется через `app.dependency_overrides[get_bot_api]` (`FakeBotApi` на `SimpleNamespace`: `get_me`, `check_publish_target`, `send_message`; при `send_message` и ошибке — `BotError`), вход в Telegram — через `[get_tg_login]` (`FakeTgLogin`: async `send_code`, `sign_in_code`, `sign_in_password`, возвращают `CodeSent`/`LoginResult`, ошибки — `LoginError`/`CodeExpired`/`LoginFloodWait`; список `calls` показывает, что для активного аккаунта фейк не вызывался). Код и пароль 2FA в ответах и на странице не встречаются — проверка `assert_no_secrets`.
- Тест не должен менять рабочую базу: данные только через `db` или `temp_database()`.

## Ловушки
- Код с собственной сессией не видит данные `db`: тестируемая функция получает сессию аргументом, а `session_factory` подменяется на `lambda: nullcontext(db)` (так в `tests/test_channels.py`, `tests/test_llm_ping.py`).
- Общей фикстуры веб-клиента нет: каждый `tests/test_web_*.py` объявляет свой `client` (`TestClient(app)`, `dependency_overrides[get_session]`, `monkeypatch.setattr("web.templating.session_factory", ...)`, в конце `dependency_overrides.clear()`). Копировать из соседнего файла.
- Тесты миграций (`upgrade`/`downgrade` на отдельной базе) берут `temp_database()`, а не `migrated_db_url`: общая база не должна быть откачена (`tests/test_models.py::test_migration_0011_downgrades_to_0010`).
- Роли PostgreSQL общие на весь кластер, а не на базу: тест роли `mcp_reader` создаёт временную роль и удаляет её (`reader_role` в `tests/test_mcp_role.py`).
- Для тестов нужны запущенный контейнер `db` и `DATABASE_URL` (приходит из `.env` через `env_file` контейнеров): запускать внутри контейнера `web`, а не на хосте.

## Как проверить
Команды запуска всех тестов и одного теста — в корневом `CLAUDE.md`, «Команды».

## Связи
- `core/db/CLAUDE.md`: миграции и модели, которые проверяют `tests/test_models.py` и `migrated_db_url`.
- `core/llm_gateway/CLAUDE.md`: контракт `call_llm`, который повторяет `FakeLLM`.
- `web/CLAUDE.md`: `get_llm`, `get_sender`, `get_bot_api`, `get_tg_login`, `get_session` для `dependency_overrides`.
