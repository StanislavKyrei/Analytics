# core/metrics — метрики как данные: типы и проверка значений, версии, пересчёт по истории, агрегаты для графиков

Общая модель (версии, `applies_to`, откуда берутся значения) — `docs/ARCHITECTURE.md`, «Метрики и версии». Здесь только то, что нужно знать при правке кода.

## Точки входа
- `core/metrics/store.py`: `create_metric`, `update_metric`, `set_status`, `active_metrics_for`, `metrics_block`, `save_values`. Зовут `web/routes/metrics.py` и `core/extraction/run.py` (блок «Метрики» в префиксе, запись значений).
- `core/metrics/types.py`: `validate_params`, `validate_value`, `validate_applies_to`, `applies` — единственное место правил типов и области действия.
- `core/metrics/only.py`: `run_metric_only` — одна метрика, пачка до `METRIC_ONLY_BATCH`, ничего не сохраняет. Зовут `runs.py` и пробный прогон `trial_run` в `web/routes/metrics.py`.
- `core/metrics/runs.py`: `create_run` (админка), `metric_runs_step` (шаг воркера `metric_runs`, `worker/main.py`).
- `core/metrics/aggregate.py`: `channel_charts`, `monthly`, `compare_channels`, `compare_chart`; `aggregate_rows` / `aggregate_months` ещё использует `mcp_server/queries.py`, `aggregate_rows` — `core/profile/stats.py`.

## Инварианты
- Метрика — строка в `metrics`, а не код: новая метрика или новая формулировка не требуют правки кода. Менять её только через `update_metric`, не присваивая поля напрямую.
- `update_metric`: если `instruction`, `type` или `params` реально изменились, прежнее состояние дописывается в `metrics.history` (`version`, `instruction`, `type`, `params`, `changed_at`), `version` растёт на 1. `name`, `group_name`, `applies_to` и статус версию не меняют. `code` менять нельзя. История и старые значения не удаляются (правило 7).
- `metrics.history` пересобирается новым списком: изменение JSONB «на месте» SQLAlchemy не замечает. Текущая версия в `history` не лежит, там только прежние.
- Длины: `name` ≤ `METRIC_NAME_MAX` (200), `instruction` ≤ `METRIC_INSTRUCTION_MAX` (4000) после `strip`, иначе `ValueError` до изменений (`create_metric`, `update_metric`).
- Параметры перепроверяются при любом изменении `type` или `params` (другому типу нужны другие `params`). `create_metric` и `update_metric` только `flush`, коммитит вызывающий.
- Значение метрики никогда не пустое: `None`, пустая строка и пустой список отвергаются в `validate_value`. «Нет значения» — это отсутствие ключа в ответе модели (в `only.py` — `null`, он не считается ошибкой).
- `applies`: область — ровно один ключ `all` / `roles` / `channel_ids`; роли сравниваются и с `role_main`, и с `role_extra` канала. Сломанная область = метрика не применяется нигде (`False`, без исключения).
- `save_values` — upsert по `uq_metric_values_post_metric_version`; значения пишутся под `metric.version` метрики на момент записи. Неизвестный код и значение, не прошедшее `validate_value`, отбрасываются с предупреждением, остальные сохраняются.
- `runs.py` курсор: `cursor_date` / `cursor_post_id` (миграция `0013`) — последний отправленный пост, порядок `(Post.date desc, Post.id desc)`. Пост уходит в модель не более раза за заявку, даже без значения; пустой ответ заявку не завершает. Курсор и счётчики двигаются и коммитятся в `on_result` / `on_reject` после каждой сохранённой части: рестарт воркера продолжает с курсора.
- `_runnable`: метрика не `active` — заявка ждёт; `version` метрики ≠ `metric_version` заявки — заявка `stopped` (значения легли бы под новую версию). Статус заявки перечитывается перед каждой пачкой (`session.refresh`), поэтому остановка в админке (`runs_stop`) действует со следующей пачки.
- LLM-вызов в `call` идёт раньше записи: шлюз коммитит сессию после `llm_usage` (как в `core/extraction`).
- `aggregate.py` — только текущая версия, месяцы по дате поста в UTC; `text` не агрегируется (`chartable`). Значения неверной формы молча пропускаются, `list` ограничен `LIST_TOP`.

## Ловушки
- `LLMBadResponse` (нет объекта `values`, не JSON, ответ обрезан по max_tokens) в `metric_runs_step` обрабатывается внутри `call`: одна немедленная повторная попытка той же пачки (или части при делении), второй негодный ответ — пачка пропускается как отвергнутый пост: курсор вперёд, `done` растёт, значений нет, `log.warning`. Пропущенная пачка повторно не уходит (пост не получит значение этой метрики до новой заявки). Остальные `LLMError` по-прежнему кончают шаг, заявка остаётся `running`.
- `build_user` в `only.py` — тот же формат, что в извлечении: инструкция + JSON `{"posts": [{"id", "date", "text"}]}` (`core/extraction/CLAUDE.md`); префикс и хеш от него не зависят.
- `build_prefix` в `only.py` — не то же самое, что `core/extraction/build.py:build_prefix` (другая сигнатура, префикс метрики, не извлечения).
- Пробный прогон (`metric_trial`, приоритет `daily`) показывает таблицу и в базу не пишет; пересчёт (`metric_run`) идёт с приоритетом `backfill`.
- `done` в `metric_runs` — отправлено постов, а не сохранено значений: сохранённые считает `values_saved`. `total` — снимок на момент `create_run`.
- `channel_charts` берёт метрики любого статуса, а `active_metrics_for` — только `active`.
- Версия метрики сменилась во время пересчёта — заявку надо создавать заново: `count_pending` и `_remaining_posts` смотрят значения конкретной версии.

## Как проверить
- `tests/test_metric_types.py`, `tests/test_metric_store.py`, `tests/test_metric_only.py`, `tests/test_metric_aggregate.py` (включая страницы канала и метрики в `web`); `tests/test_metric_runs.py` — 34 теста, искать `grep -n "def test_" tests/test_metric_runs.py`, целиком не читать. Команды — в корневом `CLAUDE.md`, «Команды».
- DeepSeek в тестах — только подставной `llm`.

## Связи
- `core/llm_gateway/CLAUDE.md`: `call_llm`, `split_on_reject`, исключения; `core/db/CLAUDE.md`: `Metric`, `MetricValue`, `MetricRun`, миграции; `core/extraction/CLAUDE.md`: блок метрик в префиксе и запись значений.
- `core/prompts.py`: `active_prompt(session, "metric_only")`; `web/routes/metrics.py`: админка (создание, версии, пробный прогон, заявки).
- `docs/ARCHITECTURE.md`: «Метрики и версии», «Шлюз LLM».
