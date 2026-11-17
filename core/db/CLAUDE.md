# core/db — модели SQLAlchemy, сессия, доступ к настройкам, миграции Alembic

## Точки входа
- `core/db/models.py`: все таблицы; списки допустимых значений статусов — константы `CHANNEL_STATUSES`, `POST_STATUSES`, `DRAFT_STATUSES` и др.; `Base` — в `core/db/base.py`.
- `core/db/session.py`: `engine`, фабрика `SessionLocal` (`expire_on_commit=False`), `db_is_up()`. Сессию берут так: web — через `web/deps.py`, worker — `SessionLocal` передаётся в `worker/main.py`.
- `core/db/settings.py`: `get_setting(session, key, default)` и `set_setting(session, key, value)` — таблица `settings`. Ключи, дефолты, кто читает и пишет — `docs/ARCHITECTURE.md`, «Настройки (таблица settings)».
- `core/db/migrations/versions/`: миграции; `env.py` берёт метаданные из `Base.metadata`, адрес базы — из настроек или из `sqlalchemy.url`, который задают тесты.

## Инварианты
- Схема меняется только миграцией. Миграции применяются при старте web (`alembic upgrade head` в `docker-compose.yml`, сервис `web`); вручную — команда «Команды» в корневом `CLAUDE.md`.
- Новая миграция — отдельный файл `versions/NNNN_<что>.py`, где `NNNN` — следующий после последнего в `versions/` (сейчас последний `0022_questions.py`). `revision = "NNNN"`, `down_revision` — `revision` предыдущего: цепочка без ветвлений. Образец — самый новый файл (шапка `Revision ID` / `Revises` / `Create Date`, `upgrade`, `downgrade`).
- `downgrade` есть всегда и обратен `upgrade`; на миграции в `tests/test_models.py` есть тесты `test_migration_NNNN_…downgrades_to_…` (`upgrade` до прошлой версии, данные, `upgrade`, `downgrade`, снова `head`). Данные при откате не теряют молча: `0009` переводит `review` в `rejected`, `0004` удаляет только свои ключи настроек.
- Модель в `models.py` правят в той же подзадаче, что и миграцию. Расхождение моделей и миграций тесты сами не ловят: схему они строят из миграций, а не из моделей.
- Время — `DateTime(timezone=True)`, в базе UTC; показ в Asia/Tbilisi (`app_tz` в `core/config.py`) — задача слоя отображения, не этого пакета. `created_at` — `server_default=func.now()`.
- Настройки читает и пишет только `core/db/settings.py`. `set_setting` не коммитит — коммитит вызывающий.
- Новые ключи настроек, которые нужны сразу, кладёт миграция с `ON CONFLICT (key) DO NOTHING` (образец — `0004_llm_usage.py`): правка человека не перезаписывается.

### Идемпотентность держится на индексах
- `uq_posts_channel_msg` (`channel_id`, `tg_msg_id`) — один пост на пару канал + сообщение; повторный сбор делает upsert.
- `channels.tg_id` `unique` — один канал на Telegram-id; `NULL` допустим и не конфликтует.
- `uq_channels_username_live` — частичный: `lower(username)` уникален, кроме `status <> 'rejected'`; отклонённый канал можно поставить заново.
- `uq_prompts_kind_version` (`kind`, `version`) — номер версии промпта не повторяется.
- `uq_prompts_active_kind` — частичный по `is_active`: одна активная версия на `kind`.
- `uq_extractions_current` — частичный по `is_current`: одно текущее извлечение на пост.
- `uq_forecasts_extraction_claim` (`extraction_id`, `claim_local_id`) — один прогноз на утверждение извлечения.
- `uq_metric_values_post_metric_version` (`post_id`, `metric_id`, `metric_version`) — одно значение метрики на пост и версию.
- `uq_tg_accounts_active` — частичный по `is_active`: один активный аккаунт-коллектор; `uq_tg_accounts_phone` — телефон уникален, `NULL` не конфликтует.
- `uq_tg_targets_kind_chat` (`kind`, `chat_id`) — один чат на вид цели; `uq_tg_targets_default_publish` — частичный по `kind` `WHERE is_default`: один основной канал публикации; `ck_tg_targets_default_publish` — `is_default` только у `publish`.
- `tg_targets.bot_id` → `tg_bots` `ON DELETE RESTRICT` (бота с целями не удалить); `drafts.target_id` → `tg_targets` `ON DELETE SET NULL` (удаление канала не ломает историю черновиков).
- `uq_llm_providers_name` (`name`) — одно имя провайдера LLM; `uq_llm_models_provider_model` (`provider_id`, `model_name`) — одна модель с таким именем у провайдера; `ck_llm_providers_kind` — `kind` из `LLM_PROVIDER_KINDS`.
- `llm_models.provider_id` → `llm_providers` `ON DELETE RESTRICT` (провайдера с моделями не удалить); `llm_usage.model_id` → `llm_models` `ON DELETE SET NULL` (удаление модели не ломает историю расходов).
- `uq_gold_items_post` (`post_id`) — один эталон на пост; `gold_items.post_id` → `posts` и `gold_runs.prompt_id` → `prompts` без каскада (эталоны и прогоны не пропадают молча); `gold_runs.model_id` → `llm_models` `ON DELETE SET NULL` (имя модели остаётся в `gold_runs.model`). MCP эти таблицы не читает (`READER_TABLES` не меняется).
- `forecasts.condition`, `forecasts.hedge` — необязательный текст (условие прогноза и оговорка автора); ключ `settings.topics` кладёт миграция `0018`, `downgrade` удаляет колонки и ключ.
- `posts.text_hash` — sha256 (hex) от `normalize(text)`, считает `text_hash()` из `core/collector/store.py`; пустой текст после нормализации — `NULL`. Миграция `0019` заполняет его у существующих постов пачками по 500 копией `normalize` (`migration_normalize` в самом файле миграции: код приложения в миграциях не импортируют); копия и `text_hash()` должны совпадать — это проверяет `test_migration_0019_text_hash_matches_store`. Правишь `normalize` — правь и копию.
- `posts.reply_to_msg_id`, `grouped_id`, `media_kind`, `reactions`, `deleted_at`, `text_changed_at`, `channels.last_recheck_at` — NULL без умолчаний; `post_versions.post_id` → `posts` без каскада (как у остальных дочерних таблиц постов), индекс `ix_post_versions_post_id`. MCP `post_versions` не читает. `downgrade` `0019` удаляет таблицу, индексы и колонки.
- `posts.origin_post_id` — корневой оригинал пересылки или повтора (FK `posts.id`, `ON DELETE SET NULL`, `ix_posts_origin_post_id`); `NULL` — собственный пост. Всегда указывает на корень: у оригинала свой `origin_post_id` пуст. Миграция `0020` заполняет колонку SQL-ом для существующих постов: (а) `fwd_from_chat_id = channels.tg_id` и `fwd_from_msg_id = posts.tg_msg_id` (оба — «голый» id канала Telethon), (б) повтор ≥ 200 символов (`btrim`) по `text_hash` — самый ранний пост другого канала не более чем на 7 дней раньше; затем сжатие цепочек (не более 10 проходов). `downgrade` удаляет индекс и колонку.
- `uq_stories_key` (`key`) — один сюжет на ключ; `uq_story_posts_story_post` (`story_id`, `post_id`) — пост входит в сюжет один раз (запись — `ON CONFLICT DO NOTHING`); `uq_thesis_claims_thesis_claim` (`thesis_id`, `post_id`, `claim_local_id`) — одно утверждение на тезис, повтор обновляет `stance` и `digest_id`; `ck_thesis_claims_stance` — `stance` из `THESIS_STANCES` (`support`, `oppose`). `story_posts`, `theses`, `thesis_claims` ссылаются на `stories`, `posts`, `digests`, `channels` без каскада. `digests.theses_at`, `theses_attempts`, `theses_error` — учёт шага `theses` (не повторять платный вызов каждый тик); `channels.side_code` — код стороны из `settings.sides`, NULL — не задана. Миграция `0021` данными переносит сюжеты сводок последних 14 дней в `stories`/`story_posts` (ключ, последний заголовок, `first_seen_at`/`last_seen_at` — `created_at` первой и последней сводки; только существующие посты), чтобы `previous_stories` не оборвались; `ck_prompts_kind` + `theses`; `downgrade` удаляет таблицы и колонки, а промпты `theses` — до пересоздания CHECK (снимки теряют ссылку `prompt_id`). MCP новые таблицы не читает.
- `ix_questions_text_trgm` — GIN по `questions.text` (`gin_trgm_ops`, расширение `pg_trgm`, его создаёт миграция `0022`): поиск похожих через `similarity()`; `ix_questions_deadline`, `ix_forecasts_question_id` — обычные. `ck_questions_outcome` — `outcome` из `FORECAST_OUTCOMES`; `ck_forecasts_polarity` — `forecasts.polarity` из `FORECAST_POLARITIES` (`same`, `opposite`); `ck_forecasts_question_polarity` — `question_id IS NULL OR polarity IS NOT NULL` (прогноз с вопросом всегда с полярностью). `questions.merged_into_id` → `questions` `ON DELETE SET NULL`; `forecasts.question_id` → `questions` без каскада. `forecasts.link_attempts` (default 0) — попытки шага `forecast_link`; `questions.hint`, `hint_at` — подсказка исхода. Миграция `0022` добавляет `ck_prompts_kind` + `forecast_link`; `downgrade` удаляет таблицу и колонки (вместе с привязками прогнозов к вопросам), промпты `forecast_link` — до пересоздания CHECK, расширение `pg_trgm` не удаляет. MCP новую таблицу не читает.
- `metrics.code` `unique`; `settings.key` — первичный ключ, на нём построен upsert в `set_setting`.

## Ловушки
- `alembic revision` (`make revision`) создаёт файл по `script.py.mako` со случайным `revision` и старым стилем `Union[...]`. Приведите вручную: `revision = "NNNN"`, имя файла `NNNN_….py`, `str | None` как в 0013.
- Частичные индексы и `ix_posts_search` (GIN) живут только в миграциях: `Base.metadata.create_all` их не создаст. Тесты поднимают схему через `alembic upgrade head` (`tests/conftest.py`, `tests/dbutil.py`).
- `posts.search` — вычисляемый tsvector (`SEARCH_EXPR`, русский + английский), `persisted`. Его не пишут, и в `INSERT` его нет.
- Допустимые значения статусов записаны дважды: в константах `models.py` и в тексте `CHECK` миграции. Новый статус — это миграция, которая пересоздаёт `ck_*` (образец — `0009_channel_review.py`), плюс правка константы. Забыть одно из двух мест легко.
- `mcp_reader` читает только таблицы из `READER_TABLES` в `mcp_server/db_role.py` (права выдаются при каждом старте `web`, `GRANT` в миграции не нужен). Новая таблица для MCP по умолчанию закрыта; если она нужна MCP-запросам — добавить её в `READER_TABLES` и перезапустить `web`. Таблицы с секретами в список не добавлять.

## Как проверить
- Тесты: `tests/test_models.py` (ограничения, индексы, откаты миграций), `tests/test_settings_store.py`. Команды — в корневом `CLAUDE.md`, «Команды». Фикстуры базы (`db`, `migrated_db_url`, `temp_database`) — `tests/CLAUDE.md`.
- Новая таблица или колонка: тест умолчаний, тест каждого `CHECK` / уникального ограничения, тест отката по образцу `test_migration_0013_adds_cursor_columns_and_downgrades_to_0012`.

## Связи
- `docs/ARCHITECTURE.md`, «Миграции» (таблица 0001–0022), «Настройки (таблица settings)», «Статусы каналов и постов».
- `mcp_server/db_role.py` — роль только на чтение поверх этих таблиц.
- Запись и upsert по этим индексам делают `core/collector/`, `core/extraction/`, `core/metrics/`, `core/digest/`.
