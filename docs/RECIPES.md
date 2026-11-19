# Типовые изменения: что не забыть

Чек-листы для изменений, которые проходят через несколько модулей. Каждый пункт — место, которое легко пропустить; подробности — в `CLAUDE.md` названной папки. `/task` раскладывает эти места по подзадачам, исполнитель сверяется перед отчётом. Изменение не подошло ни под один рецепт — рецепт не нужен.

## 1. Таблица или колонка
- Миграция `core/db/migrations/versions/NNNN_<что>.py` с `downgrade` (`core/db/migrations/CLAUDE.md`); модель в `core/db/models.py` — в той же правке (`core/db/CLAUDE.md`).
- Тесты в `tests/test_models.py`: умолчания, каждый `CHECK` и уникальный индекс, откат миграции.
- `core/db/migrations/CLAUDE.md`: имя последней миграции. `docs/architecture/migrations.md`: строка таблицы и индекс, если на нём держится идемпотентность. Оба места проверяет `tests/test_docs.py`.
- Таблицу читает MCP — добавить в `READER_TABLES` (`mcp_server/db_role.py`). Таблицы с секретами туда не добавлять.
- В колонке секрет — рецепт 8.

## 2. Новый статус
- Константа `*_STATUSES` в `core/db/models.py` и миграция, пересоздающая `ck_*` (образец — `0015_draft_publishing.py`). `downgrade` переводит строки с новым статусом в допустимый старый.
- `STATUS_TONES` в `web/templating.py` (иначе падает `test_every_status_has_a_tone`); для статуса канала — ещё `STATUS_LABELS`.
- `docs/architecture/statuses.md`: таблица переходов или описание статусов сущности.
- Все `WHERE status = …` и `status IN (…)` в `core/` и `web/routes/`: новый статус должен попасть в нужные выборки и не попасть в лишние. Счётчики сайдбара — `nav_counts`.

## 3. Ключ `settings`
- Чтение — только `get_setting(session, key, default)`, значение по умолчанию живёт в коде у читателя; запись — `set_setting`, коммитит вызывающий.
- Значение нужно сразу — миграция с `ON CONFLICT (key) DO NOTHING` (образец — `0004_llm_usage.py`).
- Строка в таблице `docs/architecture/settings.md`: смысл, умолчание, кто читает и пишет.
- Секреты в `settings` не хранятся.

## 4. Новая задача LLM (`purpose`) и шаг воркера
- `MAX_TOKENS` в `core/llm_gateway/client.py`: без записи лимит ответа 8000.
- Своя модель у задачи — ключ в `ROUTE_KEYS` и подпись в `ROUTE_LABELS` (`core/llm_gateway/registry.py`); без этого задача идёт на модель `default`.
- Пробный прогон — запись `<purpose>_trial` в `BASE_PURPOSE` (`core/llm_gateway/purposes.py`), в роуте — `model_choices` и `trial_llm` (`web/CLAUDE.md`).
- Запасная цена для оценки — `fallback_cost` в `core/llm_gateway/stats.py`.
- Промпт содержит слово «JSON»; ответ модели разбирается как данные: каждая ссылка на пост или канал сверяется со входом.
- Вызов LLM идёт раньше своих изменений в базе; негодный ответ повторяется не больше `MAX_ATTEMPTS` раз, отказ записывается так, чтобы платный вызов не повторялся каждый тик.
- Шаг воркера: строка в `LLM_STEPS` и `STEP_ROUTES` (`worker/main.py`), лимит работы за тик, тест порядка шагов.
- `docs/architecture/llm-gateway.md`: таблицы `max_tokens`, `purpose` и реакций на исключения; `docs/architecture/worker-tick.md` — для шага.

## 5. Новый вид промпта (`kind`)
- `PROMPT_KINDS` в `core/db/models.py` и миграция, пересоздающая `ck_prompts_kind`.
- Файл `prompts/<kind>_v1.md` со словом «JSON» и формой ответа; разбор ответа — в коде того модуля, который зовёт LLM (`prompts/CLAUDE.md`).
- `KIND_LABELS` в `web/routes/prompts.py`: без подписи раздела на `/prompts` не будет.
- Обычно вместе с рецептом 4.

## 6. Страница или раздел админки
- Роутер в `web/routes/`, подключение в `web/app.py`.
- Раздел меню: `MENU` и `MENU_GROUPS` в `web/templating.py`, путь в `IMPLEMENTED` (`web/routes/pages.py`) — иначе его перекроет заглушка.
- Шаблон: `{% import "_ui.html" as ui %}`, заголовок через `ui.page_header`, без `style="`, таблица в `.table-wrap`; время — `local_dt`, деньги — `usd`.
- Список длиннее 50 строк — по страницам, `page: Annotated[int, Query(ge=1, le=10_000)]`.
- Тесты: страница меню попадает в дымовой тест сама (`test_menu_page_renders`), страницу-деталь добавить в `tests/test_web_ui.py`; свой `client` — по образцу соседнего `tests/test_web_*.py`.
- Изменяющее действие работает без `app.js`: обычная форма (303) или HTMX (`HX-Redirect` либо часть `_*.html`).

## 7. Платное действие в админке
- Обычный `def`, LLM — только через `LlmDep`; вызов раньше изменений в базе.
- Цена заранее: `estimate_cost` в контексте страницы, кнопка `.paid` с `hx-confirm`.
- `BudgetExceeded`, `PeakHoursDeferred`, `LLMError` → `session.rollback()` и 400 с текстом.
- Тест отказа бюджета: 400 и ничего не сохранено (образец — `tests/test_web_llm.py`, `test_check_over_budget_is_400_and_saves_nothing`).

## 8. Новый секрет
- Из окружения: поле `SecretStr` в `core/config.py`, строка в `.env.example`, список в правиле 2 корневого `CLAUDE.md`, значение в `_secret_values` (`core/worker_status.py`), шаг в `docs/CHECKLIST.md`.
- Из базы: колонка `*_enc`, запись и чтение только через `core/secrets_box.py`; значение попадает в `redact` через `known_secrets` (`core/telegram_setup.py`) или `provider_secrets` (`core/llm_gateway/registry.py`); колонка добавляется в `_TARGETS` в `core/secrets_rekey.py`.
- В шаблоны уходит только состояние «задан / нет / не читается»; поле ввода — `type="password"` без `value`.
- В тексте исключения и в логе секрета нет: там, где он может оказаться в чужом тексте ошибки, пишется только имя класса.
- Тест, что значение не встречается в ответе страницы и в `worker_status` (образец — `assert_no_secrets` в `tests/test_web_dev.py`).

## 9. Инструмент MCP
- Функция в `mcp_server/queries.py` (только чтение, JSON-совместимый ответ, `limit` через `normalize_limit`) и обёртка в `mcp_server/server.py` с русским описанием.
- Имя в `TOOL_NAMES`; число инструментов — в `test_server_registers_thirteen_tools`.
- Новая таблица в запросе — `READER_TABLES`, затем перезапуск `web`.
- Тест в `tests/test_mcp_queries.py`: данные, пустой результат, «не найдено».

## 10. Зависимость
- Только если постановка прямо разрешает (правило 4).
- `pyproject.toml` и закреплённая версия в `constraints.txt`; импорт — в одном модуле, это записывается в его `CLAUDE.md` и в «Стек» корневого.
- Пересборка образа: слой с зависимостями пересобирается при правке этих двух файлов.

## 11. Срочное уведомление
- Событие в `EVENTS`, страница в `EVENT_PATH`, проверка в `evaluate`, текст «восстановлено» в `RECOVERY_TEXTS` (`core/alerts.py`).
- Подпись события `sig` не должна меняться от тика к тику, иначе сообщение уходит каждый раз.
- Текст — 1–3 строки по-русски, без секретов.
- `docs/architecture/alerts.md`; тест в `tests/test_alerts.py` на `ok → bad`, повтор и `bad → ok`.

## 12. Переменная окружения
- Поле в `core/config.py` (пустое значение = не задано), строка в `.env.example`, список в правиле 2 корневого `CLAUDE.md`.
- Контейнер `mcp` идёт без `env_file`: нужную ему переменную добавляют в `environment` сервиса `mcp` в `docker-compose.yml`.
- Секрет — ещё и рецепт 8. Шаг для автора — `docs/CHECKLIST.md`; для сервера — `docs/DEPLOY.md`.
