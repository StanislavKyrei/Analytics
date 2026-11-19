# P15 — Финальная уборка после P12–P14 и инвентаризация базы
Ветка: task/P15-cleanup-inventory

## Цель
Убрать хвосты P12–P14 в документации (выполненный запрос, тема на 46 КБ, разросшаяся таблица миграций) и дать автору цифры по базе: что занимает место и что можно, а что нельзя чистить. База только читается.

## Контекст
- `CLAUDE.md` (корень), `docs/CLAUDE.md` (язык, жизненный цикл, страж), `tests/CLAUDE.md`, `ops/CLAUDE.md`.
- `docs/architecture/README.md`, `docs/architecture/digests-forecasts-drafts.md`, `docs/architecture/migrations.md`, `docs/RECIPES.md` п. 1.
- `tests/test_docs.py`: `test_architecture_lists_every_migration` требует все миграции в таблице — меняется; `test_last_migration_is_named_in_migrations_claude_md` остаётся.
- `core/db/models.py` — таблицы и столбцы дат; `core/forecasts.py` (рейтинг берёт прогнозы текущих извлечений **или с исходом**), `core/questions/stats.py` (то же), `core/llm_gateway/stats.py` (`month_spent`, `avg_cost_per_item` по всей истории `llm_usage`).
- Рабочая база — локальный стек (`db`, `web`, `worker` запущены); `dev` смонтирован на репозиторий и берёт тот же `.env` → скрипт запускается без пересборки.

## Общие решения
Разбиение темы (текст переносится диапазонами строк исходного файла, `sed -n 'a,bp'`, затем правятся только шапки и перекрёстные ссылки):

| Новый файл | Разделы исходника (строки) | Модули в шапке «Details of …» |
|---|---|---|
| `docs/architecture/digests.md` | Digest: schedule, input, build, stories, theses (6–71) | `core/digest/` |
| `docs/architecture/channel-profile.md` | Channel quick analysis and profile (72–86) | `core/profile/` |
| `docs/architecture/questions-forecasts.md` | Forecasts, rating and calibration, Questions: store … pages (87–242) | `core/forecasts.py`, `core/questions/` |
| `docs/architecture/drafts-publishing.md` | Drafts, Publishing, Bot API (243–конец) | `core/drafts.py`, `core/bot.py` |

Строку «Reactions … to the other gateway exceptions: `docs/architecture/llm-gateway.md`» — в шапку каждого файла, где разделы ссылаются на исключения шлюза. Исходный файл удаляется.

Замена ссылок на `digests-forecasts-drafts.md`:
- `core/CLAUDE.md`: строка таблицы делится — `bot.py`, `drafts.py` → `drafts-publishing.md`; `forecasts.py` → `questions-forecasts.md`.
- `core/digest/CLAUDE.md` → `digests.md`; `core/profile/CLAUDE.md` → `channel-profile.md`; `core/questions/CLAUDE.md` → `questions-forecasts.md`.
- `docs/architecture/data-flow.md:32` (theses, digests) → `digests.md`; `:38` (действия с вопросами) → `questions-forecasts.md`.
- `docs/architecture/migrations.md:77` (статусы рёбер) → `questions-forecasts.md`; `docs/architecture/settings.md:58` → `digests.md`.

Миграции: в `docs/architecture/migrations.md` остаются шапка (цепочка `` `0001` → `0024` `` — её проверяет тест, `downgrade`, как применяются, как писать новую → `core/db/migrations/CLAUDE.md`), таблица из 3 последних миграций (0022–0024 со строками-продолжениями), фраза «Older migrations: `ls core/db/migrations/versions` and the file itself», разделы индексов идемпотентности и FK — без изменений.
Тест `test_architecture_lists_every_migration` → `test_architecture_lists_latest_migrations`: имена миграций в строках таблицы == `migration_files()[-3:]`, проверка цепочки остаётся. Константа `LATEST_MIGRATIONS_LISTED = 3`.

`ops/db_inventory.py` (запуск `docker compose exec -T dev python -m ops.db_inventory`; в `web` — после `docker compose up -d --build`):
- `main(session_factory=SessionLocal) -> int`: первая команда сессии `SET TRANSACTION READ ONLY`, затем только `SELECT`, в конце `rollback`; печать — простые текстовые таблицы (без новых зависимостей), заголовки по-русски, префикс `db_inventory:` у сообщений.
- `table_stats(session) -> list[dict]`: таблицы из `pg_tables` (`schemaname='public'`), сортировка по размеру; поля `table`, `rows` (`count(*)`), `size_bytes` (`pg_total_relation_size`), `oldest`, `newest` — по первому существующему столбцу из (`date`, `created_at`, `ts`, `saved_at`) по `information_schema.columns`, иначе `None`. Имена — через `quote` диалекта.
- `cleanup_candidates(session) -> dict[str, dict]`, группы:
  - `extractions`: всего, `is_current = false`; из нетекущих — на скольких есть `forecasts` (и сколько прогнозов, из них с `outcome`), `metric_values.extraction_id`; без ссылок вовсе; `gold_items` (FK на извлечения нет) — сколько эталонов на постах с нетекущими извлечениями.
  - `channels`: по статусам `rejected`, `paused` — каналов, постов, извлечений (из них текущих), прогнозов (из них с `outcome`).
  - `runs`: `metric_runs` — число по статусам, min/max `created_at`, сумма `cost_usd`; `gold_runs` — число, min/max, сумма `cost_usd`; `llm_usage` по `purpose` `metric_run`, `metric_trial`, `extraction_trial` — вызовы и сумма; `llm_usage` всего, min/max `ts`, расход текущего месяца (UTC).
  - `prompts`: по `kind` — версий, активных, без ссылок из извлечений (через `prompt_snapshots`), из них с другими ссылками (`prompt_snapshots.prompt_id`, `gold_runs.prompt_id`); `prompt_snapshots` без извлечений.
  - `history`: `post_versions`, `digests`, `drafts` — число, min/max даты; `drafts` по статусам; `digests`, на которые ссылаются `drafts`, `story_posts`, `thesis_claims`, `posts.digest_id`.
- Никогда не выбирать текстовые и секретные столбцы: только `count`, суммы, даты, статусы, `kind`. Имён каналов в выводе нет.

## Допущения
- Профиль канала — отдельный файл `channel-profile.md` (свой пакет `core/profile/` → своя тема), так проще ссылаться.
- `gold_items` не ссылается на `extractions` (только `post_id`): считаем эталоны на постах с нетекущими извлечениями — справочно.
- Стоимость `gold_runs` — из `gold_runs.cost_usd`: в `llm_usage` они пишутся как `extraction_trial` вместе с пробными извлечениями, разделить нельзя — показываем сумму назначения целиком.
- `metric_runs` — боевые прогоны истории (`metric_run`), пробные метрики — только `llm_usage.metric_trial`; показываем оба.
- `ops/` перестаёт быть «только bash»: правим `ops/CLAUDE.md` и строку карты в корневом `CLAUDE.md` (бюджет 6144 Б, сейчас 5602 — правка в несколько слов). `ops/__init__.py` не нужен (namespace package, `pythonpath = ["."]`).
- `docs/DB_INVENTORY.md` — снимок с датой в первой строке (как запросы — не переписывается автоматически); вписать в языковой список `docs/CLAUDE.md` и в `docs/README.md`.
- Запуск на рабочей базе — не СТОП: только чтение, без секретов, стек уже запущен локально.
- Рецепт `docs/RECIPES.md` п. 1 (миграция) не применяется, но его строка про `migrations.md` («a table row») правится под «3 последние».

## Чего не делать
- Не менять и не удалять данные в базе, не писать миграции, не трогать `prompts/*.md` и код приложения (`core/`, `web/`, `worker/`, `mcp_server/`).
- Не менять смысл текста темы при разбиении; не сокращать разделы индексов и FK в `migrations.md`.
- Не выводить тексты постов, промптов, шифротексты, имена каналов.

## Пункт 1. Репозиторий
Результат: тема разбита на 4 файла, ссылки целы, `docs/requests/P14.md` удалён, в `migrations.md` 3 последние миграции | Проверка пункта: `test_docs.py`, весь набор и ruff зелёные; grep по удалённым именам пуст.
- [x] 1.1 Разбить `digests-forecasts-drafts.md`
  Файлы: 4 новых файла (таблица «Общих решений»), `docs/architecture/README.md`, удалить исходник | Что сделать: перенос диапазонами строк, шапка `# …` и «Details of …» в каждом; ссылки внутри текста на соседние разделы, ушедшие в другой файл, — путь к файлу; в README — 4 строки содержания вместо одной.
  Образец: шапка `docs/architecture/metrics.md` | Рецепт: нет
  Читать: `docs/architecture/digests-forecasts-drafts.md`, `docs/architecture/README.md`, `docs/CLAUDE.md`
  Готово, когда: `docker compose exec -T dev pytest -q tests/test_docs.py` зелёный; `git diff --stat` — сумма строк 4 файлов ≈ исходник | Документация: `docs/architecture/README.md`
- [x] 1.2 Ссылки и удаление запроса
  Файлы: `core/CLAUDE.md`, `core/digest/CLAUDE.md`, `core/profile/CLAUDE.md`, `core/questions/CLAUDE.md`, `docs/architecture/data-flow.md`, `docs/architecture/migrations.md`, `docs/architecture/settings.md`, удалить `docs/requests/P14.md` | Что сделать: замены по списку «Общих решений»; затем `grep -rn "digests-forecasts-drafts\|requests/P14" --exclude-dir=.git --exclude-dir=.ruff_cache .` (с `.claude/`) — пусто, кроме `docs/tasks/`.
  Образец: нет | Рецепт: нет
  Читать: файлы из списка (только строки с совпадением)
  Готово, когда: grep пуст; `tests/test_docs.py` зелёный | Документация: перечисленные CLAUDE.md
- [x] 1.3 Таблица миграций: 3 последние
  Файлы: `docs/architecture/migrations.md`, `tests/test_docs.py`, `docs/RECIPES.md` (п. 1, строка 8), `core/db/migrations/CLAUDE.md` (строка «What each one changes»), `docs/architecture/README.md` (описание темы) | Что сделать: по «Общим решениям»; в RECIPES — «a table row (the table keeps the 3 latest: drop the oldest)».
  Образец: `tests/test_docs.py::test_architecture_lists_every_migration` | Рецепт: RECIPES п. 1 (только формулировка)
  Читать: `docs/architecture/migrations.md`, `tests/test_docs.py`
  Готово, когда: `tests/test_docs.py` зелёный; удаление строки `0024` из таблицы роняет новый тест (проверить и вернуть) | Документация: `core/db/migrations/CLAUDE.md`, `docs/CLAUDE.md` (Guard, если формулировка про списки миграций устарела)
- [x] 1.4 Проверка пункта (checker)
  Файлы: нет | Что сделать: весь набор и lint по «Commands» корневого `CLAUDE.md`; `git status` чист после коммитов.
  Образец: нет | Рецепт: нет | Читать: нет
  Готово, когда: оба зелёные | Документация: нет

## Пункт 2. Инвентаризация базы (только чтение)
Результат: `ops/db_inventory.py` с тестами, `docs/DB_INVENTORY.md` с цифрами рабочей базы и рекомендациями | Проверка пункта: тесты, ruff, скрипт отработал на рабочей базе, в базе ничего не изменилось.
- [ ] 2.1 Скрипт: таблицы, размеры, даты
  Файлы: `ops/db_inventory.py`, `tests/test_db_inventory.py`, `tests/CLAUDE.md` (строка таблицы модулей: `ops/` → `test_db_inventory.py`), `ops/CLAUDE.md`, `CLAUDE.md` (карта: `ops/` server bash + read-only `db_inventory.py`) | Что сделать: `main`, `table_stats`, форматирование по «Общим решениям»; тесты на `db`: таблица `posts` с верным числом строк и min/max `date`, `settings` без даты → `None`, размер > 0.
  Образец: `core/secrets_rekey.py::main` (форма CLI); `core/questions/stats.py` + `tests/test_questions_stats.py` (запросы и фабрики строк) | Рецепт: нет
  Читать: `tests/CLAUDE.md`, `ops/CLAUDE.md`, `core/db/models.py` (только нужные классы)
  Готово, когда: `docker compose exec -T dev pytest -q tests/test_db_inventory.py tests/test_docs.py` и lint зелёные. Ловушка: `SET TRANSACTION READ ONLY` внутри фикстуры `db` упадёт — тесты зовут функции запросов, не `main` | Документация: `ops/CLAUDE.md`, `tests/CLAUDE.md`, корневой `CLAUDE.md`
- [ ] 2.2 Скрипт: кандидаты на чистку
  Файлы: `ops/db_inventory.py`, `tests/test_db_inventory.py` | Что сделать: `cleanup_candidates` (5 групп «Общих решений»), вывод в `main`; тест: канал `rejected` с постом, два извлечения (текущее и нет), прогноз с исходом на нетекущем, `metric_value`, `metric_run`, `gold_run`, `llm_usage` нескольких `purpose`, неиспользуемый промпт — проверить каждое число.
  Образец: `ops/db_inventory.py::table_stats` (2.1); фабрики `tests/test_questions_stats.py::position` | Рецепт: нет
  Читать: `core/db/models.py` (`Extraction`, `Forecast`, `MetricValue`, `MetricRun`, `GoldItem`, `GoldRun`, `Prompt`, `PromptSnapshot`, `LlmUsage`, `Draft`, `Digest`, `PostVersion`)
  Готово, когда: `tests/test_db_inventory.py` и lint зелёные; `grep -n "INSERT\|UPDATE\|DELETE\|commit" ops/db_inventory.py` пуст | Документация: `ops/CLAUDE.md` (если меняется форма вывода)
- [ ] 2.3 Запуск на рабочей базе и `docs/DB_INVENTORY.md`
  Файлы: `docs/DB_INVENTORY.md`, `docs/README.md`, `docs/CLAUDE.md` (язык: Russian + `docs/DB_INVENTORY.md`) | Что сделать: `docker compose --profile dev up -d dev`, `docker compose exec -T dev python -m ops.db_inventory`; вывод — в документ (блок кода) и в отчёт; по-русски для автора: дата снимка, цифры по группам, рекомендация «оставить / можно удалить / удалить нельзя» с причиной: FK без каскада (`migrations.md`), рейтинг и калибровка берут прогнозы с исходом и нетекущих извлечений (`core/forecasts.py`), `llm_usage` — месячный бюджет и средняя цена (`month_spent`, `avg_cost_per_item`), старые версии промптов и снимки — жёсткое правило 7; порядок удаления, если автор решит чистить.
  Образец: нет | Рецепт: нет
  Читать: вывод скрипта, `docs/architecture/questions-forecasts.md` (рейтинг), `docs/architecture/llm-gateway.md` (бюджет, `estimate_cost`), `docs/architecture/prompts.md`, `docs/architecture/migrations.md` (FK)
  Готово, когда: в документе нет пустых цифр; повторный запуск скрипта даёт те же числа строк (ничего не изменено, кроме роста от работы воркера) | Документация: `docs/README.md`, `docs/CLAUDE.md`
- [ ] 2.4 Итоговая проверка (checker)
  Файлы: нет | Что сделать: весь набор, lint, `tests/test_docs.py`; `git diff main --stat` — нет файлов в `core/` (кроме CLAUDE.md), `web/`, `worker/`, `mcp_server/`, `prompts/*.md`, миграций.
  Образец: нет | Рецепт: нет | Читать: нет
  Готово, когда: всё зелёное | Документация: нет

## Готово, когда (весь план)
`tests/test_docs.py`, весь набор (`pytest -q -n auto`) и ruff зелёные по «Commands» корневого `CLAUDE.md`; grep по `digests-forecasts-drafts` и `requests/P14` пуст (кроме `docs/tasks/`); `docs/DB_INVENTORY.md` заполнен цифрами рабочей базы; вывод скрипта вложен в отчёт; данные базы не менялись.

## Отчёт
(после пункта и в конце: подзадачи → коммиты, проверено, упрощено, сомнения)
