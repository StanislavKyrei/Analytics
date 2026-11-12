# P4 — документация для Claude Code: CLAUDE.md по папкам, ARCHITECTURE, README

Ветка: task/P4-docs

## Цель
Любой субагент с чистым контекстом 40–50 тыс. токенов за минимум чтения знает ровно то, что нужно для его папки, и не нарушает инварианты. Документация сверена с кодом, команды записаны в одном месте, старые планы убраны в архив. Код не меняется.

## Контекст
- Постановка: `docs/requests/P4.md` — разделы «Найденные проблемы», «Главное ограничение», «Как писать CLAUDE.md», «Пункт 1» … «Пункт 6», «Готово, когда (весь план)».
- Текущий корневой `CLAUDE.md` — переписывается в пункте 2.
- Старые планы — только подсказка, где искать (факты — из кода): `docs/tasks/P2-mvp.md`, раздел «Общие решения» (строки 13–79); `docs/tasks/P3-fixes.md`, раздел «Общие решения» (строки 23–109). После 6.1 они лежат в `docs/tasks/archive/`.
- Ключевой код: `worker/main.py` (`tick`, `LLM_STEPS`, `run_llm_steps`), `core/llm_gateway/client.py` (`call_llm`, `LLMResult`), `core/llm_gateway/errors.py`, `core/db/models.py`, `core/db/settings.py` (`get_setting`, `set_setting`), `core/prompts.py`, `core/worker_status.py`, `core/db/migrations/versions/0001…0013`.

## Общие решения

### Что можно менять
- Можно: `*.md` (кроме `prompts/*_v*.md` — тексты промптов для LLM), `.claude/**` (кроме `.claude/settings.local.json`), `.gitignore`.
- Нельзя: `.py`, шаблоны, миграции, тесты, `pyproject.toml`, `docker-compose.yml`, `Dockerfile`, `Makefile`, `.env*`, `secrets/`, `prompts/*_v*.md`. Читать их (кроме `.env`, `secrets/`, `*.session`) — можно.
- Если для честной документации нужна правка кода — не править, в отчёт строку `Код к исправлению: <путь>:<строка> — что не так`.
- Правило `implementer` «файлы в `docs/tasks/` не меняй» действует везде, кроме подзадач 6.1 и 6.2, которые это прямо разрешают. Файл плана `docs/tasks/P4-docs.md` субагент не меняет никогда.

### Факты — только из кода
- Имена функций, классов, исключений, полей, статусов, ключей настроек, констант — копировать из кода. Каждое имя, попавшее в документ, проверить: `grep -rn "<имя>" core web worker mcp_server tests prompts`.
- Расхождение старого плана с кодом → в документ идёт код; в отчёт строку `Расхождение: <план, раздел> — код <путь>: <что>`.

### Как читать, чтобы хватило контекста
- Никогда не читать `web/static/*.min.js`.
- Файлы длиннее ~300 строк (`core/db/models.py`, `web/routes/channels.py`, `web/routes/metrics.py`, `web/routes/prompts.py`, `tests/test_web_*.py`, `tests/test_models.py` и др.) — сначала `grep -n` по имени, потом чтение диапазона.
- Тесты — `grep -n "def test_" tests/<файл>` и точечное чтение; целиком не читать.
- Старые планы — только раздел «Общие решения» по номерам строк из «Контекста».

### Карта тем: одна мысль — одно место
| Тема | Где живёт | Остальные |
| --- | --- | --- |
| Команды (compose, pytest, ruff, `docker compose cp`, `MSYS_NO_PATHCONV=1`, запрос к БД) | корневой `CLAUDE.md`, «Команды» | ссылка |
| Структура репозитория, жёсткие правила 1–13, словарь | корневой `CLAUDE.md` | ссылка |
| Поток данных, статусы `channels`/`posts` и переходы, тик воркера, purpose/priority, бюджет, таблица «исключение шлюза → что делает вызывающий», общая модель промптов/снимков и версий метрик, ключи `settings`, состояние системы, миграции 0001–0013, расхождения с планами; всё про `worker/`, `core/bot.py`, `core/drafts.py`, `core/forecasts.py` | `docs/ARCHITECTURE.md` | ссылка «раздел «…» в `docs/ARCHITECTURE.md`» |
| Внутренние инварианты, ловушки и тесты модуля | вложенный `CLAUDE.md` папки | — |
| Как написать миграцию (образец, номер, `downgrade`) | `core/db/CLAUDE.md` | корневой — одной ссылкой |
| Фикстуры, моки, соответствие «модуль → тесты» | `tests/CLAUDE.md` | ссылка |
| Запуск для человека, ключи и вход | `README.md` + `docs/CHECKLIST.md` (не дублировать) | ссылка |

### `docs/ARCHITECTURE.md`: разделы и бюджет
Шапка (3–5 строк: что это, когда читать). Заголовки ровно такие, в этом порядке; ссылки из других файлов — «раздел «<заголовок>» в `docs/ARCHITECTURE.md`». Итого ≤ 300 строк.
| Раздел | ~строк | Подзадача |
| --- | --- | --- |
| `## Поток данных` | 20 | 1.1 |
| `## Статусы каналов и постов` | 30 | 1.1 |
| `## Тик воркера` | 25 | 1.1 |
| `## Шлюз LLM` | 45 | 1.2 |
| `## Промпты и снимки` | 25 | 1.3 |
| `## Метрики и версии` | 25 | 1.3 |
| `## Настройки (таблица settings)` | 30 | 1.3 |
| `## Сводки, профиль, прогнозы, черновики` | 40 | 1.4 |
| `## Состояние системы` | 15 | 1.4 |
| `## Миграции` | 20 | 1.5 |
| `## Расхождения с ранними планами` | 20 | 1.5 |
Подзадача 1.1 создаёт все заголовки; незаполненный раздел содержит строку `_(заполняется в подзадаче 1.N)_`. Подзадача заполняет только свои разделы и не правит чужие.

### Как писать любой `CLAUDE.md`
- Только то, что не видно из кода за минуту: контракты, инварианты, «нельзя/обязательно», ловушки, неочевидные решения с причиной, как проверить. Не пересказывать код, не перечислять все функции — путь к файлу и 1 строка зачем.
- Без `@`-импортов. Пути — от корня репозитория в обратных кавычках: `core/llm_gateway/client.py`.
- Русский язык; идентификаторы, команды и пути — как в коде. Короткие пункты.
- Бюджет: корневой ≤ 120 строк; вложенный 20–60 строк; `docs/ARCHITECTURE.md` ≤ 300.
- Вложенный — строго по шаблону:
  ```
  # <папка> — <одна строка: что здесь>
  ## Точки входа        — файлы и главные функции, кто их вызывает
  ## Инварианты          — что нельзя нарушать (с причиной в 1 строку)
  ## Ловушки             — что уже ломалось / неочевидно
  ## Как проверить       — какие тесты из tests/ относятся к папке, команда
  ## Связи               — с какими модулями договорённости (путь)
  ```
  Команду запуска тестов не переписывать — «команды — в корневом `CLAUDE.md`, «Команды»; файлы: `tests/test_x.py`, …».

### Вложенные `CLAUDE.md` (пункт 3): общий порядок и критерий
- Читать: файлы своей папки (большие — `grep -n` + диапазон), связанные тесты через `grep -n "def test_"`, нужные разделы `docs/ARCHITECTURE.md`. Чужие папки — только `grep` по именам на границе.
- Всё, что уже есть в `docs/ARCHITECTURE.md`, — ссылкой, не копией. Найденное в коде, чего нет в постановке, — дописать, если это инвариант или ловушка.
- Готово, когда: файл по шаблону, 20–60 строк (`wc -l`); каждое имя из файла находится `grep` в коде; нет `@`; `git status --short` — только этот файл.

### Пути, которые появятся позже
Пункты 1–2 и 4 могут ссылаться на вложенные `CLAUDE.md` (пункт 3) и `docs/tasks/archive/` (6.1) заранее. Это допустимо; существование всех путей проверяет 6.3.

### Отчёт субагента — дополнительные строки
Кроме обычного отчёта `implementer`: `Строк: <файл> — N`; строки `Расхождение: …` и `Код к исправлению: …` (если есть). Оркестратор в конце каждого пункта переносит их в раздел «Найдено по ходу» этого плана.

### Проверка doc-подзадачи
Код не меняется, поэтому субагенту достаточно: `git status --short` (только разрешённые файлы этой подзадачи), `wc -l`, `grep` по именам. Тесты и линтер после подзадачи запускает оркестратор как обычно.

## Допущения
1. Slug — `docs`. Текст постановки сохранён в `docs/requests/P4.md` в коммите плана (на него ссылаются подзадачи).
2. `.claude/settings.local.json` уже игнорируется глобальным git ignore пользователя; в `.gitignore` репозитория его всё равно добавляем (для других машин).
3. В Claude Code `deny` сильнее `allow`, исключение для `.env.example` сделать нельзя → `Read(./.env.*)` не добавляется (иначе закроется `.env.example`); это пишется в отчёт пункта 5. `Read(./.env)` уже запрещён.
4. Кроме `Bash(docker compose down -v*)` добавляется `Bash(docker compose down --volumes*)` — та же защита тома `pgdata` в длинной форме флага.
5. Правка `.claude/settings.json` и `.claude/**` в auto mode может спросить подтверждение — это ожидаемо.
6. Строка P4 в `STATUS.md` добавлена при составлении плана; 6.2 её только сверяет (дальше её ведёт `/auto`).
7. Места в коде, которые стоит исправить, не исправляются — копятся в разделе «Найдено по ходу» и в итоговом отчёте.
8. Внутри перенесённых в архив планов ссылки не правятся — это исторические документы.

## Чего не делать
- Не менять код, тесты, миграции, docker-файлы, `Makefile`, `pyproject.toml`, тексты промптов `prompts/*_v*.md`.
- Не копировать в документацию большие куски кода или старых планов — только выжимку и пути.
- Не создавать `CLAUDE.md` вне списка пункта 3 (у `worker/`, `core/bot.py`, `core/drafts.py`, `core/forecasts.py` — нет своего).
- Не использовать `@`-импорты в `CLAUDE.md`.
- Не читать и не выводить `.env`, `secrets/`, `*.session`; не читать `web/static/*.min.js`.
- Не запускать реальные вызовы DeepSeek, Telegram, Bot API; не запускать `docker compose down -v`.
- Не добавлять правила в `allow`; не менять смысл и порядок работы `/task` и `/auto`.
- Не сливать ветку в `main`.

## Пункт 1. Единый источник архитектурных решений
Результат: `docs/ARCHITECTURE.md` (≤ 300 строк, 11 разделов, сверено с кодом); `docs/spec/README.md` объясняет роль папки.
Проверка пункта: `wc -l docs/ARCHITECTURE.md` ≤ 300; `grep -n "заполняется в подзадаче" docs/ARCHITECTURE.md` пусто; `git diff --stat main` — только `docs/ARCHITECTURE.md`, `docs/spec/README.md` и учёт; тесты и линтер зелёные.

- [x] 1.1 Каркас, поток данных, статусы, тик воркера
  Файлы: `docs/ARCHITECTURE.md` (новый).
  Читать: `worker/main.py` целиком; `core/db/models.py` — `grep -n "class \|status"` и диапазоны `Channel`, `Post`; переходы — `grep -rn "status" core/collector core/extraction web/routes/channels.py worker --include=*.py` и точечно `core/collector/worker_tasks.py`, `core/collector/channels.py`, `core/extraction/step.py`; подсказки — «Общие решения» старых планов (строки — в «Контексте»).
  Что сделать: создать файл: шапка + все 11 заголовков (см. «Общие решения»). Заполнить:
  - «Поток данных» — цепочка Telegram → `posts` → извлечение → значения метрик / прогнозы → сводка → черновики → публикация после одобрения; на каждом шаге: модуль, кто запускает (шаг воркера / действие в админке), таблица.
  - «Статусы каналов и постов» — все значения `channels.status` и `posts.status` из кода; таблица переходов «из → в | кто (путь, функция) | когда»; где ставится `posts.error`.
  - «Тик воркера» — порядок шагов `tick()` (сбор → `LLM_STEPS` по порядку), лимиты за тик (`EXTRACTION_BATCHES_PER_TICK`, `METRIC_RUN_BATCHES_PER_TICK`, `TICK_SECONDS`), что делает `run_llm_steps` без ключа и при исключениях шлюза, `force_poll`, запись состояния (`record_status`).
  Готово, когда: файл есть, 3 раздела заполнены (≤ ~80 строк), остальные — с заглушкой; каждое значение статуса находится `grep` в коде.

- [x] 1.2 Шлюз LLM
  Файлы: `docs/ARCHITECTURE.md` (только раздел «Шлюз LLM»).
  Читать: `core/llm_gateway/client.py`, `errors.py`, `pricing.py`, `split.py`, `stats.py`; вызывающих — `grep -rn "call_llm(\|purpose=\|except .*LLM\|BudgetExceeded\|PeakHoursDeferred\|split_on_reject\|estimate_cost" core web worker --include=*.py` и диапазоны вокруг.
  Что сделать: единственная точка вызова; параметры `call_llm` в 1–2 строки; бюджет — ключи `monthly_limit_usd`, `reserve_usd`, `peak_hours_utc`, `llm_prices` и правило `check_budget` для `daily`/`backfill` в пик и в резерве; запись `llm_usage` и `session.commit()` внутри шлюза → вызывающий зовёт LLM до своих изменений; список purpose из вызывающих и `base_purpose`; таблица «исключение → когда → что записано в `llm_usage` → что делает вызывающий (путь)»; деление пачки `split_on_reject`; `estimate_cost` и запасные цены для оценки в админке. Внутренние детали (повторы, фейковый `client`) — не здесь, а в `core/llm_gateway/CLAUDE.md` (пункт 3).
  Готово, когда: раздел ≤ 45 строк, все 6 исключений в таблице с реальной реакцией вызывающих; имена проверены `grep`.

- [x] 1.3 Промпты, метрики, настройки
  Файлы: `docs/ARCHITECTURE.md` (разделы «Промпты и снимки», «Метрики и версии», «Настройки (таблица settings)»).
  Читать: `core/prompts.py`, `core/db/settings.py`, `core/metrics/*.py` (через `grep -n "^def \|^class "` и диапазоны), модели `Prompt`/снимков/`Metric` в `core/db/models.py` через `grep -n`; все ключи — `grep -rn "get_setting(\|set_setting(" core web worker mcp_server`.
  Что сделать:
  - «Промпты и снимки» — kind'ы (по файлам `prompts/*_v*.md` и коду), ровно одна активная версия на kind (индекс), `create_version`/`activate`, `sync_prompt_files` и кто зовёт `sync_prompts_at_startup`, снимок и хеш (`save_snapshot`), где хеш и модель хранятся у извлечения; старые версии не удаляются.
  - «Метрики и версии» — метрика как данные; что меняет версию и куда пишется история; `applies` по ролям канала; пересчёт истории (`core/metrics/runs.py`, курсор) и «только метрика» (`core/metrics/only.py`); агрегаты.
  - «Настройки» — таблица «ключ | смысл | значение по умолчанию (из кода) | кто читает/пишет (путь)» по всем найденным ключам; правило: доступ только через `core/db/settings.py`.
  Готово, когда: три раздела заполнены в бюджете; каждый ключ таблицы найден `grep`.

- [x] 1.4 Сводки, профиль, прогнозы, черновики, состояние системы
  Файлы: `docs/ARCHITECTURE.md` (разделы «Сводки, профиль, прогнозы, черновики», «Состояние системы»).
  Читать: `core/digest/*.py`, `core/profile/*.py`, `core/forecasts.py`, `core/drafts.py`, `core/bot.py`, `core/worker_status.py` — `grep -n "^def \|^class \|^[A-Z_]* ="` и диапазоны.
  Что сделать: сводки — расписание `digest_times` по Asia/Tbilisi, отбор постов и связь пост↔сводка, защита от повторов, сюжеты; быстрый анализ канала и профиль — когда запускаются, что пишут; прогнозы — откуда берутся (только при `quote_ok` — проверить), исход и рейтинг; черновики → одобрение → публикация через `core/bot.py` (Bot API через httpx, только после одобрения), уведомления. У `worker/`, `core/bot.py`, `core/drafts.py`, `core/forecasts.py` нет своих `CLAUDE.md` — их инварианты целиком здесь. «Состояние системы» — ключ `worker_status`, `build_status`/`write_status`, `redact` секретов, `WORKER_STALE` и баннер, метки Telegram/DeepSeek.
  Готово, когда: два раздела заполнены в бюджете; имена проверены `grep`.

- [x] 1.5 Миграции, расхождения, `docs/spec/README.md`, сборка файла
  Файлы: `docs/ARCHITECTURE.md` (разделы «Миграции», «Расхождения с ранними планами», шапка), `docs/spec/README.md`.
  Читать: `grep -n "revision\|op\.\|postgresql_where" core/db/migrations/versions/*.py` (и docstring первых строк); «Общие решения» `docs/tasks/P2-mvp.md` и `docs/tasks/P3-fixes.md`; `docs/requests/P3.md` (106 строк).
  Что сделать: «Миграции» — таблица `| № | файл | что меняет |`, 13 строк по одной. «Расхождения с ранними планами» — что поменялось в P3 относительно P2 и где план расходится с кодом: «было → стало → путь». `docs/spec/README.md` (5–10 строк): папка для продуктовых постановок высокого уровня; актуальная «План v4» — во внешнем документе, экспорт кладёт пользователь в `docs/spec/plan-v4.md` (подзадача 6.5); до этого источник истины — `docs/ARCHITECTURE.md` (как устроено) + `docs/requests/<ID>.md` (что сделать). Финальный проход по файлу: нет заглушек, нет повторов между разделами, ≤ 300 строк.
  Готово, когда: `wc -l docs/ARCHITECTURE.md` ≤ 300; `grep -n "заполняется в подзадаче"` пусто; 13 строк миграций; `docs/spec/README.md` обновлён.

## Пункт 2. Корневой CLAUDE.md — переписать
Результат: корневой `CLAUDE.md` ≤ 120 строк, без противоречий, команды — только здесь, актуальная структура.
Проверка пункта: `wc -l CLAUDE.md` ≤ 120; `grep -n "make" CLAUDE.md` — только строка «make на хосте нет; Makefile — справка для Linux»; `grep -n "Графики (позже)" CLAUDE.md` пусто; `grep -n "^@\| @[a-z./]" CLAUDE.md` пусто; тесты и линтер зелёные.

- [x] 2.1 Раздел «Команды» (каждую команду запустить)
  Файлы: `CLAUDE.md`.
  Читать: `.claude/agents/implementer.md` («Особенности проекта»), `.claude/commands/task.md` («Особенности этого проекта»), `.claude/commands/auto.md` (п. 3.1), `Makefile`, `grep -n "services:\|^  [a-z]*:\|ports\|profiles" docker-compose.yml`.
  Что сделать: заменить раздел «Команды» (постановка, пункт 2): `docker compose up -d --build` (код запечён в образ → после правок на хосте пересборка, иначе тесты гоняют старый код); тесты `docker compose exec -T web pytest -q` и один файл/тест `… pytest -q tests/test_x.py -k name`; линтер `docker compose exec -T web sh -c "ruff check . && ruff format --check ."`; форматирование в контейнере + `docker compose cp web:/app/<файл> <файл>`; запрос к базе `docker compose exec -T web python -c "…"` с `core.db.session.SessionLocal` (не psql); `MSYS_NO_PATHCONV=1` для путей контейнера в Git Bash; миграции пишутся вручную (`make revision` на Windows не работает) — подробности в `core/db/CLAUDE.md`; одна строка «make на хосте нет; Makefile — справка для Linux». Из «Стека» убрать дубль про make.
  Готово, когда: каждая команда, кроме разрушительных, запущена (один тест через `-k`, линтер, `python -c` с `SessionLocal` и безобидным `SELECT 1`/подсчётом) — результаты в отчёте; раздел ≤ ~20 строк.

- [x] 2.2 «Структура», «Где что читать», «Экономия контекста»
  Файлы: `CLAUDE.md`.
  Читать: `git ls-files | grep -v "^tests/"`; при необходимости `head -5` файла для одной строки описания.
  Что сделать: «Структура» — актуальное дерево, одна строка на папку или неочевидный файл (обязательно: `core/profile/`, `core/drafts.py`, `core/forecasts.py`, `core/prompts.py`, `core/worker_status.py`, `core/db/settings.py`, `core/llm_gateway/split.py`, `errors.py`, `stats.py`, `web/templating.py`, `docs/ARCHITECTURE.md`, `docs/tasks/archive/`); пометка «→ свой CLAUDE.md» у `core/llm_gateway/`, `core/db/`, `core/collector/`, `core/extraction/`, `core/metrics/`, `core/digest/`, `core/profile/`, `web/`, `tests/`, `prompts/`, `mcp_server/`; ≤ 35 строк. «Где что читать» (5–8 строк) и «Экономия контекста» (4–6 строк) — по постановке, пункт 2; в «Экономии» — конкретные большие файлы: `web/static/*.min.js`, `tests/test_web_channels.py`, `tests/test_web_prompts.py`, `tests/test_models.py`, `web/routes/channels.py`, `web/routes/metrics.py`, `web/routes/prompts.py`, `core/db/models.py`.
  Готово, когда: каждый путь из «Структуры» существует или будет создан в этом плане (пункт 3, 6.1); разделы в бюджете.

- [x] 2.3 «Спецификации», «документация — часть задачи», чистка и бюджет
  Файлы: `CLAUDE.md`.
  Что сделать: «Спецификации» — противоречие между постановкой (`docs/requests/<ID>.md`), `docs/ARCHITECTURE.md` и кодом → остановись и спроси; `docs/spec/` — продуктовые постановки, если есть файл по теме. Правило: если подзадача меняет контракт, инвариант, статусы, команду или структуру — обновить соответствующий `CLAUDE.md`/`docs/ARCHITECTURE.md` в той же подзадаче. «Стек»: ECharts уже подключён (`web/static/echarts.min.js`), убрать «Графики (позже)». Сохранить по смыслу: «Что это», «Главный принцип — простота», жёсткие правила 1–13, «Готово, когда» (команды — ссылкой на «Команды»), «Словарь». Убрать всё, что теперь живёт в `docs/ARCHITECTURE.md`.
  Готово, когда: проверка пункта 2 проходит; правила 1–13 на месте (сравнить с `git show main:CLAUDE.md`).

## Пункт 3. Вложенные CLAUDE.md
Результат: 11 вложенных `CLAUDE.md` по шаблону, 20–60 строк каждый, без дублей с корнем и `docs/ARCHITECTURE.md`.
Проверка пункта: `wc -l` всех 11 файлов — от 20 до 60; `grep -rln "^@" --include=CLAUDE.md .` пусто; у каждого 6 разделов шаблона (`grep -c "^## "` = 5 плюс заголовок); тесты и линтер зелёные.
Порядок и критерий для всех подзадач — «Общие решения», «Вложенные `CLAUDE.md` (пункт 3)». Ниже — только то, что обязательно отразить (проверить по коду; не подтвердилось — не писать, а в отчёт «Расхождение»).

- [x] 3.1 `core/llm_gateway/CLAUDE.md`
  Тесты: `tests/test_llm_client.py`, `test_llm_ping.py`, `test_llm_pricing.py`, `test_llm_split.py`, `test_llm_stats.py`.
  Отразить: единственная точка вызова LLM; `call_llm(...)` и `LLMResult`; шлюз сам пишет `llm_usage` и делает `session.commit()` → вызывающий вызывает LLM до своих изменений в базе; режим размышления у модели по умолчанию включён → всегда передаётся `thinking` явно (`disabled`), включение только параметром `thinking=True`; JSON-режим требует слово JSON в промпте; иерархия исключений из `errors.py` (реакция вызывающих — ссылкой на раздел «Шлюз LLM» в `docs/ARCHITECTURE.md`); повторы только для сети/429/5xx (`RETRYABLE`, `RETRY_PAUSES`); `split.py`; `estimate_cost` в `stats.py`; `ping.py` — ручная проверка ключа (не в тестах); в тестах — фейковый `client` (путь к примеру в `tests/test_llm_client.py`).

- [x] 3.2 `core/db/CLAUDE.md`
  Читать также: `core/db/migrations/script.py.mako`, `env.py`, последний файл в `versions/`, `core/db/session.py`, `core/db/settings.py`. Тесты: `tests/test_models.py` (только `grep`), `tests/test_settings_store.py`.
  Отразить: миграции пишутся вручную по образцу последнего файла, номер — следующий после последнего в `versions/`, `revision`/`down_revision`, всегда с `downgrade`; модель в `models.py` меняется в той же подзадаче, `tests/test_models.py` проверяет ограничения; список уникальных и частичных индексов, на которых держится идемпотентность (`grep -n "Index(\|UniqueConstraint\|postgresql_where\|unique=True" core/db/models.py` и в миграциях) — по строке на индекс: что гарантирует; настройки только через `core/db/settings.py` (ключи — ссылкой на раздел «Настройки» в `docs/ARCHITECTURE.md`); время в UTC (`DateTime(timezone=True)` — проверить); `SessionLocal`; миграции применяются при старте web.

- [x] 3.3 `core/collector/CLAUDE.md`
  Тесты: `tests/test_telegram.py`, `test_store.py`, `test_channels.py`, `test_login.py`, `test_worker_tasks.py`. Версия Telethon — `grep -n -i telethon pyproject.toml`.
  Отразить: Telethon только здесь, версия закреплена; только чтение, аккаунт ничего не отправляет; пауза между запросами (`request_pause_seconds`) и FloodWait; файл сессии `/secrets/collector.session`, вход — `python -m core.collector.login` при остановленном воркере (точная команда — проверить по `login.py`/`cli.py`, с `MSYS_NO_PATHCONV=1` — ссылкой на корень); статусы каналов — ссылкой на ARCHITECTURE, здесь только кто какой переход делает внутри папки; идемпотентность записи постов (`store.py`, upsert по уникальному ключу).

- [x] 3.4 `core/extraction/CLAUDE.md`
  Тесты: `tests/test_prefilter.py`, `test_extraction_build.py`, `test_extraction_run.py` (только `grep`), `test_extraction_schema.py`, `test_extraction_step.py`, `test_quotes.py`.
  Отразить: конвейер `prefilter` → `build` → `run` → `step`; пачка до N постов одного канала, приоритеты `daily`/`backfill`; мягкая проверка ответа (`schema.py`); проверка цитат (`quotes.py`), в `forecasts` идёт только при `quote_ok` (проверить по `core/forecasts.py`); `is_current` и снимок промпта с хешем и моделью; при `LLMRejected` пачка делится пополам до одного поста → `posts.status = 'error'`, текст в `posts.error`.

- [x] 3.5 `core/metrics/CLAUDE.md`
  Тесты: `tests/test_metric_types.py`, `test_metric_store.py`, `test_metric_runs.py` (только `grep`), `test_metric_only.py`, `test_metric_aggregate.py`.
  Отразить: метрики — данные, а не код; изменение instruction/type/params → `version + 1` и запись в `metrics.history`, ничего не удалять (имена полей — из `models.py`); `applies` по ролям канала; `types.py` — валидация значений; `only.py`; пересчёт истории `runs.py` с курсором (миграция `0013`); `aggregate.py` — для графиков. Общую модель версий не повторять — ссылка на раздел «Метрики и версии».

- [x] 3.6 `core/digest/CLAUDE.md` и `core/profile/CLAUDE.md`
  Тесты: `tests/test_digest_schedule.py`, `test_digest_input.py`, `test_digest_build.py`; `tests/test_profile.py`, `test_profile_quick.py`, `test_profile_stats.py`.
  Отразить: digest — расписание `digest_times` по Asia/Tbilisi (`schedule.py`), отбор постов (`input.py`, связь пост↔сводка из миграции `0012`), защита от бесконечных повторов, сборка и сюжеты (`build.py`); profile — быстрый анализ канала (`quick.py`), статистика (`stats.py`), профиль (`profile.py`), когда запускаются (шаги `channel_quick`, `profile` в `LLM_STEPS`). Два файла, каждый 20–60 строк.

- [x] 3.7 `web/CLAUDE.md`
  Читать: `web/app.py`, `web/templating.py`, `web/deps.py`, `head -30 web/templates/base.html`; роуты — только `grep -n "@router\.\|call_llm\|estimate_cost\|LIMIT\|50"`. Порт — `grep -n "127.0.0.1" docker-compose.yml`. Тесты: `tests/test_web_*.py`, `tests/test_health.py` (только `grep`).
  Отразить: FastAPI + Jinja2 + HTMX без сборки фронта; общий `web/templating.py` (фильтры, глобалы) — использовать его, не создавать свой `Jinja2Templates`; действия, тратящие деньги, — синхронно в запросе, с оценкой цены заранее (`estimate_cost`); админка вызывает DeepSeek только через шлюз и никогда — Telegram; слушает только 127.0.0.1, без авторизации; таблицы по 50 строк; частичные шаблоны `_*.html` — для HTMX; JS только локальные файлы в `web/static/`, `*.min.js` не читать; публикация в канал — только после одобрения; что делает `app.py` при старте (миграции, роль `mcp_reader`, синхронизация промптов — проверить).

- [x] 3.8 `tests/CLAUDE.md`
  Читать: `tests/conftest.py`, `tests/dbutil.py`; примеры моков — `grep -ln "monkeypatch\|Fake\|class .*Client" tests/*.py` и по одному диапазону.
  Отразить: реальный PostgreSQL; `migrated_db_url` (сессионная, все миграции) и `db` (откат после теста, `commit()` = savepoint — проверить по `conftest.py`); `tests/dbutil.py` — зачем; Telegram/DeepSeek/Bot API только моки — по одной ссылке «путь::тест» на типовой пример для каждого; соответствие «модуль → файлы тестов» по префиксам (`test_llm_*` → `core/llm_gateway/` и т. д.) одной таблицей; большие файлы не читать целиком — `grep -n "def test_"`; как запустить один тест — ссылкой на корень.

- [x] 3.9 `prompts/CLAUDE.md`
  Читать: `core/prompts.py`; сборщики промптов — `grep -rn "active_prompt(\|\.format(\|replace(\"{" core --include=*.py` (`core/extraction/build.py`, `core/digest/build.py`, `core/profile/*.py`, `core/drafts.py`, `core/metrics/only.py`); файлы промптов — только `grep -n "JSON\|{[a-z_]*}" prompts/*_v*.md` (не менять).
  Отразить: файлы `<kind>_v<N>.md` — только стартовые тексты: при первом запуске загружаются в таблицу `prompts` (`sync_prompt_files`), дальше источник — база и админка; новая версия = новый файл `_v<N+1>`, старый не править и не удалять; список kind; обязательные элементы — слово JSON для JSON-режима и плейсхолдеры по kind (из сборщиков; как подставляются); тексты на русском.

- [x] 3.10 `mcp_server/CLAUDE.md`
  Читать: `mcp_server/*.py`, `.mcp.json`, `grep -n "mcp\|profiles\|tools" docker-compose.yml`. Тесты: `tests/test_mcp_queries.py` (только `grep`), `test_mcp_role.py`, `test_mcp_server.py`.
  Отразить: только чтение через роль `mcp_reader` (`db_role.py`; создаётся при старте web; пароль из `MCP_DB_PASSWORD` или выводится из `POSTGRES_PASSWORD`); запуск через `.mcp.json` / профиль compose `tools`; новый запрос — только в `queries.py` и с тестом; никаких записей в базу.

## Пункт 4. README для людей
Результат: `README.md` в корне (≤ 80 строк), расширенный `prompts/README.md`, новый `docs/README.md` (10–15 строк).
Проверка пункта: `wc -l README.md docs/README.md prompts/README.md`; в `README.md` нет копий шагов из `docs/CHECKLIST.md` (только ссылки); тесты и линтер зелёные.

- [x] 4.1 `README.md` в корне
  Читать: `docs/CHECKLIST.md` (`grep -n "^#"` и нужные диапазоны), `grep -n "ports\|env_file\|profiles" docker-compose.yml`, `.env.example` (шаблон в git; `.env` не читать), раздел «Команды» корневого `CLAUDE.md`.
  Что сделать: по постановке, пункт 4: что это (2–3 предложения); как поднять без ключей (по `.env.example` и compose — проверить, что web поднимается без ключей DeepSeek/Telegram, не запуская реальных вызовов); адрес админки (`http://127.0.0.1:<порт>` из compose); куда дальше (`docs/CHECKLIST.md`, `docs/ARCHITECTURE.md`, `docs/tasks/STATUS.md`); работа с Claude Code (`/task docs/requests/<ID>.md` на сильной модели → план и ветка; затем auto mode и `/auto <ID>`); секреты — `.env` и `secrets/`, вне git, не коммитить.
  Готово, когда: ≤ 80 строк; все пути и порт сверены с репозиторием.

- [x] 4.2 `prompts/README.md`
  Читать: `core/prompts.py`, `grep -n "@router\.\|trial" web/routes/prompts.py`, `prompts/CLAUDE.md`.
  Что сделать: для человека: как правка промпта в админке соотносится с файлами (файлы — только стартовые; дальше база); как добавить новую версию (в админке или новым файлом `_v<N+1>`, что произойдёт при старте); где пробный прогон (страница и кнопка в админке, что стоит денег). Не дублировать `prompts/CLAUDE.md` — там правила для Claude, здесь — как пользоваться.
  Готово, когда: 10–30 строк; названия страниц и действий сверены с роутами/шаблонами.

- [x] 4.3 `docs/README.md`
  Что сделать: оглавление `docs/` (10–15 строк): `ARCHITECTURE.md`, `CHECKLIST.md`, `requests/`, `spec/`, `tasks/` (`STATUS.md`, планы, `archive/`) — что в каждом и когда читать.
  Готово, когда: 10–15 строк; все пункты существуют или создаются в этом плане (`docs/tasks/archive/` — 6.1).

## Пункт 5. Настройки Claude Code и команды
Результат: `.claude/settings.json` запрещает чтение `*.min.js` и `down -v`; `.gitignore` содержит `.claude/settings.local.json`; `implementer.md`, `task.md`, `auto.md` без дублей команд и с пунктами про документацию.
Проверка пункта: JSON валиден; `grep -rn "pytest -q\|ruff check\|docker compose cp\|MSYS_NO_PATHCONV" .claude/` — пусто (команды только в корневом `CLAUDE.md`); `git diff main -- .claude/` — смысл и порядок шагов `/task` и `/auto` не изменились; тесты и линтер зелёные.

- [x] 5.1 `.claude/settings.json` и `.gitignore`
  Файлы: `.claude/settings.json`, `.gitignore`.
  Что сделать: в `deny` добавить `Read(./web/static/*.min.js)`, `Bash(docker compose down -v*)`, `Bash(docker compose down --volumes*)`; существующие правила не трогать; `allow` не добавлять. `Read(./.env.*)` не добавлять (допущение 3) — в отчёт. В `.gitignore` добавить `.claude/settings.local.json`.
  Готово, когда: `docker compose exec -T web python -c "import json,sys; json.load(sys.stdin)" < .claude/settings.json` без ошибки; `git check-ignore -v .claude/settings.local.json` указывает на `.gitignore` репозитория; `git status --short` — только эти два файла.

- [x] 5.2 `.claude/agents/implementer.md`
  Что сделать: раздел «Особенности проекта» сократить до: «Команды и ловушки — в корневом `CLAUDE.md` (раздел «Команды») и в `CLAUDE.md` папки, которую меняешь» + только специфичное для роли (не читать `.env`/`secrets/`; отступление от подзадачи — в «Проблемы и вопросы»); в «Порядок» добавить шаг «если подзадача меняет контракт/инвариант/статусы — обнови `CLAUDE.md` этой папки или `docs/ARCHITECTURE.md` (если подзадача не запрещает)» и пункт «большие файлы — `grep -n` и чтение диапазона»; шаг 4 — команды проверки ссылкой на корневой `CLAUDE.md`. Frontmatter не менять.
  Готово, когда: в файле нет команд docker compose; порядок шагов и формат отчёта сохранены.

- [x] 5.3 `.claude/commands/task.md`
  Что сделать: шаг 1 — читать `CLAUDE.md`, `docs/tasks/STATUS.md`, `docs/ARCHITECTURE.md`, вложенные `CLAUDE.md` затронутых папок, `docs/spec/` — если там есть файл по теме; старые планы из `docs/tasks/archive/` не читать. «Особенности этого проекта» — убрать команды (ссылка на «Команды» корневого `CLAUDE.md`), оставить правила разбиения (тесты в той же подзадаче, миграция до кода, СТОП для ключей, зависимости только явно, без будущих этапов, последний пункт — итоговая проверка). В шаблон подзадачи добавить строку `Документация: какой CLAUDE.md/ARCHITECTURE обновить (или «нет»)`.
  Готово, когда: шаги 1–8 и их порядок не изменились по смыслу; команд docker compose в файле нет.

- [x] 5.4 `.claude/commands/auto.md`
  Что сделать: в п. 3.1 шаг 4 и в 2 «Подготовка» — команды проверки ссылкой на «Команды» корневого `CLAUDE.md` (сами шаги «пересобрать → тесты → линтер» сохранить); в проверку подзадачи добавить «если менялись контракты — обновлена документация»; в список «ничего лишнего» в `git diff` добавить «вложенные `CLAUDE.md`, если подзадача их не предусматривала». Остальное не менять.
  Готово, когда: структура разделов 1–5 сохранена; команд `pytest`/`ruff`/`MSYS_NO_PATHCONV` в файле нет.

## Пункт 6. Порядок в docs/tasks и итоговая проверка
Результат: старые планы в архиве, ссылки и `STATUS.md` корректны, все пути и имена в документации существуют, бюджеты строк соблюдены, код не тронут.
Проверка пункта: «Готово, когда (весь план)».

- [x] 6.1 Перенос P2/P3 в архив и ссылки
  Файлы: `docs/tasks/P2-mvp.md`, `docs/tasks/P3-fixes.md` → `docs/tasks/archive/`; `docs/tasks/STATUS.md` (колонка «Файл»), `docs/requests/P3.md`, `docs/CHECKLIST.md`, любые другие найденные. Подзадача прямо разрешает менять `docs/tasks/` (кроме `docs/tasks/P4-docs.md`).
  Что сделать: `git mv` обоих файлов; `grep -rn "P2-mvp\|P3-fixes" --include=*.md . .claude` и обновить ссылки на новые пути (внутри самих архивных файлов и `docs/tasks/P4-docs.md` — не править).
  Готово, когда: файлы в `docs/tasks/archive/`; `grep -rn "docs/tasks/P2-mvp.md\|docs/tasks/P3-fixes.md" --include=*.md . .claude` находит только архивные файлы и план P4.

- [x] 6.2 `docs/tasks/STATUS.md`
  Файлы: `docs/tasks/STATUS.md` (подзадача прямо разрешает).
  Что сделать: строка P2 — «Пункты» по факту (`grep -c "^- \[x\]"` и разделы «Пункт» в `docs/tasks/archive/P2-mvp.md`), статус и заметка «шаги с ключами не проверены → `docs/CHECKLIST.md`»; строка P3 — коммит из `git log --oneline main` (`e3b40a3`, проверить); пути — `docs/tasks/archive/…`. Строку P4 не трогать (её ведёт `/auto`), только убедиться, что она есть.
  Готово, когда: все хеши из STATUS.md находятся `git cat-file -e <hash>`; все пути существуют.

- [x] 6.3 Проверка путей и имён в документации
  Файлы: любые `*.md` из разрешённых, если нашлись ошибки.
  Что сделать: по `CLAUDE.md` (все), `README.md`, `docs/README.md`, `docs/ARCHITECTURE.md`, `docs/spec/README.md`, `prompts/README.md`, `.claude/**/*.md` собрать пути: `grep -ohE "(core|web|worker|docs|tests|prompts|mcp_server|\.claude)/[A-Za-z0-9_./*-]+" <файлы> | sort -u` и проверить `[ -e "$p" ]` (шаблоны с `<ID>`, `*`, `_v<N>` — проверить глазами/`ls`). Имена в обратных кавычках: `grep -ohE '\`[A-Za-z_][A-Za-z0-9_.]{3,}\`' … | sort -u` → каждое `grep -rqw` по `core web worker mcp_server tests prompts`; команды и обычные слова отсеять вручную. Несуществующее — исправить в документации.
  Готово, когда: в отчёте — число проверенных путей и имён, список исправленных; ни одного несуществующего пути/имени.

- [x] 6.4 Бюджеты строк и итоговая проверка
  Что сделать: `wc -l` по всем `CLAUDE.md`, `docs/ARCHITECTURE.md`, `README.md`, `docs/README.md` — в лимитах (корневой ≤ 120, вложенные 20–60, ARCHITECTURE ≤ 300, README ≤ 80, docs/README 10–15); превышение — сократить. `grep -rn "pytest -q\|ruff check\|docker compose cp" .claude/` — пусто. Тесты и линтер — командами из корневого `CLAUDE.md`. `git diff --name-only main | grep -vE "\.md$|^\.claude/|^\.gitignore$"` — пусто; `git diff --name-only main -- "prompts/*_v*.md"` — пусто; `.claude/settings.local.json` не в индексе.
  Готово, когда: всё выше выполнено; в отчёте таблица «файл документации → строк».

- [x] 6.5 СТОП (необязательная): экспорт «План v4» — пропущено (пользователь перешёл к слиянию без файла)
  Что сделать пользователю: экспортировать документ «Система анализа Telegram-каналов: логика и архитектура», вкладку «План v4», в Markdown и положить в `docs/spec/plan-v4.md`, затем ответить «готово». Ответ «пропустить» — план завершён без файла.
  Если файл появился: проверить, что `docs/spec/README.md` на него ссылается, закоммитить `P4.6.5: plan-v4`; явные противоречия «План v4 ↔ `docs/ARCHITECTURE.md`» — только перечислить в отчёте, документацию не переписывать.
  Готово, когда: файл закоммичен или пользователь ответил «пропустить».

## Готово, когда (весь план)
- Есть `docs/ARCHITECTURE.md`, переписан корневой `CLAUDE.md`, созданы вложенные `CLAUDE.md` из пункта 3, `README.md`, `docs/README.md`, расширены `prompts/README.md` и `docs/spec/README.md`.
- В корневом `CLAUDE.md` нет противоречий (make, структура, графики), команды записаны в одном месте, в `.claude/**` они не дублируются.
- Все пути в документации существуют, имена из документации находятся в коде, лимиты строк соблюдены.
- `.claude/settings.json` запрещает чтение `*.min.js` и `down -v`; `.claude/settings.local.json` в `.gitignore`.
- Старые планы в `docs/tasks/archive/`, `STATUS.md` корректен.
- Тесты и линтер зелёные; в `git diff --stat main` только `.md`, `.claude/**`, `.gitignore`.

## Отчёт
- В конце каждого пункта: подзадачи → коммиты; найденные расхождения «план ↔ код» и как записаны; что упрощено; сомнения. Строки «Расхождение» и «Код к исправлению» из отчётов субагентов перенести в раздел «Найдено по ходу» ниже (в том же коммите, что и отметка пункта).
- В конце плана дополнительно: таблица «файл документации → строк» (из 6.4) и список мест в коде, которые стоит исправить в будущих задачах (из «Найдено по ходу»; код не менять).

## Найдено по ходу
### Расхождения план ↔ код
- STATUS.md: коммит P3 `5b63681` не входит ни в одну ветку (осиротевший, до переписывания истории); заменён на `e3b40a3` (в `main`).
- P4 3.9 «плейсхолдеры по kind, как подставляются» — код (`core/extraction/build.py`, `core/metrics/only.py`, `core/digest/build.py`, `core/profile/*.py`, `core/drafts.py`): плейсхолдеров нет, текст промпта идёт как `system` без подстановок; данные — отдельным `user`.
- P4 3.4 «в `forecasts` идёт только при `quote_ok` — по `core/forecasts.py`» — код: условие `kind == "forecast" and quote_ok` стоит в `core/extraction/run.py` (`_forecast_rows`), в `core/forecasts.py` слова `quote_ok` нет.
- P3 «Общие решения», состояние системы — код `core/worker_status.py:51`: `redact(text, settings)`, а не `redact(text)`.
- P2 «Общие решения», админка — код `core/llm_gateway/stats.py:17`: есть и `FALLBACK_COST_DIGEST` (в плане две запасные цены).
- корневой `CLAUDE.md`, правило 9 — код `docker-compose.yml:22,25`: uvicorn в контейнере слушает 0.0.0.0, наружу порт открыт только на `127.0.0.1:8000`.
- P3 (`last_polled_at`) — код `web/routes/channels.py:54`: `history_finished` считает историю дочитанной для `active` или `paused` с заполненным `last_polled_at`.
- Уточнение: `quick_analysis_step` и `profile_step` имеют свой лимит `max_channels=5`, не связанный с `*_BATCHES_PER_TICK`.
- Ловушка (в ARCHITECTURE): слот сводки закрывает любая сводка с `created_at` не раньше слота, в т. ч. ручная (`POST /digests/build`), и ручная не уведомляет.
### Код к исправлению (на будущее)
- `web/routes/channels.py:104` — `_roles` читает `roles` через `select(Setting.value)`, минуя `get_setting` (нарушение правила «доступ к settings только через `core/db/settings.py`»; в ARCHITECTURE отмечено как известное нарушение — убрать строку после исправления).
- `core/metrics/runs.py:266` — `LLMBadResponse` (в т. ч. «нет объекта values» из `core/metrics/only.py:109`) ловится общим `except LLMError`: заявка остаётся `running`, на следующем тике та же пачка снова идёт в платный вызов, счётчика попыток нет.
