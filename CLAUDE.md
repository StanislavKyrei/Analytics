# geo-analytics — система анализа Telegram-каналов

## Что это
Админка для автора и 2 человек. Собирает посты ~30 публичных Telegram-каналов (ru/en), извлекает из каждого поста краткий итог, утверждения, прогнозы, цифры и события (LLM — по выбору автора, по умолчанию DeepSeek), считает метрики, которые автор задаёт в админке текстом, дважды в день собирает сводку по сюжетам. Telegram — только источник данных; публикация в канал автора — только после его одобрения.
Интерфейс, промпты для LLM и документация — на русском.

## Главный принцип — простота
- Один язык: Python. Без Node, без сборки фронта.
- Три контейнера: `db` (PostgreSQL 16), `web` (админка), `worker` (сбор, извлечение, сводки).
- Очередь — это статус в строке (`posts.status`, `channels.status`), а не отдельная система задач.
- Метрики и промпты — данные в базе, а не код. Новая метрика или новая версия промпта не требует правки кода.
- Если задачу можно решить проще — решай проще и напиши в отчёте, что упростил.

## Стек
- Python 3.12, FastAPI, Jinja2, HTMX (подключается тегом `<script>`), SQLAlchemy 2 + Alembic, psycopg 3, pydantic v2, pydantic-settings, httpx, pytest, ruff
- Версии всех зависимостей закреплены в `constraints.txt` (Dockerfile ставит с `-c constraints.txt`); обновление — отдельной задачей
- PostgreSQL 16 (образ `postgres:16`). Поиск — встроенный полнотекстовый (tsvector). Без pgvector, TimescaleDB, Redis
- Telethon (версия закреплена) — только в `core/collector`
- `cryptography` (Fernet) — только в `core/secrets_box.py`: шифрование секретов в базе
- LLM: OpenAI-совместимые API через SDK `openai`, по умолчанию DeepSeek — только через `core/llm_gateway`; провайдеры, модели и назначения моделей на задачи — данные в базе, правятся в админке («Модели LLM», `/llm`)
- Telegram Bot API — обычные HTTP-запросы через httpx, без библиотек ботов
- Графики — ECharts тегом `<script>` (`web/static/echarts.min.js`)
- Запуск: docker compose. Разработка в Windows (Docker Desktop), репозиторий D:\Project\Analytics, секреты окружения (БД, `SECRETS_KEY`, запасной ключ DeepSeek) — в `.env` в корне репозитория (вне git); секреты Telegram (аккаунт, сессия, боты, чаты) — в базе зашифрованными, вводятся в разделе «Разработчик» админки; Telegram-переменные `.env` и файл сессии в `secrets/` (вне git) нужны только для разового импорта

## Структура
```
core/                     общий Python-пакет
  config.py               настройки из окружения (pydantic-settings)
  db/                     модели, сессия, миграции (db/migrations/versions/) → свой CLAUDE.md
    settings.py           единственный доступ к таблице settings (ключ → JSON)
  collector/              Telethon: история и опрос новых постов, вход в аккаунт → свой CLAUDE.md
  llm_gateway/            единственная точка вызова LLM → свой CLAUDE.md
    registry.py           провайдеры, модели и назначения моделей в базе (ключи провайдеров — шифротекстом), выбор модели при вызове
    split.py errors.py stats.py   деление пачки; исключения; статистика расходов (в т. ч. по моделям)
  extraction/             prefilter → сборка промпта → извлечение → цитаты → свой CLAUDE.md
  metrics/                метрики: типы, версии, пробный прогон, пересчёт → свой CLAUDE.md
  digest/                 сводки по расписанию и сюжеты → свой CLAUDE.md
  profile/                быстрый анализ канала и профиль → свой CLAUDE.md
  secrets_box.py          шифрование секретов в базе (Fernet; ключ — SECRETS_KEY или из POSTGRES_PASSWORD); rekey_value — перешифровка запасного ключа
  secrets_rekey.py        разовая команда `python -m core.secrets_rekey`: секреты в базе с запасного ключа на SECRETS_KEY (одна транзакция, печатает счётчики)
  telegram_setup.py       аккаунты, боты, каналы публикации и уведомлений в базе; секреты зашифрованы (secrets_box.py); без Telethon и сети
  env_import.py           разовый импорт Telegram-переменных из .env в базу при старте воркера (settings.env_import)
  prompts.py              загрузка промптов из файлов, активная версия, снимки
  forecasts.py            прогнозы: вероятности, исходы, рейтинг каналов
  drafts.py               черновики постов для канала автора, одобрение, публикация
  worker_status.py        блок «Состояние системы» (settings.worker_status)
  bot.py                  Bot API: отправка сообщений, getMe/getChat/getChatMember, проверка канала публикации
  alerts.py               срочные уведомления: события (evaluate), тексты, антиспам и отправка (check_and_send)
web/                      админка → свой CLAUDE.md
  app.py routes/ templates/ static/   приложение; роуты (routes/dev.py — раздел «Разработчик»: аккаунты, боты, каналы, маршруты); шаблоны (_*.html — части для HTMX; _ui.html — макросы интерфейса); CSS, app.js, htmx, echarts
  routes/llm.py           раздел «Модели LLM» (`/llm`): провайдеры, модели, назначения, кнопка «Проверить»; select модели в пробных прогонах
  templating.py           единое окружение Jinja2: фильтры, глобалы, баннер бюджета
worker/main.py            цикл воркера: тик раз в минуту
mcp_server/               MCP-сервер для Claude, только чтение → свой CLAUDE.md
prompts/                  стартовые тексты промптов <kind>_v<N>.md → свой CLAUDE.md
tests/                    pytest на реальном PostgreSQL → свой CLAUDE.md
ops/                      backup.sh, restore-check.sh, deploy.sh — бэкап, проверка восстановления, деплой на сервере (bash, `.env` не читают) → docs/DEPLOY.md
docs/                     ARCHITECTURE.md, CHECKLIST.md, DEPLOY.md, spec/, requests/ (постановки)
docs/tasks/               планы и STATUS.md; законченные планы — в docs/tasks/archive/
.claude/                  агенты, команды /task и /auto, settings.json
```
Корень: `Dockerfile`, `docker-compose.yml`, `Makefile`, `alembic.ini`, `pyproject.toml`, `constraints.txt`, `.mcp.json`, `.env.example`.

## Где что читать
- `docs/ARCHITECTURE.md` — перед любой задачей, затрагивающей больше одного модуля: поток данных, статусы, тик воркера, шлюз LLM, настройки, миграции
- `CLAUDE.md` папки подгружается сам, когда читаешь файлы из неё: там контракты и ловушки этого модуля
- `docs/requests/<ID>.md` — постановка (что сделать); `docs/tasks/<ID>-*.md` — план; `docs/tasks/STATUS.md` — что уже сделано
- `docs/CHECKLIST.md` — шаги автора с ключами (модели LLM, Telegram, Bot API); `docs/spec/` — продуктовые постановки высокого уровня
- `docs/DEPLOY.md` — переезд на VPS и эксплуатация: настройка Ubuntu, перенос базы, доступ к админке, cron, бэкапы (`ops/`), деплой
- Противоречие между постановкой, `docs/ARCHITECTURE.md` и кодом — раздел «Спецификации» ниже

## Экономия контекста
- Никогда не читай `web/static/*.min.js` (`htmx.min.js`, `echarts.min.js`) — это чужая сборка
- Большие файлы не читай целиком: `grep -n` по имени функции или теста, затем чтение диапазона. Особенно `web/routes/channels.py`, `web/routes/metrics.py`, `web/routes/prompts.py`, `tests/test_web_channels.py`, `tests/test_web_prompts.py`, `tests/test_models.py`
- Модели таблиц — `core/db/models.py`: ищи класс по имени, не читай весь файл
- Старые планы в `docs/tasks/archive/` не читай без прямой ссылки

## Команды
make на хосте нет (Python тоже); `Makefile` — справка для Linux. Всё выполняется через docker compose.
- Подъём и пересборка: `docker compose up -d --build`. Код запечён в образ: после любых правок на хосте пересобирай, иначе тесты гоняют старый код. Остановка: `docker compose down` (без `-v`); логи: `docker compose logs -f --tail=100`
- Контейнеры `web`, `worker`, `mcp` работают от пользователя `app` (uid 1000), не от root; `db` — свой образ postgres. Каталоги bind-mount (`core/db/migrations/versions`, `secrets/`) в Docker Desktop под Windows доступны на чтение и запись для любого uid. На Linux-хосте владелец этих каталогов должен быть uid 1000 (или права шире), иначе `alembic revision` и файл сессии Telethon не запишутся
- Все тесты: `docker compose exec -T web pytest -q`; один файл или тест: `docker compose exec -T web pytest -q tests/test_x.py -k name`
- Линтер: `docker compose exec -T web sh -c "ruff check . && ruff format --check ."`
- Форматирование — в контейнере, результат копируется на хост: `docker compose exec -T web ruff format .`, затем `docker compose cp web:/app/<файл> <файл>` для каждого изменённого файла
- Запрос к базе (psql нет): `docker compose exec -T web python -c "from sqlalchemy import text; from core.db.session import SessionLocal; s = SessionLocal(); print(s.execute(text('SELECT 1')).scalar())"`
- Пути контейнера (`/app`, `/secrets`) в Git Bash пиши с префиксом `MSYS_NO_PATHCONV=1`, иначе путь превратится в Windows-путь
- Миграции применяются автоматически при старте `web` (`alembic upgrade head`); вручную: `docker compose exec -T web alembic upgrade head`. Новую миграцию пишут вручную — см. `core/db/CLAUDE.md`
- Роль `mcp_reader` создаётся при старте `web`; `MCP_DB_PASSWORD` обязателен для MCP: у контейнера `mcp` нет `.env` и `POSTGRES_PASSWORD`, без него MCP не стартует и пишет причину в stderr (web без него выводит пароль роли из `POSTGRES_PASSWORD`, но MCP этот пароль не узнает)

## Жёсткие правила
1. Вызовы LLM — только через `core/llm_gateway`. Режим размышления — только у провайдера `deepseek`: выключен по умолчанию и включается только явным параметром.
2. Никогда не читать и не выводить `.env`, `*.session` и содержимое папки `secrets/`. Из окружения приходят только `DATABASE_URL`/`POSTGRES_*`, `DEEPSEEK_API_KEY`, `SECRETS_KEY`, `APP_TZ`, `ADMIN_URL`, `MCP_DB_PASSWORD`, `HEALTHCHECK_URL` (адрес внешнего монитора, необязателен; содержит токен). Секреты Telegram (api_hash, строка сессии, токены ботов) и ключи провайдеров LLM хранятся в базе только зашифрованными (`core/secrets_box.py`); `DEEPSEEK_API_KEY` — запасной ключ провайдера типа `deepseek`, у которого в базе ключа нет. Значения секретов никогда не показываются в админке, логах, `worker_status`, ответах MCP и сообщениях об ошибках.
3. Схема БД меняется только миграцией Alembic.
4. Новые зависимости — только если промпт это разрешает.
5. Telegram: только чтение. Пауза между запросами; при FloodWait — ждать указанное время. Аккаунт-коллектор ничего не отправляет. Исключение — только вход в аккаунт (запрос кода, ввод кода, пароль 2FA, `get_me`): в чаты и каналы аккаунт по-прежнему не пишет.
6. Идемпотентность: повторный запуск любой операции не создаёт дублей (уникальные ключи + upsert).
7. Каждое извлечение хранит хеш собранного промпта и модель. Старые версии промптов и метрик не удаляются.
8. Без сторонних планировщиков и очередей: воркер — простой цикл, работа выбирается по статусам в таблицах.
9. Админка слушает только 127.0.0.1. Авторизации пока нет. Изменяющие запросы принимаются только с разрешённым `Origin` (`ADMIN_URL`, `127.0.0.1:8000`, `localhost:8000`), `Host` — по списку (`web/security.py`).
10. Не реализовывать функции будущих этапов. Если для задачи нужно что-то за её границами — написать в отчёте, а не делать.
11. Тесты pytest на каждую функцию с логикой. Telegram и LLM в тестах — только моки.
12. Код, идентификаторы и комментарии — на английском; тексты интерфейса, промпты и документация — на русском.
13. Время хранится в UTC; показывается по Asia/Tbilisi.

## Спецификации
- Перед задачей читай постановку `docs/requests/<ID>.md` и `docs/ARCHITECTURE.md`; если по теме есть файл в `docs/spec/` (продуктовые постановки) — и его
- Постановка, `docs/ARCHITECTURE.md` и код противоречат друг другу — остановись и спроси, не выбирай сам
- Подзадача меняет контракт, инвариант, статусы, команду или структуру — обнови соответствующий `CLAUDE.md` и `docs/ARCHITECTURE.md` в той же подзадаче: документация — часть задачи

## Готово, когда
- Тесты и линтер зелёные (команды — в разделе «Команды»), миграции применяются на чистой базе
- В конце — отчёт: что сделано, список файлов, какие команды запускались и с каким результатом, что упростил, что вызвало сомнения

## Словарь
канал (channel) · пост (post) · извлечение (extraction) · утверждение (claim) · прогноз (forecast) · метрика (metric) · значение метрики (metric value) · промпт (prompt) · снимок промпта (prompt snapshot) · сводка (digest) · сюжет (story)
