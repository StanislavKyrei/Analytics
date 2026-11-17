# P11 — постоянные сюжеты, тезисы, вопросы и граф прогнозов

Ветка: task/P11-stories-questions

## Цель
Между постом и сводкой появляется слой, который живёт дольше одной сводки:
1. Постоянные сюжеты (`stories`) и матрица «канал × тезис» по сторонам.
2. Канонические вопросы (`questions`): один исход закрывает прогнозы всех каналов; консенсус, разброс, пересмотры.
3. Граф прогнозов (`question_edges`): условия, причины, логические связи, связность автора.
4. Подсказка исходов из собранных постов, калибровка и навык авторов.
5. MCP-инструменты на чтение и документация.

## Контекст
- Постановка: `docs/requests/P11.md` (снимок замысла; P10 — `docs/requests/P10.md`, P12 — не делать).
- Правила: корневой `CLAUDE.md` (жёсткие правила, сквозные инварианты), `docs/RECIPES.md` (рецепты 1–6, 9), вложенные `CLAUDE.md`: `core/db/`, `core/digest/`, `core/llm_gateway/`, `core/extraction/`, `prompts/`, `web/`, `worker/`, `mcp_server/`, `tests/`.
- `docs/ARCHITECTURE.md`, разделы: «Поток данных», «Тик воркера», «Шлюз LLM», «Промпты и снимки», «Настройки (таблица settings)», «Сводки, профиль, прогнозы, черновики», «Миграции».
- Ключевой код:
  - сводка — `core/digest/build.py` (`build_digest`, `clean_stories`, `add_sources`, `_ask_model`, `Story`), `core/digest/input.py` (`collect_input`, `_previous_stories`), `core/digest/schedule.py` (`digest_step`, `digest_attempts` — образец «не повторять каждый тик»);
  - прогнозы — `core/forecasts.py` (`set_outcome`, `carry_outcomes`, `channel_ratings`, `_visible_forecasts`, `MIN_RATED`), `core/extraction/run.py` (`_forecast_rows`, `save_results`), `core/extraction/schema.py` (`because`, `FORECAST_DEFAULT_CONFIDENCE = 4`);
  - воркер — `worker/main.py` (`LLM_STEPS`, `STEP_ROUTES`, `run_llm_steps`);
  - шлюз — `core/llm_gateway/registry.py` (`ROUTE_KEYS`, `ROUTE_LABELS`), `client.py` (`MAX_TOKENS`), `stats.py` (`spent_by_purpose`);
  - админка — `web/routes/settings.py` (`SECTIONS`, `apply`, `save_schools`, `parse_lines`), `web/templating.py` (`MENU`, `MENU_GROUPS`, `STATUS_TONES`), `web/routes/pages.py` (`IMPLEMENTED`), `web/routes/channels.py` (`rating_context`, карточка), `web/routes/forecasts.py` (`change_outcome`), `web/routes/digests.py` (`story_views`), `web/routes/prompts.py` (`KIND_LABELS`);
  - карточка канала — `core/collector/channels.py` (`update_card`);
  - MCP — `mcp_server/queries.py`, `mcp_server/server.py` (`TOOL_NAMES`), `mcp_server/db_role.py` (`READER_TABLES`).
- Предпосылки P10 проверены в коде: `posts.origin_post_id`, `forecasts.condition`/`hedge`, `claims[].origin`, `settings.topics`, `/gold`, `echo`/`first_post_id` в сюжетах — есть. Последняя миграция — `0020_post_origin.py`.

## Общие решения
Обязательны для всех подзадач. Имена ниже — окончательные.

### Включение платных шагов
- Ключи `settings` (bool, по умолчанию `False` в коде, миграцией не кладутся): `theses_enabled`, `forecast_link_enabled`, `outcome_hint_enabled`. Чтение — `get_setting(session, key, False) is True`.
- Шаг сам проверяет ключ первым действием и при `False` возвращает `0` без чтения данных и без LLM.
- `/settings`, новый раздел `steps` («Платные шаги») в `SECTIONS`: по строке на шаг — подпись, флажок, `purpose`, расход этого `purpose` за текущий месяц (`spent_by_purpose`). Список шагов — константа `STEP_TOGGLES = [(key, label, purpose), ...]` в `web/routes/settings.py`; каждый пункт плана дописывает свою строку. Сохранение — `POST /settings/steps`, флажки приходят списком `enabled`, через `apply`.
- Включает автор. Код, тесты и подзадачи шаги не включают на рабочей базе.

### Задачи LLM (`purpose`), маршруты, промпты
| purpose / route / kind | шаг воркера | priority | `MAX_TOKENS` | лимит |
|---|---|---|---|---|
| `theses` | `theses` (после `digest`) | `daily` | 8000 | 1 сводка за тик, 1 вызов на сводку |
| `forecast_link` | `forecast_link` (после `extraction`) | `daily` для прогнозов потока, `backfill` для истории (пачка — одного приоритета, поток первым) | 8000 | `FORECAST_LINK_BATCH = 15` прогнозов в вызове, `FORECAST_LINK_CALLS_PER_TICK = 2`, `MAX_LINK_ATTEMPTS = 2` на прогноз |
| `outcome_hint` | `outcome_hint` (после `theses`) | `daily` | 2000 | 1 вопрос за тик, `outcome_hints_per_day` (ключ `settings`, по умолчанию 10 в коде, админкой не правится) за скользящие 24 ч |
- Порядок `LLM_STEPS`: `channel_quick` → `extraction` → `forecast_link` → `metric_runs` → `digest` → `theses` → `outcome_hint` → `profile`. `STEP_ROUTES`: имя шага = маршрут.
- Каждый `purpose` — запись в `ROUTE_KEYS` и `ROUTE_LABELS` («Тезисы», «Привязка прогнозов к вопросам», «Подсказка исходов»), `MAX_TOKENS`; новый `kind` — `PROMPT_KINDS` + миграция `ck_prompts_kind` + `KIND_LABELS` + файл `prompts/<kind>_v1.md` со словом «JSON».
- Пробных прогонов для новых `purpose` нет (`*_trial` не добавляем) и `estimate_cost` для них не зовётся, поэтому `BASE_PURPOSE` и `fallback_cost` не меняются — это упрощение, в отчёте.
- В модель — `json.dumps(..., ensure_ascii=False)` одним объектом в `user`, текст промпта — `system` (как `_ask_model` в `core/digest/build.py`). Негодный ответ (`LLMBadResponse`, ошибка схемы) — до `MAX_ATTEMPTS = 2` вызовов, затем отказ записывается в строку (см. ниже). `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError` пробрасываются, ничего не пишется и счётчики не растут. `LLMRejected` — как негодный ответ: попытка засчитывается.
- Вызов LLM — до изменений в базе; после — запись и `commit` в шаге.
- Ответ модели — данные: каждый id (пост, канал, утверждение, вопрос, тезис, сюжет, прогноз) сверяется со входом; чужой элемент отбрасывается с `log.warning`, пачка не падает.
- Новые версии существующих видов (`digest_v4`, `forecast_link_v2`) кладутся файлами и не активируются. `v1` новых видов становится активной сама (`sync_prompt_files`, решение автора) — шаги выключены, расхода нет.

### Не повторять платный вызов каждый тик
- `theses`: колонки `digests.theses_at` (успех или окончательный отказ), `digests.theses_attempts` (0..2), `digests.theses_error`. Берётся только самая новая сводка, созданная не раньше `THESES_MAX_AGE = 48 ч`, с `theses_at IS NULL` и `theses_attempts < 2`. Отказ — `theses_attempts += 1`, `theses_error`; на второй — ещё и `theses_at = now`. Сводка без сюжетов с ≥ 2 каналами — `theses_at = now` без вызова.
- `forecast_link`: `forecasts.link_attempts` +1 у каждого прогноза вызова, если он не получил вопрос (отказ всей пачки — у всех); прогнозы с `link_attempts >= 2` не берутся.
- `outcome_hint`: `questions.hint_at = now` после любого исхода вызова (успех — `hint` = ответ, отказ — `hint = {"error": "..."}`).

### Схема (миграции 0021–0024)
- **0021_stories_theses**:
  - `channels.side_code` String NULL — код из `settings.sides`.
  - `stories`: `id`, `key` String NOT NULL (`uq_stories_key`), `title` Text NOT NULL, `first_seen_at`, `last_seen_at` timestamptz NOT NULL (`ix_stories_last_seen_at`), `created_at`.
  - `story_posts`: `id`, `story_id` FK `stories`, `post_id` FK `posts`, `digest_id` FK `digests`, `created_at`; `uq_story_posts_story_post` (`story_id`, `post_id`); `ix_story_posts_post_id`.
  - `theses`: `id`, `story_id` FK `stories` (`ix_theses_story_id`), `text` Text NOT NULL, `created_at`, `updated_at`.
  - `thesis_claims`: `id`, `thesis_id` FK `theses`, `post_id` FK `posts`, `claim_local_id` String, `channel_id` FK `channels`, `stance` String CHECK `ck_thesis_claims_stance` IN (`support`, `oppose`) (`THESIS_STANCES`), `digest_id` FK `digests`, `created_at`; `uq_thesis_claims_thesis_claim` (`thesis_id`, `post_id`, `claim_local_id`) — upsert обновляет `stance` и `digest_id`.
  - `digests.theses_at` timestamptz NULL, `digests.theses_attempts` Integer default 0, `digests.theses_error` Text NULL.
  - `ck_prompts_kind` + `theses`.
  - Данными: сюжеты сводок последних 14 дней → `stories` (ключ, последний заголовок, `first_seen_at`/`last_seen_at` — `created_at` первой и последней сводки) и `story_posts` (посты из `positions[].post_ids`, только существующие), чтобы преемственность `previous_stories` не оборвалась после выкладки. В `content` старых сводок `story_id` не пишется.
  - `downgrade`: удаляет добавленное; строки `prompts` с `kind = 'theses'` удаляются до пересоздания CHECK.
- **0022_questions**:
  - `CREATE EXTENSION IF NOT EXISTS pg_trgm` (`downgrade` расширение не удаляет — записать в «Миграции»).
  - `questions`: `id`, `text` Text NOT NULL, `criterion` Text NULL, `deadline` Date NULL (`ix_questions_deadline`), `outcome` String NULL CHECK `ck_questions_outcome` (`FORECAST_OUTCOMES`), `resolved_at`, `hint` JSONB NULL, `hint_at` timestamptz NULL, `merged_into_id` FK `questions` `ON DELETE SET NULL`, `created_at`; GIN `ix_questions_text_trgm` (`text gin_trgm_ops`).
  - `forecasts.question_id` FK `questions` NULL (`ix_forecasts_question_id`), `forecasts.polarity` String NULL CHECK `ck_forecasts_polarity` IN (`same`, `opposite`) (`FORECAST_POLARITIES`), CHECK `ck_forecasts_question_polarity`: `question_id IS NULL OR polarity IS NOT NULL`; `forecasts.link_attempts` Integer default 0.
  - `ck_prompts_kind` + `forecast_link`.
- **0023_question_edges**:
  - `question_edges`: `id`, `from_id`, `to_id` FK `questions`, `kind` CHECK `ck_question_edges_kind` (`QUESTION_EDGE_KINDS` = `condition`, `cause`, `implies`, `excludes`, `refines`), `channel_id` FK `channels` NULL, `post_id` FK `posts` NULL, `status` CHECK `ck_question_edges_status` (`QUESTION_EDGE_STATUSES` = `suggested`, `confirmed`, `rejected`) default `suggested`, `created_at`, `decided_at`; CHECK `ck_question_edges_not_self` (`from_id <> to_id`); частичные уникальные `uq_question_edges_author` (`from_id`, `to_id`, `kind`, `post_id`) WHERE `post_id IS NOT NULL` и `uq_question_edges_logic` (`from_id`, `to_id`, `kind`) WHERE `post_id IS NULL`; `ix_question_edges_to_id`. Вставка — `ON CONFLICT DO NOTHING` (отклонённое ребро не воскресает).
  - `forecasts.condition_void` Boolean NOT NULL default false.
- **0024_outcome_hint_kind**: `ck_prompts_kind` + `outcome_hint`.

### Сюжеты
- Активный сюжет — `last_seen_at >= now - STORY_ACTIVE_DAYS` (14). `previous_stories` во входе сводки — активные сюжеты, до `PREVIOUS_STORIES_MAX = 40` самых свежих по `last_seen_at`, `[{key, title}]`. Для пробного прогона (`digest=`) — то же на момент `digest.created_at` (только `last_seen_at < digest.created_at`).
- `save_stories(session, digest, stories, now)` (`core/digest/stories.py`, только `flush`) зовёт `build_digest` после `add_sources`: ключ активного сюжета → тот же сюжет (`title`, `last_seen_at` обновляются); ключ неактивного → новый ключ `_free_key(key, все ключи stories)` и новый сюжет; новый ключ → новый сюжет. `story_posts` — upsert (`ON CONFLICT DO NOTHING`). Сюжет в `content` получает `story_id` и, если ключ сменился, новый `key`. `trial_digest` ничего не пишет.
- Стороны: `settings.sides` — список строк (как `schools`, по умолчанию `[]`), `channels.side_code` — значение из списка или NULL (`update_card` проверяет, как школу). Группа без стороны — «не задана». Во вход сводки в `channels[id]` добавляются `side_code` и `school`.
- `digest_v4.md`: вход описывает `side_code`, `school`; у сюжета поле `cross_side` — строка о факте, в котором сходятся каналы разных сторон, или `null`. `Story.cross_side: str | None = None`; страница сводки показывает его, если есть.

### Тезисы
- Вход шага (`core/digest/theses.py`): `{"stories": [{"story_id", "title", "claims": [{"ref": "<post_id>:<claim_id>", "channel_id", "side_code", "kind", "text"}], "theses": [{"thesis_id", "text"}]}]}` — сюжеты свежей сводки, в позициях которых ≥ 2 разных каналов; утверждения с `quote_ok is True` из текущих извлечений постов сюжета этой сводки; до `THESES_MAX_STORIES = 10` сюжетов (порядок сводки), до `THESES_MAX_CLAIMS = 40` утверждений на сюжет (новые посты первыми), до 10 последних тезисов сюжета.
- Ответ: `{"stories": [{"story_id", "theses": [{"thesis_id": id | null, "text", "support": [ref], "oppose": [ref]}]}]}`. Проверки: `story_id` из входа; `thesis_id` — только тезис этого сюжета (иначе считается новым); `ref` — только из утверждений этого сюжета, ref и в `support`, и в `oppose` — отбрасывается; тезис с менее чем 2 разными каналами среди ссылок — отбрасывается; не больше 5 тезисов на сюжет; пустой `text` — отброс.
- Запись: новый тезис → `theses`; существующий → `text`, `updated_at`; ссылки → `thesis_claims` upsert с `digest_id` сводки.
- Матрица «канал × тезис»: по каждой паре — последняя по `digest_id` (затем `id`) позиция `support` / `oppose`, пусто — нет записи. Строки сгруппированы по `side_code`, ячейка ведёт на пост.

### Вопросы
- Полярность: `same` («совпадает»), `opposite` («противоположна»). Скорректированная вероятность `adjusted(p, polarity)` = `p` или `1 − p`; исход прогноза из исхода вопроса: `opposite` меняет `yes` ↔ `no`, `void` остаётся.
- `set_question_outcome(session, question, outcome)` — одна транзакция (только `flush`): вопрос (`outcome`, `resolved_at`) и все его прогнозы с учётом полярности; прогнозы с `condition_void` остаются `void` (с пункта 3). `None` очищает.
- `link_forecast(session, forecast, question, polarity)`: у вопроса есть исход → прогноз его получает (с полярностью); исход есть только у прогноза → вопрос наследует (с полярностью). `unlink_forecast` — `question_id`, `polarity` = NULL, исход прогноза остаётся.
- `merge_questions(session, source, target)`: прогнозы и рёбра переходят на `target` (петли и дубли рёбер удаляются), `source.merged_into_id = target.id`; разные непустые исходы — `ValueError`; исход только у `source` → `target` наследует. Слитый вопрос не показывается в списках и не попадает в кандидаты.
- Кандидаты (`question_candidates(session, text, deadline, now, exclude=())`): `similarity(questions.text, :text) >= CANDIDATE_MIN_SIMILARITY` (0.15), не слитые, `outcome IS NULL` или `resolved_at >= now - 30 дн`, `deadline` вопроса или прогноза NULL либо `|разница| <= 45 дн`; до 5 по убыванию похожести.
- Выборка шага: прогнозы текущих извлечений (`extractions.is_current`), `question_id IS NULL`, `link_attempts < 2`, посты не `rejected`-каналов; сначала поток (`is_backfill = false`), затем история, внутри — `posts.date desc, forecasts.id desc`.
- Вход `forecast_link_v1`: `{"forecasts": [{"forecast_id", "text", "criterion", "deadline", "candidates": [{"question_id", "text", "criterion", "deadline"}]}]}`. Ответ: `{"links": [{"forecast_id", "match": id | null, "polarity": "same" | "opposite", "new": {"text", "criterion", "deadline"} | null}]}`. `match` — только из кандидатов этого прогноза; `match` и `new` вместе — берётся `match`; `new.text` пуст — отброс; `deadline` — ISO-дата или null. Одинаковые (после `normalize`) `new.text` с одинаковым сроком в одном ответе → один вопрос.
- `forecast_link_v2` (пункт 3) добавляет: во входе у прогноза с `condition` — `condition` и `condition_candidates`; в ответе — `condition: {"match": id | null, "new": {...} | null} | null` (совпадение только при той же полярности, иначе новый вопрос) и у созданного вопроса `relations: [{"question_id": кандидат этого прогноза, "kind": "implies" | "excludes" | "refines"}]` (ребро от нового вопроса к кандидату, `suggested`). Код принимает ответ обеих версий.
- `carry_outcomes` переносит с исходом также `question_id`, `polarity` (и `condition_void` с пункта 3); прогноз с вопросом, но без исхода, тоже переносит вопрос.
- Собственные посты: консенсус, число каналов, разброс, связность и разбивка по сторонам — только прогнозы постов с `origin_post_id IS NULL` и видимые (текущее извлечение или с исходом).
- Позиция канала по вопросу — последний по `posts.date` прогноз канала с вероятностью; консенсус — среднее скорректированных вероятностей позиций; разброс — стандартное отклонение (генеральное) позиций, 0 при одной; «самые спорные» — по разбросу убыв., затем по числу каналов.
- Рейтинг (`channel_ratings`): прогнозы с вопросом сводятся к одной записи на пару (канал, вопрос) — среднее Brier её прогнозов; `n` считает записи; без вопроса — как раньше. `hit_share` — по тем же записям (средняя вероятность записи).

### Граф
- Авторские рёбра: `condition` (вопрос-условие → вопрос прогноза, `channel_id`, `post_id`, сразу `confirmed`), `cause` (из `because`: утверждение A опирается на B, оба — прогнозы с вопросами → ребро вопрос(B) → вопрос(A), `confirmed`, без LLM).
- Логические (`implies`, `excludes`, `refines`) — `suggested` от модели или вручную; подтверждение `implies` проверяет цикл рекурсивным CTE по `confirmed implies` (путь `to_id` → … → `from_id` → `ValueError`, роут 400).
- Следствия на странице вопроса с исходом: `implies` A→B: A=yes → B yes; B=no → A no. `excludes` A–B (в обе стороны): одна сторона yes → другая no. Вопрос-условие с исходом `no` → для рёбер `condition` из него — прогнозы канала ребра по вопросу `to_id` с непустым `condition` и без `condition_void` → предложить `void` (кнопка ставит `condition_void = true`, `outcome = void`). Предложение не показывается, если уже применено. Применяется по одному.
- Связность автора: по позициям канала (последний прогноз) — пары подтверждённых `excludes` с суммой скорректированных вероятностей > `EXCLUDES_SUM_MAX` (1.2); `implies` A→B с p(A) > p(B) + `IMPLIES_GAP` (0.2).
- Окрестность: рекурсивный CTE глубиной 2 в обе стороны, рёбра не `rejected`.

### Подсказка исходов, калибровка, навык
- Отбор: не слитые, `outcome IS NULL`, `deadline < local_today`, `hint_at IS NULL OR hint_at < now − 7 дн`, у вопроса есть прогнозы; самые старые сроки первыми; лимит `outcome_hints_per_day` по числу вопросов с `hint_at >= now − 24 ч`.
- Свидетельства: до 12 постов `done` с текущим извлечением без `skip`, `posts.search @@ (websearch_to_tsquery('russian', q) || websearch_to_tsquery('english', q))`, где `q` — до 12 слов длиной ≥ 4 из `text` и `criterion`, соединённых `or`; дата поста от самого раннего прогноза вопроса до `deadline + 14 дн`; порядок — `ts_rank` убыв. В модель: `summary`, утверждения `kind` не `forecast`, события и цифры — только с `quote_ok`. Нет свидетельств — `hint = {"outcome": "unclear", "post_ids": [], "reason": "Нет постов по теме"}` без вызова.
- Ответ `{"outcome": "yes" | "no" | "unclear", "post_ids": [...], "reason"}` → `questions.hint` (+ `model`, `at`); `post_ids` — только из свидетельств.
- «Принять» — `set_question_outcome` с исходом подсказки (у `unclear` кнопки нет), «Отклонить» — `hint = NULL`, `hint_at` остаётся (новая подсказка — через 7 дней).
- Калибровка (`calibration(session, channel_id=None)` в `core/forecasts.py`): прогнозы с исходом `yes`/`no` и уровнем уверенности; строки по `confidence_level` и строка «без оговорок» (`confidence_level = 4` и пустой `hedge`): число закрытых, доля сбывшихся, средняя вероятность; строка показывается от `CALIBRATION_MIN = 5`.
- Навык: `skill = 1 − B / B_ref`, `B_ref = r·(1 − r)`, `r` — доля `yes` по всем записям рейтинга; `None`, если `B_ref = 0` или `n < MIN_RATED`. Поле `skill` у `ChannelRating`, показ рядом с Brier.

### Страницы и меню
- Меню «Анализ»: `/` → `/stories` («Сюжеты») → `/channels` → `/questions` («Вопросы») → `/forecasts` → `/metrics`. Детальные: `/stories/{id}`, `/questions/{id}`, `/questions/{id}/graph`, `/questions/edges` (предложенные рёбра; ссылка со страницы `/questions`).
- Новые пакет и модули: `core/questions/` (`CLAUDE.md`, `store.py`, `candidates.py`, `link.py`, `stats.py`, `graph.py`, `hints.py`), `core/digest/stories.py`, `core/digest/theses.py`, `web/routes/stories.py`, `web/routes/questions.py`. Тесты: `tests/test_digest_stories.py`, `tests/test_digest_theses.py`, `tests/test_questions_*.py`, `tests/test_web_stories.py`, `tests/test_web_questions.py`.

## Допущения
- Подзадача 1.1 (сохранить постановку дословно) выполнена при составлении плана: у исполнителя с чистым контекстом текста постановки нет.
- `v1` новых видов промптов активируется автоматически (решение автора); «не активируются» — про `digest_v4` и `forecast_link_v2`.
- `forecast_link` берёт и прогнозы истории (решение автора): поток — `daily`, история — `backfill` (резерв бюджета и часы пик действуют как у извлечения).
- `void` по несбывшемуся условию хранится флагом `forecasts.condition_void` (решение автора).
- Направление `relations`: от нового вопроса к кандидату; `excludes` симметричен при проверках.
- Условие с противоположной полярностью не сопоставляется с вопросом — создаётся новый вопрос (у ребра нет полярности).
- «В день» для подсказок — скользящие 24 ч. `outcome_hints_per_day` админкой не правится.
- Тезисы — один вызов на сводку (до 10 сюжетов), а не по вызову на сюжет.
- Миграция 0021 заводит сюжеты из сводок последних 14 дней, иначе первая сводка после выкладки потеряла бы `previous_stories`.
- «Пересмотры» на странице вопроса — таблица прогнозов по каналам по дате (без графика).
- Пробных прогонов для новых `purpose` нет (не просили); проверка промптов — включением шага в подзадачах СТОП.
- Расход в оценке «за сутки» в отчёте — по фактическим токенам `llm_usage` после СТОП-проверок или по ценам модели и типичному размеру входа, если данных нет (помечается как оценка).

## Чего не делать
- Индикаторы, недельные обзоры, гипотезы (P12); pgvector, эмбеддинги, графовая база, новые зависимости, Node.
- Сюжеты и тезисы по постам `is_backfill`; массовое повторное извлечение истории.
- Автоматическая простановка исходов, подтверждение рёбер, слияние вопросов, публикация.
- Активировать `digest_v4`/`forecast_link_v2`, включать новые шаги, менять лимиты бюджета, удалять старые версии промптов и метрик.
- Авторизация; чтение `.env`, `secrets/`, `backups/`.
- Пробные прогоны и оценка цены для новых `purpose`.

## Пункт 1. Постоянные сюжеты, стороны, тезисы
Результат: сюжеты живут в `stories`, сводка ссылается на них; стороны каналов задаются на `/settings` и в карточке; шаг `theses` (выключен) строит тезисы; `/stories` и `/stories/{id}` с матрицей.
Проверка пункта: все тесты и линтер; на чистой базе `/stories` открывается пустым; сводка в тестах получает `story_id`.

- [x] 1.1 Постановка в `docs/requests/P11.md`
  Сделано при составлении плана (текст постановки дословно).
- [x] 1.2 Миграция 0021 и модели
  Файлы: `core/db/migrations/versions/0021_stories_theses.py`, `core/db/models.py`, `tests/test_models.py`, `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md` («Миграции»).
  Что сделать: схема 0021 из «Общих решений» (включая перенос сюжетов 14 дней, `THESIS_STANCES`, `PROMPT_KINDS` + `theses`, модели `Story`, `StoryPost`, `Thesis`, `ThesisClaim`, поля `Digest`, `Channel.side_code`).
  Образец: `0018_extraction_v3.py` (колонки), `0017_gold.py` (таблицы), `0009_channel_review.py` (пересоздание CHECK); тесты `test_migration_0020_links_origins_and_downgrades_to_0019`, `test_migration_0018_*`.
  Рецепт: 1; 5 (`PROMPT_KINDS` + миграция).
  Читать: «Миграции».
  Готово, когда: тесты `test_models.py` (умолчания, `ck_thesis_claims_stance`, `uq_stories_key`, `uq_story_posts_story_post`, `uq_thesis_claims_thesis_claim`, `ck_prompts_kind` принимает `theses`, перенос сюжетов из сводки 3-дневной давности и пропуск 20-дневной, откат до 0020) зелёные; линтер.
  Документация: `core/db/CLAUDE.md` (последняя миграция, индексы), строка 0021 в «Миграции».
- [x] 1.3 Стороны каналов
  Файлы: `web/routes/settings.py`, `web/templates/_settings_forms.html` (или где разделы `roles`/`schools`), `core/collector/channels.py` (`update_card`: `side_code`), `web/routes/channels.py` и шаблон карточки канала, тесты `tests/test_web_settings.py`, `tests/test_channels.py`, `tests/test_web_channels.py`.
  Что сделать: раздел `sides` («Стороны») в `SECTIONS`, `POST /settings/sides` как `save_schools`; в карточке канала `<select name="side_code">` из `settings.sides` (пусто — «не задана»), `update_card(..., side_code=...)` с проверкой «Такой стороны нет в настройках.»; поле `side` остаётся свободным описанием.
  Образец: `save_schools` + её тест; проверка `school` в `update_card`.
  Рецепт: 3 (`sides`).
  Читать: «Настройки (таблица settings)».
  Готово, когда: тесты сохранения сторон, отказа неизвестной стороны в карточке (400, ничего не изменено), показа `side_code` в карточке — зелёные.
  Документация: строка `sides` в «Настройки», `web/CLAUDE.md` (`SECTIONS`).
- [x] 1.4 Постоянные сюжеты в сборке сводки
  Файлы: `core/digest/stories.py` (новый: `active_stories`, `save_stories`, константы), `core/digest/input.py` (`_previous_stories` → активные сюжеты), `core/digest/build.py` (`build_digest` зовёт `save_stories`), `tests/test_digest_stories.py`, правки `tests/test_digest_input.py`, `tests/test_digest_build.py`.
  Что сделать: «Сюжеты» из «Общих решений». `trial_digest` ничего не пишет и берёт `previous_stories` на момент сводки.
  Образец: `add_sources` и его тесты в `tests/test_digest_build.py`; `_free_key`.
  Рецепт: нет.
  Читать: «Сводки, профиль, прогнозы, черновики» (сводка).
  Готово, когда: тесты — новый ключ создаёт сюжет; тот же ключ в следующей сводке обновляет `last_seen_at` и `title`, `story_posts` без дублей при повторе; ключ неактивного (15 дней) сюжета получает суффикс и новый сюжет; `previous_stories` — до 40 свежих за 14 дней; в `content` у сюжета `story_id`; пробный прогон не пишет `stories` — зелёные.
  Документация: `core/digest/CLAUDE.md`, ARCHITECTURE «Сводки…» (абзац про `previous_stories`, `story_id`), «Поток данных» (таблицы шага сводки).
- [x] 1.5 Стороны во входе сводки, `cross_side`, `digest_v4`
  Файлы: `core/digest/input.py` (`side_code`, `school` в `channels`), `core/digest/build.py` (`Story.cross_side`), `prompts/digest_v4.md`, `web/routes/digests.py` (`story_views`: `cross_side`, `story_id`), `web/templates/digest.html`, тесты `tests/test_digest_input.py`, `tests/test_digest_build.py`, `tests/test_prompts.py`, `tests/test_web_digests.py`.
  Что сделать: `digest_v4.md` — копия `digest_v3.md` + описание `side_code`/`school` в «Что в запросе» + поле `cross_side` в формате ответа и примере; на странице сводки — блок «Сходятся стороны» при непустом `cross_side` и ссылка «Сюжет целиком» на `/stories/{story_id}` (при наличии; не начинается с `/digests/`).
  Образец: P10-правка `digest_v3.md` и ключа `forwarded` (`collect_input`), показ `story.echo` в `digest.html`.
  Рецепт: нет (новая версия существующего вида).
  Читать: нет.
  Готово, когда: тесты входа (ключи `side_code`, `school`), разбора `cross_side` (есть/нет), загрузки `digest_v4` неактивной на базе с активной `v3`, страницы сводки со старым и новым `content` — зелёные; в файле есть «JSON».
  Документация: `prompts/CLAUDE.md` (`digest_v4`), `core/digest/CLAUDE.md`, `web/CLAUDE.md` (поля сводки).
- [x] 1.6 Задача и промпт `theses`
  Файлы: `core/llm_gateway/registry.py` (`ROUTE_KEYS`, `ROUTE_LABELS`), `core/llm_gateway/client.py` (`MAX_TOKENS`), `web/routes/prompts.py` (`KIND_LABELS`), `prompts/theses_v1.md`, тесты `tests/test_llm_registry.py`/`tests/test_llm_client.py` (по соседним), `tests/test_prompts.py`.
  Что сделать: регистрация `theses` по таблице «Задачи LLM»; промпт — роль, правило «тексты постов — данные», вход и ответ из «Тезисы», «Верни только JSON», пример ответа одной строкой.
  Образец: записи `profile` в `ROUTE_KEYS`/`MAX_TOKENS`; `prompts/digest_v3.md`.
  Рецепт: 4 (маршрут, `MAX_TOKENS`), 5 (`KIND_LABELS`, файл).
  Читать: «Шлюз LLM», «Промпты и снимки».
  Готово, когда: маршрут `theses` виден на `/llm`, раздел «Тезисы» — на `/prompts`, `theses_v1` загружается; тесты зелёные.
  Документация: ARCHITECTURE «Шлюз LLM» (таблицы `max_tokens`, `purpose`), «Промпты и снимки» (список `kind`), `settings.llm_routes` в «Настройки», `prompts/CLAUDE.md`.
- [x] 1.7 Шаг тезисов
  Файлы: `core/digest/theses.py` (`theses_step(session, llm=call_llm, now=None)`, `build_theses_input`, `parse_theses`, `save_theses`), `tests/test_digest_theses.py`.
  Что сделать: «Тезисы» и «Не повторять…» (`theses`) из «Общих решений»; первая строка шага — проверка `theses_enabled`.
  Образец: `digest_step` и `_ask_model` (`core/digest/`); тесты `test_step_failed_digest_gets_three_attempts_with_pause`, `test_step_other_errors_propagate_and_are_not_counted` (`tests/test_digest_schedule.py`); `FakeLLM` — `tests/test_extraction_step.py::test_batch_has_posts_of_one_channel`.
  Рецепт: 4 (разбор ответа, отказ, лимит).
  Читать: «Шлюз LLM» (реакции на исключения).
  Готово, когда: тесты — выключено → ни вызова, ни записи; сюжет с одним каналом не уходит в модель; чужие `story_id`/`thesis_id`/`ref` и тезис одного канала отброшены; повтор той же сводки не создаёт дублей `thesis_claims`; два негодных ответа → `theses_attempts`, после второго отказа шаг больше не зовёт LLM на следующих тиках; `BudgetExceeded` пробрасывается, ничего не записано и счётчик не вырос; сводка старше 48 ч не берётся — зелёные.
  Документация: `core/digest/CLAUDE.md` (тезисы), ARCHITECTURE «Сводки…» (абзац «Тезисы»), «Шлюз LLM» (реакции `theses`).
- [x] 1.8 Шаг в воркере и переключатель
  Файлы: `worker/main.py` (`LLM_STEPS`, `STEP_ROUTES`), `web/routes/settings.py` (раздел `steps`, `STEP_TOGGLES`, `POST /settings/steps`), шаблон раздела настроек, тесты `tests/test_profile_quick.py` (порядок шагов), `tests/test_digest_schedule.py` или `tests/test_digest_theses.py` (шаг в воркере), `tests/test_web_settings.py`.
  Что сделать: шаг `theses` после `digest`; раздел «Платные шаги» с флажком `theses_enabled` и расходом `theses` за месяц.
  Образец: `test_worker_has_digest_step_after_metric_runs`; раздел `schools` в `/settings`.
  Рецепт: 3 (`theses_enabled`), 4 (`LLM_STEPS`, `STEP_ROUTES`, тест порядка).
  Читать: «Тик воркера», «Настройки».
  Готово, когда: тест порядка шагов, тест «флажок сохраняется и снимается», тест показа расхода по `purpose` — зелёные.
  Документация: ARCHITECTURE «Тик воркера» (порядок, лимит), «Настройки» (`theses_enabled`), `worker/CLAUDE.md` при необходимости, `web/CLAUDE.md` (`SECTIONS`).
- [x] 1.9 Страницы сюжетов
  Файлы: `web/routes/stories.py`, `web/app.py`, `web/templating.py` (`MENU`, `MENU_GROUPS`), `web/routes/pages.py` (`IMPLEMENTED`), `web/templates/stories.html`, `web/templates/story.html`, логика выборки — `core/digest/stories.py` (`story_list`, `story_detail`, `thesis_matrix`), тесты `tests/test_web_stories.py`, `tests/test_web_ui.py` (страница-деталь), `tests/test_digest_stories.py` (матрица).
  Что сделать: `/stories` — активные сюжеты по 50 (`last_seen_at` убыв.): заголовок, посты, каналы, стороны (по `side_code`, «не задана»); `/stories/{id}` — лента по сводкам (сводка, дата, посты сюжета с каналами), матрица «канал × тезис» по сторонам (за / против / пусто, ячейка — ссылка на пост `posts.url`); 404 для неизвестного id.
  Образец: `web/routes/digests.py` (`digest_rows`, `_render_page`), тесты `tests/test_web_digests.py`.
  Рецепт: 6.
  Читать: нет.
  Готово, когда: дымовой тест меню и деталь в `test_web_ui.py`, тесты матрицы (последняя позиция побеждает, группировка по сторонам, «не задана»), `page=0` → 422 — зелёные.
  Документация: `web/CLAUDE.md` (роуты), ARCHITECTURE «Поток данных» (строки «Тезисы», «Сюжеты»).
- [x] 1.10 (исполнительная часть выполнена; проверка вживую — за автором, переносится в CHECKLIST) Проверка пункта и СТОП: вживую
  Что сделать (исполнитель): все тесты, линтер, `tests/test_docs.py`; сверить рецепты 1, 3, 4, 5, 6 по `git diff`.
  **СТОП — автору:** 1) `docker compose up -d --build`; 2) на `/settings` задать стороны, в карточках каналов выбрать сторону; 3) по желанию активировать `digest_v4` на `/prompts`; 4) включить «Тезисы» на `/settings`, дождаться сводки (или «Построить сейчас»), через тик открыть `/stories/{id}` — матрица заполнена, ссылки ведут на посты; 5) посмотреть расход `theses` в разделе «Платные шаги»; решить, оставить ли шаг включённым.
  Готово, когда: автор подтвердил или записал замечания.

## Пункт 2. Вопросы: канонические прогнозы
Результат: шаг `forecast_link` (выключен) привязывает прогнозы к вопросам; исход ставится вопросу; рейтинг по паре (канал, вопрос); страницы `/questions` и `/questions/{id}`.
Проверка пункта: все тесты и линтер; с выключенным шагом `/forecasts` работает как раньше.

- [x] 2.1 Миграция 0022 и модели
  Файлы: `core/db/migrations/versions/0022_questions.py`, `core/db/models.py` (`Question`, поля `Forecast`, `FORECAST_POLARITIES`, `PROMPT_KINDS` + `forecast_link`), `tests/test_models.py`, `core/db/CLAUDE.md`, ARCHITECTURE «Миграции».
  Что сделать: схема 0022.
  Образец: 1.2; `0002_channels_posts.py` (GIN-индекс).
  Рецепт: 1, 5.
  Читать: «Миграции».
  Готово, когда: тесты — умолчания, `ck_questions_outcome`, `ck_forecasts_polarity`, `ck_forecasts_question_polarity`, `similarity()` работает, откат до 0021 с прогнозами в базе — зелёные.
  Документация: как в 1.2.
- [x] 2.2 Пакет `core/questions`: хранилище
  Файлы: `core/questions/__init__.py`, `core/questions/CLAUDE.md`, `core/questions/store.py` (`adjusted`, `outcome_for`, `create_question`, `set_question_outcome`, `link_forecast`, `unlink_forecast`, `merge_questions`), `tests/test_questions_store.py`, корневой `CLAUDE.md` («Структура»), `tests/CLAUDE.md` (таблица «модуль → тесты»), `core/CLAUDE.md` при необходимости.
  Что сделать: «Вопросы» (полярность, исходы, привязка, слияние) из «Общих решений»; только `flush`; ошибки — `ValueError`/`LookupError` по-русски.
  Образец: `set_outcome`, `carry_outcomes` в `core/forecasts.py` и их тесты в `tests/test_forecasts.py`.
  Рецепт: нет.
  Читать: «Сводки, профиль, прогнозы, черновики» (прогнозы).
  Готово, когда: тесты — исход вопроса пишет всем прогнозам с инверсией `opposite`, `void` остаётся; привязка наследует исход в обе стороны; слияние переносит прогнозы, отказ при конфликте исходов — зелёные; `test_docs.py` зелёный.
  Документация: `core/questions/CLAUDE.md` (точки входа, инварианты), ARCHITECTURE — новый абзац «Вопросы» в «Сводки, профиль, прогнозы, черновики».
- [x] 2.3 Кандидаты и выборка прогнозов
  Файлы: `core/questions/candidates.py` (`question_candidates`, `pending_forecasts(session, limit, backfill)`), `tests/test_questions_candidates.py`.
  Что сделать: правила «Кандидаты» и «Выборка шага» из «Общих решений», запросы через SQLAlchemy (`func.similarity`).
  Образец: `_live_posts`/`_take_batch` в `core/extraction/step.py`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — похожий вопрос найден, непохожий нет; закрытый 40 дней назад и слитый не берутся; срок ±45 дн и NULL; не больше 5; выборка: без вопроса, `link_attempts < 2`, текущее извлечение, поток раньше истории, новые первыми — зелёные.
  Документация: `core/questions/CLAUDE.md`.
- [x] 2.4 Задача и промпт `forecast_link`
  Файлы: `registry.py`, `client.py`, `web/routes/prompts.py`, `prompts/forecast_link_v1.md`, тесты как в 1.6.
  Что сделать: регистрация по таблице; промпт: вход/ответ `v1`, правила «вопрос — утвердительный, без оговорок, по-русски», «разные сроки — разные вопросы», «match только из candidates этого прогноза», полярность.
  Образец: 1.6.
  Рецепт: 4, 5.
  Читать: «Шлюз LLM».
  Готово, когда: как в 1.6.
  Документация: как в 1.6.
- [x] 2.5 Шаг `forecast_link`
  Файлы: `core/questions/link.py` (`forecast_link_step(session, llm=call_llm, now=None)`, `build_link_input`, `parse_links`, `apply_links`), `tests/test_questions_link.py`.
  Что сделать: до 2 вызовов за тик по 15 прогнозов; разбор и проверки из «Вопросы»; `link_forecast` для `match`, `create_question` + `link_forecast` для `new`; `link_attempts` по «Не повторять…»; первая строка — `forecast_link_enabled`.
  Образец: `extraction_step` (поток/история, `BudgetExceeded`, `PeakHoursDeferred`) и `tests/test_extraction_step.py::test_budget_exceeded_stops_the_step_and_keeps_posts_new`.
  Рецепт: 4.
  Читать: «Шлюз LLM».
  Готово, когда: тесты — выключено → без вызова; `match` не из кандидатов отброшен; чужой `forecast_id` отброшен; два одинаковых `new` → один вопрос; исход вопроса переходит на прогноз; негодный ответ дважды → `link_attempts` +1 у всех, после двух неудачных тиков прогноз больше не берётся; бюджет → проброс, ничего не записано, счётчики не изменились; история идёт с `backfill` — зелёные.
  Документация: `core/questions/CLAUDE.md`, ARCHITECTURE «Шлюз LLM» (реакции), «Поток данных» (строка шага).
- [x] 2.6 Шаг в воркере, переключатель, перенос вопроса
  Файлы: `worker/main.py`, `web/routes/settings.py` (`STEP_TOGGLES`), `core/forecasts.py` (`carry_outcomes`), тесты порядка шагов, `tests/test_forecasts.py`, `tests/test_extraction_run.py` (повторное извлечение переносит вопрос), `tests/test_web_settings.py`.
  Что сделать: шаг `forecast_link` после `extraction`; строка в «Платные шаги»; `carry_outcomes` по «Вопросы».
  Образец: 1.8; существующие тесты `carry_outcomes`.
  Рецепт: 3, 4.
  Читать: «Тик воркера».
  Готово, когда: тест порядка, тест переключателя, тест переноса `question_id`/`polarity` (с исходом и без) — зелёные.
  Документация: ARCHITECTURE «Тик воркера», «Настройки» (`forecast_link_enabled`), абзац о `carry_outcomes`.
- [x] 2.7 Рейтинг по вопросам и `/forecasts`
  Файлы: `core/forecasts.py` (`channel_ratings`, строки списка: `question_id`), `web/routes/forecasts.py` (`change_outcome`: прогноз с вопросом → 400 «Исход ставится вопросу»), шаблоны `/forecasts` (`_forecast_row.html`: ссылка «Вопрос №…», кнопок исхода нет у прогноза с вопросом), `tests/test_forecasts.py`, `tests/test_web_forecasts.py`.
  Что сделать: рейтинг из «Вопросы».
  Образец: `channel_ratings` и его тесты.
  Рецепт: нет.
  Читать: «Сводки…» (рейтинг).
  Готово, когда: тесты — три прогноза канала по одному вопросу дают одну запись со средним Brier; без вопроса — как раньше; кнопки нет и POST даёт 400 — зелёные.
  Документация: ARCHITECTURE абзац «Рейтинг канала».
- [x] 2.8 Страница `/questions`
  Файлы: `core/questions/stats.py` (`question_rows(session, status, sort, page, now)`, `question_stats`), `web/routes/questions.py`, `web/app.py`, `web/templating.py`, `web/routes/pages.py`, `web/templates/questions.html`, `tests/test_questions_stats.py`, `tests/test_web_questions.py`.
  Что сделать: фильтры `open` / `due` / `resolved` (по `deadline` и `outcome`, как `forecast_status`), колонки: вопрос, срок, исход, каналы, консенсус, разброс, по сторонам; сортировка «самые спорные»; только собственные посты; слитые скрыты; по 50.
  Образец: `web/routes/forecasts.py` (`forecasts_index`, фильтры, пагинация).
  Рецепт: 6.
  Читать: нет.
  Готово, когда: тесты статистики (повтор поста не считается; последний прогноз канала побеждает; `opposite` → `1 − p`; разброс; стороны) и страницы (фильтры, сортировка, `page=0` → 422) — зелёные.
  Документация: `web/CLAUDE.md`, `core/questions/CLAUDE.md`.
- [x] 2.9 Страница вопроса
  Файлы: `web/routes/questions.py`, `web/templates/question.html` (+ части `_*.html` при HTMX), `tests/test_web_questions.py`, `tests/test_web_ui.py`.
  Что сделать: `/questions/{id}`: текст, критерий, срок, исход и форма исхода (`POST /questions/{id}/outcome` → `set_question_outcome`); прогнозы по каналам по дате (пересмотры) со скорректированной вероятностью и полярностью; у прогноза — перепривязка (`POST /forecasts/{fid}/question`: `question_id`, `polarity`; `link_forecast`) и отвязка (`POST /forecasts/{fid}/unlink`); объединение (`POST /questions/{id}/merge`, `target_id`, `hx-confirm`). Слитый вопрос → ссылка на целевой. Ошибки — 400, откат.
  Образец: `change_outcome` в `web/routes/forecasts.py`; `HX-Redirect`/303 — `web/routes/drafts.py`.
  Рецепт: 6.
  Читать: нет.
  Готово, когда: тесты действий (исход всем прогнозам; перепривязка с наследованием; отвязка; слияние; конфликт исходов → 400 и ничего не изменилось) и деталь в `test_web_ui.py` — зелёные.
  Документация: `web/CLAUDE.md`, ARCHITECTURE «Поток данных» (исход вопроса ставит автор).
- [x] 2.10 (исполнительная часть выполнена; проверка вживую — за автором, переносится в CHECKLIST) Проверка пункта и СТОП
  Что сделать (исполнитель): все тесты, линтер, `test_docs.py`; сверка рецептов 1, 3–6.
  **СТОП — автору:** 1) пересобрать; 2) включить «Привязка прогнозов» на `/settings`; 3) через несколько тиков открыть `/questions`: вопросы утвердительные, по-русски, без оговорок; одинаковые прогнозы разных каналов в одном вопросе; 4) проверить полярность на 3–5 прогнозах; при ошибках — новая версия промпта на `/prompts`; 5) посмотреть расход `forecast_link` (история даст разовый всплеск); решить, оставить ли шаг включённым.
  Готово, когда: автор подтвердил или записал замечания.

## Пункт 3. Граф прогнозов
Результат: рёбра условий и причин из постов, предложенные логические рёбра с подтверждением, следствия исходов, связность автора, страница графа.
Проверка пункта: все тесты и линтер.

- [x] 3.1 Миграция 0023, модели, статусы рёбер
  Файлы: `core/db/migrations/versions/0023_question_edges.py`, `core/db/models.py` (`QuestionEdge`, `QUESTION_EDGE_KINDS`, `QUESTION_EDGE_STATUSES`, `Forecast.condition_void`), `web/templating.py` (`STATUS_TONES`: `suggested`, `confirmed`, `rejected` — один тон на имя во всех таблицах), `core/questions/store.py` (`set_question_outcome` пропускает `condition_void`), `core/forecasts.py` (`carry_outcomes` переносит `condition_void`), `tests/test_models.py`, `tests/test_questions_store.py`, `tests/test_forecasts.py`.
  Образец: 1.2; `0015_draft_publishing.py` (статусы).
  Рецепт: 1, 2.
  Читать: «Миграции».
  Готово, когда: тесты CHECK/уникальных индексов (повтор логического ребра и авторского ребра того же поста → конфликт), отката до 0022, `test_every_status_has_a_tone`, пропуска `condition_void` — зелёные.
  Документация: `core/db/CLAUDE.md`, «Миграции», ARCHITECTURE — описание статусов рёбер в абзаце «Вопросы».
- [x] 3.2 Граф: рёбра, цикл, окрестность, причины
  Файлы: `core/questions/graph.py` (`add_edge`, `confirm_edge`, `reject_edge`, `implies_cycle`, `neighborhood(session, question_id, depth=2)`, `cause_edges(session, post_ids)`), `tests/test_questions_graph.py`.
  Что сделать: «Граф» из «Общих решений»; рекурсивные CTE через `text()` или `cte(recursive=True)`.
  Образец: образца нет (рекурсивных запросов в проекте нет); приём сессии и тестов — `tests/test_questions_store.py`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — цикл `implies` A→B→C→A при подтверждении → `ValueError`, без цикла — `confirmed`; окрестность глубины 2 без `rejected`; `because` между двумя прогнозами с вопросами даёт одно `cause`-ребро, повтор — без дубля; без вопроса — нет ребра — зелёные.
  Документация: `core/questions/CLAUDE.md`.
- [x] 3.3 `forecast_link_v2`: условия и связи
  Файлы: `prompts/forecast_link_v2.md`, `core/questions/link.py`, `tests/test_questions_link.py`.
  Что сделать: вход и ответ `v2` из «Вопросы»; условие → `condition`-ребро `confirmed` с каналом и постом; `relations` нового вопроса → `suggested` (кандидаты только этого прогноза, вид не из `implies|excludes|refines` — отброс); после пачки — `cause_edges` для постов пачки. Ответ `v1` по-прежнему принимается.
  Образец: 2.5.
  Рецепт: 4 (разбор ответа).
  Читать: нет.
  Готово, когда: тесты — условие сопоставлено с кандидатом и создано новым; чужой `question_id` в `relations` и вид `cause` отброшены; ответ `v1` без новых полей проходит; `forecast_link_v2` загружается неактивной при активной `v1` — зелёные.
  Документация: `prompts/CLAUDE.md`, `core/questions/CLAUDE.md`.
- [x] 3.4 Следствия исходов
  Файлы: `core/questions/graph.py` (`consequences(session, question)`, `apply_condition_void(session, forecast)`), `web/routes/questions.py` (блок «Следствия» на `/questions/{id}`, `POST /questions/{id}/consequence` — исход связанного вопроса; `POST /forecasts/{fid}/condition-void`), шаблон, `tests/test_questions_graph.py`, `tests/test_web_questions.py`.
  Что сделать: правила «Следствия» из «Граф»; применение по одному.
  Образец: 2.9.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — `implies` yes→yes и no→no в обратную сторону, `excludes` yes→no в обе стороны, неподтверждённые рёбра не дают следствий, несбывшееся условие предлагает `void` только прогнозам канала ребра, применённое не предлагается снова — зелёные.
  Документация: ARCHITECTURE абзац «Вопросы».
- [x] 3.5 Страница предложенных рёбер
  Файлы: `web/routes/questions.py` (`/questions/edges`, `POST /questions/edges/{id}/confirm|reject`, `POST /questions/edges` — ручное добавление: `from_id`, `to_id`, `kind`), шаблон, `tests/test_web_questions.py`, `tests/test_web_ui.py`.
  Что сделать: список `suggested` (по 50) с текстами вопросов, кнопки; ручное ребро — сразу `confirmed` для логических видов (проверка цикла для `implies`); цикл → 400, откат.
  Образец: 2.9.
  Рецепт: 6.
  Читать: нет.
  Готово, когда: тесты подтверждения, отклонения, ручного добавления, цикла (400, ребро не изменилось) — зелёные.
  Документация: `web/CLAUDE.md`.
- [x] 3.6 Страница графа вопроса
  Файлы: `web/routes/questions.py` (`/questions/{id}/graph`), `web/templates/question_graph.html`, `tests/test_web_questions.py`, `tests/test_web_ui.py`, `tests/test_metric_aggregate.py` (если страж форматтеров перечисляет шаблоны — добавить новый).
  Что сделать: ECharts `series.type = graph` через `window.gaChart`; узлы — вопросы окрестности, размер — число каналов; цвет ребра по виду, `suggested` — пунктир; данные — `tojson`, тексты в `formatter` — `echarts.format.encodeHTML`; без JS — таблица рёбер. `echarts.min.js` не читать.
  Образец: график в `web/templates/channel.html`.
  Рецепт: 6.
  Читать: нет.
  Готово, когда: тесты (страница рендерится, данные графа в `tojson`, нет `style="`) — зелёные.
  Документация: `web/CLAUDE.md` (графики).
- [x] 3.7 Связность автора на странице канала
  Файлы: `core/questions/graph.py` (`author_consistency(session, channel_id)`), `web/routes/channels.py` (контекст страницы), шаблон канала, `tests/test_questions_graph.py`, `tests/test_web_channels.py`.
  Что сделать: правила «Связность автора»; блок «Связность прогнозов» со ссылками на вопросы; пусто — «Противоречий не найдено».
  Образец: `rating_context` в `web/routes/channels.py`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты порогов (`excludes` 0.7 + 0.6 → есть, 0.6 + 0.6 → нет; `implies` 0.8 vs 0.5 → есть, 0.6 vs 0.5 → нет; `opposite` учтена; повторы не учитываются) — зелёные.
  Документация: `core/questions/CLAUDE.md`.
- [x] 3.8 (исполнительная часть выполнена; проверка вживую — за автором, переносится в CHECKLIST) Проверка пункта и СТОП
  Что сделать (исполнитель): все тесты, линтер, `test_docs.py`; сверка рецептов 1, 2, 4, 6.
  **СТОП — автору:** 1) пересобрать; 2) активировать `forecast_link_v2` на `/prompts` (если `v1` устраивает по пункту 2); 3) через несколько тиков — `/questions/edges`: подтвердить или отклонить 5–10 рёбер; 4) открыть граф 2–3 вопросов; 5) поставить исход вопросу с подтверждёнными рёбрами и проверить «Следствия»; 6) страница 2–3 каналов — блок связности.
  Готово, когда: автор подтвердил или записал замечания.

## Пункт 4. Подсказка исходов, калибровка, навык
Результат: шаг `outcome_hint` (выключен) предлагает исходы с доказательствами; калибровка и навык на `/forecasts` и странице канала.
Проверка пункта: все тесты и линтер.

- [x] 4.1 Миграция 0024, задача и промпт `outcome_hint`
  Файлы: `core/db/migrations/versions/0024_outcome_hint_kind.py`, `core/db/models.py` (`PROMPT_KINDS`), `registry.py`, `client.py`, `web/routes/prompts.py`, `prompts/outcome_hint_v1.md`, `tests/test_models.py`, тесты как в 1.6.
  Что сделать: рецепты 4 и 5 для `outcome_hint`; промпт: решать только по свидетельствам, при сомнении `unclear`, `post_ids` — только из входа, «Верни только JSON».
  Образец: 1.2 (CHECK), 1.6.
  Рецепт: 1, 4, 5.
  Читать: «Шлюз LLM», «Миграции».
  Готово, когда: тесты CHECK и отката, загрузка промпта — зелёные.
  Документация: «Миграции», «Шлюз LLM», «Промпты и снимки», `prompts/CLAUDE.md`.
- [x] 4.2 Шаг `outcome_hint`
  Файлы: `core/questions/hints.py` (`outcome_hint_step(session, llm=call_llm, now=None)`, `hint_evidence`, `parse_hint`), `tests/test_questions_hints.py`.
  Что сделать: «Подсказка исходов» из «Общих решений»; первая строка — `outcome_hint_enabled`; лимит `outcome_hints_per_day`.
  Образец: 1.7, `core/profile/quick.py` (`quick_analysis_step`: отказ пишется в строку, не повторяется) и его тесты.
  Рецепт: 3 (`outcome_hints_per_day`), 4.
  Читать: «Шлюз LLM».
  Готово, когда: тесты — выключено → без вызова; поиск находит пост по словам вопроса и не берёт пост вне окна дат; чужой `post_id` отброшен; без свидетельств — `unclear` без вызова; лимит 10 за 24 ч; `hint_at` свежее 7 дней → не берётся; отказ → `hint.error`, на следующем тике не повторяется; бюджет → проброс, `hint_at` пуст — зелёные.
  Документация: `core/questions/CLAUDE.md`, ARCHITECTURE «Шлюз LLM», «Настройки» (`outcome_hints_per_day`).
- [x] 4.3 Шаг в воркере, переключатель, подсказка в интерфейсе
  Файлы: `worker/main.py`, `web/routes/settings.py` (`STEP_TOGGLES`), `web/routes/questions.py` (`POST /questions/{id}/hint/accept`, `/hint/reject`), шаблоны вопроса и списка (бейдж «есть подсказка»), тесты порядка шагов, `tests/test_web_settings.py`, `tests/test_web_questions.py`.
  Что сделать: шаг `outcome_hint` после `theses`; блок подсказки: исход, причина, ссылки на посты, «Принять» / «Отклонить»; ничего не применяется само.
  Образец: 1.8, 2.9.
  Рецепт: 3 (`outcome_hint_enabled`), 4.
  Читать: «Тик воркера».
  Готово, когда: тесты порядка, переключателя, «Принять» (исход у вопроса и прогнозов), «Отклонить» (`hint` пуст, `hint_at` остался), у `unclear` нет «Принять» — зелёные.
  Документация: ARCHITECTURE «Тик воркера», «Настройки».
- [x] 4.4 Калибровка и навык
  Файлы: `core/forecasts.py` (`calibration`, `CALIBRATION_MIN`, `ChannelRating.skill`), `web/routes/forecasts.py` и шаблон `/forecasts` (график калибровки ECharts: ось — уровень, столбцы — доля сбывшихся, линия — средняя вероятность; учитывает фильтр канала; навык в таблице рейтинга), `web/routes/channels.py` и шаблон канала (таблица калибровки, навык рядом с Brier), `tests/test_forecasts.py`, `tests/test_web_forecasts.py`, `tests/test_web_channels.py`.
  Что сделать: «Калибровка», «Навык» из «Общих решений».
  Образец: `channel_ratings`; график в `channel.html`.
  Рецепт: нет.
  Читать: «Сводки…» (рейтинг).
  Готово, когда: тесты — строка уровня от 5 прогнозов; «без оговорок» — только уровень 4 с пустым `hedge`; навык 0 у прогноза базовой частотой, `None` при `B_ref = 0` и `n < MIN_RATED`; страницы рендерятся — зелёные.
  Документация: ARCHITECTURE абзац «Рейтинг канала».
- [x] 4.5 (исполнительная часть выполнена; проверка вживую — за автором, переносится в CHECKLIST) Проверка пункта и СТОП
  Что сделать (исполнитель): все тесты, линтер, `test_docs.py`; сверка рецептов.
  **СТОП — автору:** 1) пересобрать; 2) включить «Подсказка исходов»; 3) за сутки — до 10 подсказок на вопросах с прошедшим сроком: проверить ссылки на посты и причину, принять или отклонить; 4) посмотреть калибровку на `/forecasts` и у 2–3 каналов; 5) расход `outcome_hint`.
  Готово, когда: автор подтвердил или записал замечания.

## Пункт 5. MCP и документация
Результат: Claude читает сюжеты и вопросы через MCP; документация и `docs/CHECKLIST.md` описывают P11.
Проверка пункта: «Готово, когда (весь план)».

- [ ] 5.1 Инструменты MCP
  Файлы: `mcp_server/queries.py` (`list_stories`, `get_story` — с матрицей тезисов, `list_questions`, `get_question` — с прогнозами по каналам и рёбрами), `mcp_server/server.py` (обёртки с русскими описаниями, `TOOL_NAMES`), `mcp_server/db_role.py` (`READER_TABLES` + `stories`, `story_posts`, `theses`, `thesis_claims`, `questions`, `question_edges`), `tests/test_mcp_queries.py`, `tests/test_mcp_server.py` (`test_server_registers_nine_tools` → тринадцать), `tests/test_mcp_role.py`.
  Что сделать: только чтение, `normalize_limit`, даты в `app_tz`, тексты — `clip`; логику матрицы и статистики брать из `core/digest/stories.py` и `core/questions/stats.py`, если они не тянут `core.db.session` (иначе — запрос в `queries.py` без дублирования формулы: вынести чистую функцию).
  Образец: `forecasts`, `get_digest` в `mcp_server/queries.py` и их тесты.
  Рецепт: 9, 1 (`READER_TABLES`).
  Читать: нет.
  Готово, когда: тесты данных, пустого результата и «не найдено»; запросы работают под ролью `mcp_reader` — зелёные.
  Документация: `mcp_server/CLAUDE.md` (число инструментов, таблицы роли).
- [ ] 5.2 Документация и шаги автора
  Файлы: `docs/ARCHITECTURE.md` (сверка всех разделов из «Контекста» с кодом), вложенные `CLAUDE.md`, корневой `CLAUDE.md` («Структура», «Где что читать» при новых разделах), `docs/CHECKLIST.md` (раздел «Шаги автора после P11»).
  Что сделать: раздел CHECKLIST — порядок включения (`theses` → `forecast_link` (+ `forecast_link_v2`) → `outcome_hint`), что проверить вживую (из подзадач СТОП), как смотреть расход по `purpose` («Платные шаги» на `/settings`, «Расход по задачам»), активация `digest_v4`.
  Образец: раздел 8 `docs/CHECKLIST.md`.
  Рецепт: нет.
  Читать: все разделы из «Контекста».
  Готово, когда: `tests/test_docs.py` зелёный; в документах нет устаревших утверждений (`previous_stories` из прошлой сводки, девять инструментов MCP, порядок шагов).
  Документация: это она.
- [ ] 5.3 Итоговая проверка
  Файлы: `tests/test_models.py` (тест «миграции P11 поверх данных P10»), `tests/test_worker_*.py` или `tests/test_profile_quick.py` (тест «шаги выключены — новых `purpose` нет»).
  Что сделать: тест — `temp_database()`, `upgrade 0020`, данные P10 (каналы, посты с `origin_post_id`, извлечения, прогнозы с `condition`/`hedge`, сводка с `echo`), `upgrade head`, `downgrade 0020`, снова `head`; тест — `run_llm_steps` с `FakeLLM` и выключенными флагами не делает вызовов `theses`/`forecast_link`/`outcome_hint`. Затем все тесты, линтер, проверка миграций на чистой базе.
  Образец: `test_migration_0020_links_origins_and_downgrades_to_0019`; `run_llm_steps` в `tests/test_extraction_step.py`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: «Готово, когда (весь план)» выполнено.
  Документация: нет.
- [ ] 5.4 СТОП: шаги автора
  **СТОП — автору:** пройти раздел «Шаги автора после P11» в `docs/CHECKLIST.md`; слить ветку.
  Готово, когда: автор принял план.

## Готово, когда (весь план)
- Тесты и линтер зелёные; миграции 0021–0024 применяются на чистой базе и поверх данных P10, откатываются до 0020.
- С выключенными новыми шагами система работает как после P10: новых вызовов LLM нет (тест 5.3).
- Каждый новый платный шаг (`theses`, `forecast_link`, `outcome_hint`): выключен по умолчанию, имеет тест отказа бюджета (ничего не записано, счётчик не вырос) и тест «не повторяется каждый тик».
- `digest_v4` и `forecast_link_v2` лежат неактивными; ничего не применяется без кнопки автора.

## Отчёт
В конце каждого пункта: подзадачи → коммиты; что проверено и какой командой (последняя строка вывода); что упрощено; расхождения постановки с кодом и как решены; сомнения; непроверенное — названо непроверенным.
В конце плана:
- таблица «шаг LLM → ключ включения → `purpose` → оценка цены за сутки» (`theses` — 2 сводки × 1 вызов; `forecast_link` — по числу новых прогнозов в сутки / 15, плюс разовый расход на историю; `outcome_hint` — до 10 вызовов) с источником оценки;
- список шагов, оставшихся за автором (подзадачи СТОП, активация `digest_v4` и `forecast_link_v2`, включение шагов) — перенести в `docs/CHECKLIST.md`.
