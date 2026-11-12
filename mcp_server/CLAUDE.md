# mcp_server — MCP-сервер для Claude: только чтение базы по stdio

Про роль `mcp_reader` и `MCP_DB_PASSWORD` — корневой `CLAUDE.md`, «Команды»; здесь правила правки. Запись в базу из этой папки запрещена.

## Точки входа
- `mcp_server/server.py`: `build_server`, `main`; девять инструментов (`TOOL_NAMES`) — тонкие обёртки над `mcp_server/queries.py`. Каждый вызов открывает свою сессию и закрывает её.
- `mcp_server/queries.py`: вся логика запросов — функции над `Session`, на выходе JSON-совместимые структуры (даты строкой в `app_tz`, длинные тексты режутся `clip` до `TEXT_LIMIT`). `limit`: по умолчанию 20, максимум 100 (`normalize_limit`).
- `mcp_server/db_role.py`: `reader_password`, `reader_url`, `ensure_reader_role`, `main`. Запускается командой `web` в `docker-compose.yml` после миграций (`python -m mcp_server.db_role || true`); идемпотентен, можно и вручную.
- `mcp_server/__main__.py`: `python -m mcp_server` -> `server.main` (stdio).
- Запуск: `.mcp.json` -> `docker compose --profile tools run --rm -T mcp`; сервис `mcp` в compose живёт в профиле `tools` и поднимается только по запросу.

## Инварианты
- Только чтение, и защищает это роль БД, а не код: `mcp_reader` имеет `SELECT` (выдаётся `ALTER DEFAULT PRIVILEGES`, новые таблицы подхватываются без миграции). Не использовать `core.db.session` (владелец) — `default_session_factory` строит свой движок через `reader_url`: берёт хост, порт и базу из `DATABASE_URL`, пользователя и пароль — свои.
- Секретные таблицы закрыты: `db_role.SECRET_TABLES` (`tg_accounts`, `tg_bots`) — `ensure_reader_role` делает `REVOKE ALL` на каждую существующую при каждом запуске (после `GRANT`/`ALTER DEFAULT PRIVILEGES`). Новую таблицу с секретами добавлять в `SECRET_TABLES`; `tg_targets` секретов не хранит и открыта.
- Пароль: `MCP_DB_PASSWORD`, иначе HMAC от `POSTGRES_PASSWORD`; пустой — `ValueError`. `db_role.main` печатает только имя класса ошибки БД, не текст (в тексте мог быть пароль). Пароль не выводить никогда.
- Новый запрос — только функция в `mcp_server/queries.py` + обёртка в `server.py` + тест. Никаких `INSERT/UPDATE/DELETE`, `commit`, `session.add`.
- `queries.py` не импортирует пакет `mcp` и `web`; `server.py` и `queries.py` не тянут `core.db.session` (тест `test_server_does_not_import_owner_session`).
- stdout принадлежит протоколу JSON-RPC: никаких `print` и логов в stdout, логи — в stderr (`setup_logging`). Тест `test_import_prints_nothing_to_stdout`.
- Ошибки пользователя — `LookupError`/`ValueError` с русским текстом, FastMCP отдаёт их как `isError`. Своих обёрток не добавлять.
- Метрики — только текущая версия (`MetricValue.metric_version == Metric.version`), прогнозы — только текущих извлечений или с исходом. Агрегаты считает `aggregate_rows`/`aggregate_months` из `core/metrics/aggregate.py` — формулу здесь не дублировать.
- Канал — числовой id или username (`resolve_channel`); отклонённый канал с тем же именем проигрывает живому. Период — календарные дни в `app_tz`, `date_to` включительно.

## Ловушки
- Новый инструмент: добавить имя в `TOOL_NAMES`, русское описание (docstring: тест требует кириллицу) и обновить `test_server_registers_nine_tools` (там число 9).
- Сервис `mcp` зависит только от `db`, не от `web`: если `web` ни разу не стартовал, роли нет, подключение падает. Сбой `db_role` в команде `web` игнорируется (`|| true`) и всплывёт только здесь.
- Пароль роли обновляется при каждом старте `web`: сменили `MCP_DB_PASSWORD` или `POSTGRES_PASSWORD` — перезапустить `web`.
- Код запечён в образ: после правок пересобрать (`docker compose --profile tools build mcp`), иначе Claude работает со старой версией. Запуск без `-T` ломает stdio.
- Ключи ответов (`channel`, `post_id`, `from_previous` и т. п.) читает Claude: переименование ломает его сценарии, менять только осознанно.

## Как проверить
- Файлы: `tests/test_mcp_queries.py` (запросы на реальной базе), `tests/test_mcp_role.py` (роль читает, но не пишет; пароль; идемпотентность), `tests/test_mcp_server.py` (инструменты, схема, сессия закрывается, роль в фабрике, нет вывода в stdout). Команды — в корневом `CLAUDE.md`, «Команды».
- Тест нового запроса — в `test_mcp_queries.py` на фикстуре `db`; пустой результат и «не найдено» проверять тоже.

## Связи
- `core/metrics/CLAUDE.md`: `aggregate_rows`, `aggregate_months`; `core/forecasts.py`: `forecast_status`, `FORECAST_STATUSES`, `local_today`.
- `core/db/CLAUDE.md`: модели и права на новые таблицы; `core/config.py`: `mcp_db_password`, `postgres_password`, `app_tz`.
