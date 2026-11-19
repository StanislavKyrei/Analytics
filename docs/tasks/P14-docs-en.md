# P14 — документация для агентов: на английском, коротко, по папкам

Ветка: task/P14-docs-en

## Цель
17 CLAUDE.md ≈ 235 КБ и `docs/ARCHITECTURE.md` 128 КБ → документация для агентов на английском, только то, чего не даёт быстрый grep по коду: назначение, точки входа (имена), контракты, инварианты, ловушки, связанные тесты. Все CLAUDE.md ≤ 45 КБ, каждый ≤ 6 КБ (цель ≤ 4), корневой ≤ 6 КБ, строки ≤ 300 символов. Ничего нормативного не теряется — это доказывают таблицы покрытия (приложение).

## Контекст
- Постановка `docs/requests/P14.md`; правила документации — `docs/CLAUDE.md`; страж — `tests/test_docs.py`.
- Ссылаются на `docs/ARCHITECTURE.md`: все CLAUDE.md, `docs/RECIPES.md`, `.claude/agents/implementer.md`, `.claude/commands/task.md`, `README.md`, `docs/README.md`, `docs/spec/README.md`, `prompts/README.md`, `docs/CHECKLIST.md`.
- На `web/CLAUDE.md` ссылаются комментарии `web/routes/dev.py`, `web/routes/llm.py`.
- `.claude/*` ссылается на русские названия разделов корневого CLAUDE.md («Команды», «Жёсткие правила», «Сквозные инварианты») — после пилота они английские.

## Общие решения
**Размер.** КБ = 1024 байта UTF-8. Бюджеты (цель; при превышении — подробности в `docs/architecture/<topic>.md`, у него лимита размера нет, только строки ≤ 300):

| Файл | Цель КБ | Файл | Цель КБ |
|---|---|---|---|
| `CLAUDE.md` | 5,5 | `core/metrics/` | 2 |
| `core/` | 1,5 | `core/profile/` | 1,5 |
| `core/db/` | 2,5 | `mcp_server/` | 2 |
| `core/db/migrations/` (новый) | 1,2 | `prompts/` | 2 |
| `core/collector/` | 2,8 | `tests/` | 2,8 |
| `core/extraction/` | 2,8 | `docs/` | 1,2 |
| `core/questions/` | 3 | `ops/` | 1 |
| `core/digest/` | 2,5 | `worker/` | 1,2 |
| `core/llm_gateway/` | 3 | `web/` / `web/routes/` (новый) / `web/templates/` (новый) | 2 / 2,2 / 1,2 |

Итого ≈ 44 КБ. Проверка размера на ходу: `wc -c <файл>`; длинные строки: `awk 'length($0)>300' <файл>`.

**Шаблон папочного CLAUDE.md** (английский): `# <folder> — <purpose, one line>`, затем только нужные из: `## Entry points` (имена модулей/функций, без сигнатур и перечней всего), `## Contracts`, `## Invariants`, `## Traps`, `## Tests` (файлы и образцы моков), `## See also` (пути). Корневые правила не повторяются — ссылка «root Hard rules N».

**docs/architecture/** — файлы: `data-flow.md`, `statuses.md`, `worker-tick.md`, `llm-gateway.md`, `prompts.md`, `metrics.md`, `settings.md`, `digests-forecasts-drafts.md`, `telegram.md`, `system-state.md`, `alerts.md`, `admin-security.md`, `migrations.md` + `README.md` (оглавление: ссылка на каждый файл и одна строка о нём). Ссылка на тему — путём в обратных кавычках, без названий разделов.

**Перевод.** Русские строки, которые код или тесты сравнивают буквально (подписи, статусы, ключи, названия страниц), остаются дословно в обратных кавычках; перед удалением/переводом такой строки — `grep` по `web/`, `core/`, `tests/`. Имена из кода сверяются с кодом (grep), не переводятся. Пишется текущее состояние, без истории заданий («в P10…»).

**Что оставить / убрать** — по постановке: оставить жёсткие правила, инварианты, правила коммитов и порядка действий, переходы статусов, ловушки с прошлыми ошибками, бюджет и платные действия, приёмы тестов и моков, списки «не делать»; убрать перечни функций/роутов/шаблонов, очевидное из сигнатур, историю, повторы корневых правил.

**Таблица покрытия.** Подзадача, переписывающая файл, заполняет его таблицу в приложении этого плана (единственная разрешённая правка `docs/tasks/`): для каждой строки — `оставлен → <раздел>` | `перенесён → <путь>, <раздел>` | `убран: <почему>` (перечень функций — «есть в grep <что>»; история; повтор root правила N). Убранное нормативное правило без причины — ошибка подзадачи.

**Переходное состояние.** После каждой подзадачи `tests/test_docs.py` зелёный: подзадача, меняющая то, что проверяет страж, правит тест в том же коммите. Ещё не переписанные русские файлы, ссылающиеся на старые названия разделов корня, допустимы до своей подзадачи.

**Языковая политика** (заменяет жёсткое правило 12): на английском — код, идентификаторы, комментарии, все CLAUDE.md, `.claude/*`, `docs/architecture/*`, `docs/RECIPES.md`; на русском — тексты интерфейса, `prompts/*.md` (кроме `prompts/CLAUDE.md`), `README.md`, `docs/README.md`, `docs/CHECKLIST.md`, `docs/DEPLOY.md`, `docs/spec/`, `docs/requests/`, планы `docs/tasks/`, сообщения коммитов.

## Допущения
- Пилот начинается с механического разрезания `docs/ARCHITECTURE.md` (1.1, без перевода, скриптом): иначе переписанные корень, metrics и llm_gateway пришлось бы сначала нацелить на старый файл, а потом править второй раз. Темы `metrics.md` и `llm-gateway.md` переводятся в пилоте вместе с папочным файлом — так видно, куда уходят подробности.
- Остальные темы архитектуры переводятся в паре с папочным файлом той же темы (migrations ↔ core/db, telegram ↔ collector, prompts ↔ prompts, admin-security ↔ web); без пары — 3 отдельные подзадачи (2.7, 3.4, 3.5).
- «Не трогать README/CHECKLIST» и «обновить все ссылки» совмещаются так: в `README.md`, `docs/README.md`, `docs/spec/README.md`, `prompts/README.md`, `docs/CHECKLIST.md` меняется только путь `docs/ARCHITECTURE.md` (и имя раздела рядом) на `docs/architecture/…`; остальной текст не трогается.
- Комментарии в `web/routes/dev.py`, `web/routes/llm.py` со ссылкой на `web/CLAUDE.md` правятся на новый файл, если правило переехало (поведение кода не меняется).
- `docs/README.md` остаётся русским (оглавление для автора), но входит в проверку путей, как сейчас.
- Проверка «английские заголовки» = в строках `#`/`##`/`###` CLAUDE.md, `docs/architecture/*.md`, `docs/RECIPES.md` нет кириллицы.

## Чего не делать
- Менять поведение кода, `prompts/*.md` (кроме `prompts/CLAUDE.md`), тексты интерфейса, содержимое CHECKLIST/DEPLOY/README (кроме путей).
- Переводить `docs/spec/`, `docs/requests/`, `docs/tasks/STATUS.md`.
- Терять нормативное правило без строки «убран: почему» в таблице.
- Читать `web/static/*.min.js`; читать целиком файлы > 400 строк.

## Пункт 1. Пилот: разрезание архитектуры, корень, metrics, llm_gateway
Результат: `docs/architecture/` вместо `docs/ARCHITECTURE.md`; корневой, `core/metrics/` и `core/llm_gateway/` CLAUDE.md на английском в бюджете; темы metrics и llm-gateway переведены; таблицы покрытия заполнены. | Проверка пункта: автор читает 4 файла и 3 таблицы покрытия — **СТОП** до его решения.
- [x] 1.1 Разрезать `docs/ARCHITECTURE.md`
  Файлы: `docs/architecture/*.md` (новые), `docs/ARCHITECTURE.md` (удалить), все файлы из «Контекста» со ссылкой, `tests/test_docs.py`, `docs/CLAUDE.md` (только пути). | Что сделать: одноразовым Python-скриптом в контейнере `dev` (скрипт не коммитить) разрезать по `^## ` в 13 файлов «Общих решений» дословно (заголовок `## X` → `# X`); вступление файла → `docs/architecture/README.md` + английское оглавление. Заменить ссылки вида `` `docs/ARCHITECTURE.md`, «<раздел>» `` на путь файла темы (тоже скриптом, затем `grep -rn ARCHITECTURE` = пусто, кроме `docs/tasks/`). Тест: `checked_documents` включает `docs/architecture/*.md`; таблица миграций читается из `docs/architecture/migrations.md` (строки `| `), проверка «`0001` → `NNNN`» сохраняется; тест разделов корня заменить на «README.md оглавления ссылается на каждый файл `docs/architecture/` и каждая ссылка существует».
  Образец: `test_every_test_file_is_in_the_module_table` | Рецепт: нет
  Читать: `tests/test_docs.py`, `docs/CLAUDE.md`; `docs/ARCHITECTURE.md` не читать целиком — только `grep -n "^## "` и первые 8 строк
  Готово, когда: `pytest -q tests/test_docs.py` и линтер зелёные; `git diff --stat` — содержимое разделов перенесено без изменений (сумма байт ≈ исходной) | Документация: это она
- [x] 1.2 Корневой CLAUDE.md
  Файлы: `CLAUDE.md`, `.claude/agents/implementer.md`, `.claude/commands/task.md`, `.claude/commands/auto.md` (названия разделов корня), таблица «CLAUDE.md (root)» в приложении. | Что сделать: структура — What it is (≤3 строк), Simplicity, Stack (кратко), Map (папка → одна строка, `docs/architecture/README.md`, `docs/RECIPES.md`), Commands (dev-контейнер из P13), Hard rules (12 → языковая политика из «Общих решений»), Cross-cutting invariants, Workflow (сюда — «Спецификации», «Экономия контекста» в 2–3 строки), Done when, Glossary (английский термин → русское слово интерфейса; названия страниц сверить с навигацией `web/templates/base.html`). «Где что читать» убрать. ≤ 5,5 КБ.
  Образец: нет | Рецепт: нет
  Читать: `CLAUDE.md`, `.claude/agents/*.md`, `.claude/commands/*.md`, `web/templates/base.html` (навигация)
  Готово, когда: `wc -c CLAUDE.md` ≤ 5632; нет строк > 300; test_docs и линтер зелёные; таблица заполнена | Документация: это она
- [x] 1.3 `core/metrics/CLAUDE.md` + `docs/architecture/metrics.md`
  Файлы: оба + таблицы в приложении. | Что сделать: перевести и сжать тему (общая модель версий, `applies_to`, пересчёт); папочный файл — по шаблону, ≤ 2 КБ; подробности, не нужные при правке кода, — в тему.
  Образец: нет | Рецепт: нет
  Читать: оба файла; `core/metrics/*.py` — только `grep -n "^def \|^class \|^[A-Z_]* ="` для сверки имён
  Готово, когда: размеры в бюджете, строки ≤ 300, test_docs зелёный, таблицы заполнены | Документация: это она
- [x] 1.4 `core/llm_gateway/CLAUDE.md` + `docs/architecture/llm-gateway.md`
  Файлы: оба + таблицы в приложении. | Что сделать: как 1.3; бюджет 3 КБ. Обязательно сохранить: реакции на исключения по вызывающим (таблица — в теме), `max_tokens`/`purpose`, бюджет и допустимый перерасход, режим размышления только у `deepseek`, инварианты `registry.py`.
  Образец: 1.3 | Рецепт: нет
  Читать: оба файла; `core/llm_gateway/*.py` — grep имён
  Готово, когда: как 1.3 | Документация: это она
- [x] 1.5 **СТОП**: автор проверяет пилот (размер, полноту, стиль); правки стиля переносятся в «Общие решения» до запуска пункта 2. — выполнено: пилот принят как есть; полный перечень языковой политики — в `docs/CLAUDE.md` (3.3).

## Пункт 2. Папки core
Результат: все `core/**/CLAUDE.md` и связанные темы на английском в бюджете. | Проверка пункта: test_docs, все тесты, линтер.
- [ ] 2.1 `core/CLAUDE.md` + `core/profile/CLAUDE.md` (1,5 + 1,5 КБ). Читать: оба; grep имён `core/*.py`, `core/profile/*.py`.
- [ ] 2.2 `core/db/CLAUDE.md` + новый `core/db/migrations/CLAUDE.md` + `docs/architecture/migrations.md`. Миграции вручную, нумерация, `downgrade`, тесты миграций, фраза `Latest migration: \`<имя>\`` — в новом файле; список `uq_*`-индексов идемпотентности — сжать до правила + имена в теме migrations или data-flow. Тест: `test_last_migration_is_named_in_db_claude_md` читает `core/db/migrations/CLAUDE.md` и английскую фразу; таблица миграций в теме с английским заголовком. Строка рецепта 1 в `docs/RECIPES.md` — новый путь. Читать: `core/db/CLAUDE.md`, `docs/architecture/migrations.md`, `tests/test_docs.py`, `ls core/db/migrations/versions`.
- [ ] 2.3 `core/collector/CLAUDE.md` + `docs/architecture/telegram.md` (2,8 КБ). Сохранить: только чтение, FloodWait, исключения входа, шифрование секретов. Читать: оба; grep имён `core/collector/*.py`, `core/telegram_setup.py`.
- [ ] 2.4 `core/extraction/CLAUDE.md` (2,8 КБ). Сохранить: prefilter → сборка → извлечение → цитаты, хеш промпта и модель, сверка ссылок ответа со входом. Читать: файл; grep имён `core/extraction/*.py`.
- [ ] 2.5 `core/questions/CLAUDE.md` (3 КБ; сейчас 29 КБ — модель вопросов и привязки перенести в `docs/architecture/digests-forecasts-drafts.md` новым разделом на английском). Читать: файл; grep имён `core/questions/*.py`.
- [ ] 2.6 `core/digest/CLAUDE.md` (2,5 КБ; модель сюжетов и расписания — в тему digests-forecasts-drafts, английский раздел). Читать: файл; grep имён `core/digest/*.py`.
- [ ] 2.7 `docs/architecture/digests-forecasts-drafts.md`: перевести и сжать русскую часть, слить с английскими разделами из 2.5/2.6 без повторов. Читать: файл целиком по частям (`grep -n "^## \|^### "`), grep имён `core/drafts.py`, `core/forecasts.py`, `core/profile/`.
  Для всех 2.x: Образец — 1.3; Рецепт — нет; Готово, когда — размер в бюджете, строки ≤ 300, test_docs зелёный, таблицы приложения заполнены.

## Пункт 3. web, mcp, prompts, tests, ops, worker, docs, остальная архитектура, RECIPES
Результат: вся документация для агентов на английском. | Проверка пункта: test_docs, все тесты, линтер; `grep -rln "[А-Яа-я]" --include=CLAUDE.md .` пуст, кроме дословных строк в обратных кавычках.
- [ ] 3.1 `web/CLAUDE.md` → `web/CLAUDE.md` (2) + новые `web/routes/CLAUDE.md` (2,2: правила роутов, частичные ответы HTMX, проверка Origin, приём платного действия: оценка цены до нажатия, тест отказа бюджета) + `web/templates/CLAUDE.md` (1,2: части `_*.html`, макросы `_ui.html`, `static/*.min.js` не читать) + `docs/architecture/admin-security.md`. Комментарии `web/routes/dev.py`, `web/routes/llm.py` — путь к новому файлу. Читать: `web/CLAUDE.md`, тема; grep `^def \|@router` в `web/routes/*.py`, `grep -n "macro" web/templates/_ui.html`.
- [ ] 3.2 `mcp_server/CLAUDE.md` (2) + `prompts/CLAUDE.md` (2) + `docs/architecture/prompts.md`. Файлы промптов не трогать. Читать: три файла; `ls prompts`, grep имён `mcp_server/*.py`, `core/prompts.py`.
- [ ] 3.3 `tests/CLAUDE.md` (2,8; таблица «модуль → тесты» с английской шапкой, образцы моков сохранить) + `ops/CLAUDE.md` (1) + `docs/CLAUDE.md` (1,2: полный перечень языковой политики из «Общих решений» (корень правило 12 — кратко, ссылкой сюда; бюджет файла можно до 1,6 КБ), страж test_docs без «пересборки образа» — dev-контейнер). Читать: три файла, `tests/test_docs.py`.
- [ ] 3.4 `worker/CLAUDE.md` (1,2) + темы `data-flow.md`, `statuses.md`, `worker-tick.md` (переходы статусов — дословно по смыслу, таблицей). Читать: четыре файла; grep `_step` в `worker/main.py`, статусы в `core/db/models.py` (grep `STATUSES`).
- [ ] 3.5 Темы `settings.md` (таблица ключей: ключ, умолчание, кто читает/пишет — ключи дословно), `system-state.md`, `alerts.md`. Читать: три файла; grep `get_setting(` по `core/ web/ worker/` для сверки ключей.
- [ ] 3.6 `docs/RECIPES.md` на английский — те же 12 чек-листов, все пункты, ссылки на темы `docs/architecture/`. Проверить, что `.claude/*`, `docs/CLAUDE.md` ссылаются на актуальные пути и названия. Читать: `docs/RECIPES.md`, `docs/architecture/README.md`.
  Для всех 3.x: Образец — 1.3; Готово, когда — как в пункте 2.

## Пункт 4. Страж и сверка покрытия
Результат: размеры и язык закреплены тестами; таблицы покрытия сверены. | Проверка пункта: «Готово, когда (весь план)».
- [ ] 4.1 `tests/test_docs.py`: каждый CLAUDE.md ≤ 6144 байт; все вместе ≤ 46080; строки ≤ 300 символов в CLAUDE.md и `docs/architecture/*.md`; в заголовках CLAUDE.md, `docs/architecture/*.md`, `docs/RECIPES.md` нет кириллицы; `checked_documents` включает новые файлы. Не проходит — сократить самые большие файлы (перенос в темы), не ослабляя тест. Образец: `test_every_test_file_is_in_the_module_table`.
- [ ] 4.2 Сверка таблиц покрытия: для каждой строки «оставлен/перенесён» найти правило в целевом файле (grep ключевых имён); «убран» — причина есть и правило не нормативное либо повторяет корень. Пропущенное — вернуть в нужный файл. Собрать таблицу «файл — байт до → после, итого» (до — из `git show main:<путь> | wc -c`) в раздел «Отчёт».

## Готово, когда (весь план)
`docker compose exec -T dev pytest -q -n auto` и линтер зелёные (корневой CLAUDE.md, Commands); `docs/ARCHITECTURE.md` нет, ссылок на него нет (кроме `docs/tasks/`, `docs/requests/`); все CLAUDE.md ≤ 45 КБ вместе; таблицы покрытия заполнены и сверены; в «Отчёте» таблица байтов.

## Отчёт

## Приложение: таблицы покрытия
Строка = старый раздел. «Решение» заполняет подзадача (формат — «Общие решения»).

| Файл (байт до) | Старый раздел | Решение |
|---|---|---|
| `CLAUDE.md` (18951) | 13 разделов | развёрнута ниже (→ 5624) |
| `core/metrics/` (8740) | Шапка; Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 1815) |
| `core/llm_gateway/` (14658) | Точки входа; Инварианты; Инварианты registry.py; Допустимый перерасход; Ловушки; Как проверить; Связи | развёрнута ниже (→ 2943) |
| `core/` (5208) | Модули; Инварианты; Ловушки | |
| `core/profile/` (6916) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | |
| `core/db/` (15731) | Точки входа; Инварианты; Идемпотентность держится на индексах; Ловушки; Как проверить; Связи | |
| `core/collector/` (21895) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | |
| `core/extraction/` (19542) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | |
| `core/questions/` (29181) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | |
| `core/digest/` (16924) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | |
| `web/` (32934) | Точки входа; Инварианты; Интерфейс; Ловушки; Как проверить; Связи | |
| `mcp_server/` (9862) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | |
| `prompts/` (17518) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | |
| `tests/` (7516) | Точки входа (фикстуры, таблица модуль → тесты); Инварианты (образцы моков); Ловушки; Как проверить; Связи | |
| `ops/` (2924) | Точки входа; Инварианты; Ловушки; Как проверить | |
| `worker/` (3019) | Инварианты; Ловушки; Как проверить | |
| `docs/` (3923) | Точки входа; Инварианты; Ловушки; Как проверить | |
| `docs/ARCHITECTURE.md` (127780) | 13 разделов → 13 файлов `docs/architecture/` (1.1) | развёрнута ниже |
| `docs/RECIPES.md` (10197) | Рецепты 1–12 | |

Подзадача разворачивает строку своего файла в отдельную таблицу (раздел → решение; для крупных разделов — по пункту), заменяя эту строку.

### `CLAUDE.md` (18951 → 5624)
| Старый раздел / пункт | Решение |
|---|---|
| Что это | оставлен → What it is (2 строки); строка «интерфейс, промпты, документация — на русском» → Hard rules 12 |
| Главный принцип — простота | оставлен → Simplicity |
| Стек | оставлен → Stack; убраны: «psycopg 3, pydantic-settings, httpx, pytest, ruff» — есть в `constraints.txt`/Commands; Windows/Docker Desktop, путь репозитория — есть в `README.md`; ввод секретов в `/dev`, `/llm` и разовый импорт из `.env`/`secrets/` — есть в `docs/architecture/telegram.md`; «провайдеры и модели — данные в базе (`/llm`)» — есть в `core/llm_gateway/CLAUDE.md` |
| Структура | оставлен → Map (папка → короткая метка); перечень файлов `core/*.py` и `web/` — убран: есть в `core/CLAUDE.md`, `web/CLAUDE.md`, grep; строка корневых файлов — убран: видно `ls` |
| Где что читать | убран как раздел: «CLAUDE.md папки подгружается сам» — поведение Claude Code, повтор `.claude/agents/implementer.md`; темы → Map (`docs/architecture/README.md`, читать только нужные); RECIPES → Map; requests/tasks/spec → Map, Workflow 1; CHECKLIST/DEPLOY — для людей, есть в `docs/CLAUDE.md` |
| Экономия контекста | перенесён → Workflow 4 (`*.min.js`, >400 строк → grep, `git log -- docs/tasks`); список больших файлов — убран: правило «>400 строк» общее, размер видно `wc -l` |
| Команды: dev-контейнер, тесты, линтер | оставлен → Commands |
| Команды: `ruff format` пишет на хост | оставлен → Commands (fix: `ruff format` в `dev`); «пишет на хост» убран: следствие монтирования `/app` (Commands, первая строка) |
| Команды: пересборка, остановка без `-v` | оставлен → Commands; команда логов убрана: стандартная `docker compose logs` |
| Команды: запрос к базе | оставлен → Commands (сжато до `SessionLocal` через `exec -T web python -c`) |
| Команды: `MSYS_NO_PATHCONV=1` | оставлен → Commands |
| Команды: миграции при старте `web`, вручную | оставлен → Commands; «новую миграцию пишут вручную» — есть в `core/db/CLAUDE.md` |
| Команды: uid 1000, `mcp_reader` | убран: есть в `docs/DEPLOY.md` («Пользователь `deploy` с uid 1000») и `mcp_server/CLAUDE.md` |
| Жёсткое правило 1 (LLM через шлюз, размышление только `deepseek`) | оставлен → Hard rules 1 |
| Жёсткое правило 2 (секреты, переменные окружения) | оставлен → Hard rules 2; перечень секретов Telegram (api_hash, сессия, токены) — есть в `docs/architecture/telegram.md` |
| Жёсткое правило 3 (схема — миграцией) | оставлен → Hard rules 3 |
| Жёсткое правило 4 (зависимости) | оставлен → Hard rules 4 |
| Жёсткое правило 5 (Telegram только чтение, исключение — вход) | оставлен → Hard rules 5 |
| Жёсткое правило 6 (идемпотентность) | оставлен → Hard rules 6 |
| Жёсткое правило 7 (хеш промпта и модель, версии не удаляются) | оставлен → Hard rules 7 |
| Жёсткое правило 8 (без планировщиков) | оставлен → Hard rules 8 |
| Жёсткое правило 9 (127.0.0.1, Origin, Host) | оставлен → Hard rules 9; список разрешённых `Origin` — есть в `web/security.py` (`LOCAL_ORIGINS`) и `docs/architecture/admin-security.md` |
| Жёсткое правило 10 (будущие этапы) | оставлен → Hard rules 10 |
| Жёсткое правило 11 (тесты, моки) | оставлен → Hard rules 11 |
| Жёсткое правило 12 (язык) | заменён языковой политикой «Общих решений» → Hard rules 12 (+ дословные русские строки в обратных кавычках) |
| Жёсткое правило 13 (UTC / Asia/Tbilisi) | оставлен → Hard rules 13 |
| Инвариант: LLM до своих изменений, `llm_usage`, rollback | оставлен → Cross-cutting invariants 1 |
| Инвариант: кто коммитит | оставлен → Cross-cutting invariants 2 |
| Инвариант: JSONB присваиванием | оставлен → Cross-cutting invariants 3 |
| Инвариант: ответ модели — данные, сверка ссылок | оставлен → Cross-cutting invariants 4 |
| Инвариант: секрет не в исключениях, имя класса | оставлен → Cross-cutting invariants 5 |
| Инвариант: шаг воркера не бросает, платный вызов не повторяется | оставлен → Cross-cutting invariants 6 |
| Инвариант: платное действие — оценка цены, тест отказа бюджета | оставлен → Cross-cutting invariants 7 |
| Инварианты: вводная «действуют в любом модуле» | убран: следует из названия раздела |
| Спецификации | перенесён → Workflow 1 (постановка, spec, темы; противоречие → стоп) и Workflow 3 (документация в той же подзадаче) |
| Рабочий цикл 1–3 | оставлен → Workflow 1–2 |
| Рабочий цикл 4 (тесты по ходу, в конце все) | оставлен → Commands (тесты модуля), Done when (весь набор); «пересборка по ходу» убрана: dev-контейнер без пересборки |
| Рабочий цикл 5 (перечитать diff) | перенесён → Done when |
| Готово, когда | оставлен → Done when |
| Словарь | оставлен → Glossary (страницы — по `MENU` в `web/templating.py`: путь → название; термины без своей страницы — отдельной строкой) |

### `core/metrics/` (8740 → 1815)
| Старый раздел / пункт | Решение |
|---|---|
| Шапка, вводная строка | оставлен → заголовок и строка-ссылка на тему |
| Точки входа: перечни функций `store.py`, `types.py`, `only.py`, `runs.py`, `aggregate.py` | оставлен → Entry points (модуль → назначение); перечни функций убраны: есть в grep `^def` |
| Точки входа: кто зовёт (`web/routes/metrics.py`, `core/extraction/run.py`, `worker/main.py`) | перенесён → тема, Where values come from, Backfill runs; остальное — есть в grep имени |
| Точки входа: `aggregate_rows`/`aggregate_months` в `mcp_server/queries.py`, `core/profile/stats.py` | оставлен → Invariants 6 (общий контракт ключей); перенесён → тема, Aggregates |
| Инв.: метрика — строка, не код; менять только через `update_metric` | оставлен → Invariants 1; «строка, не код» — повтор root Simplicity |
| Инв.: `update_metric`, версия, `history`, что не меняет версию, `code` | оставлен → Invariants 1 (кратко); перенесён → тема, Versions; «старые не удаляются» — повтор root Hard rules 7 |
| Инв.: `history` новым списком, текущей версии в нём нет | перенесён → тема, Versions; JSONB присваиванием — повтор root Cross-cutting invariants 3 |
| Инв.: длины `METRIC_NAME_MAX`, `METRIC_INSTRUCTION_MAX` | перенесён → тема (вводная, уже была) |
| Инв.: перепроверка `params`; только `flush` | оставлен → Invariants 1; перенесён → тема, Versions; `flush` — повтор root Cross-cutting invariants 2 |
| Инв.: значение не пустое, «нет значения» = нет ключа | оставлен → Invariants 2; подробности → тема, Versions |
| Инв.: `applies` — один ключ, обе роли, сломанная область = `False` | оставлен → Invariants 3; перенесён → тема, Scope |
| Инв.: `save_values` upsert, отбрасывание с предупреждением | оставлен → Invariants 4; перенесён → тема, Versions |
| Инв.: курсор `runs.py`, порядок, пост не более раза, коммит в `on_result`/`on_reject` | оставлен → Invariants 5; перенесён → тема, Backfill runs; «миграция `0013`» убрана: история, схема — в моделях |
| Инв.: `_runnable`, `stopped` при смене версии, `session.refresh`, `runs_stop` | оставлен → Traps 5; перенесён → тема, Backfill runs |
| Инв.: LLM-вызов до записи | убран: повтор root Cross-cutting invariants 1 |
| Инв.: агрегаты — текущая версия, UTC, `text`, неверная форма, `LIST_TOP` | перенесён → тема, Aggregates |
| Ловушка: `LLMBadResponse` — повтор, пропуск пачки; прочие `LLMError` | оставлен → Traps 1; полностью → тема, Backfill runs |
| Ловушка: `build_user` в формате извлечения | перенесён → тема, Where values come from |
| Ловушка: `build_prefix` в `only.py` ≠ извлечения | оставлен → Traps 2 |
| Ловушка: пробный прогон `daily`, пересчёт `backfill` | перенесён → тема, Where values come from |
| Ловушка: `done` vs `values_saved`; `total` — снимок | оставлен → Traps 3 (`done`); `total` → тема, Backfill runs |
| Ловушка: `channel_charts` любого статуса | оставлен → Traps 4 |
| Ловушка: смена версии — заявку заново (`count_pending`, `_remaining_posts`) | оставлен → Traps 5; имена → тема, Backfill runs |
| Как проверить: файлы тестов, `test_metric_runs.py` большой | оставлен → Tests; «LLM — только подставной `llm`» убран: повтор root Hard rules 11, образец — `tests/CLAUDE.md` |
| Связи | оставлен → See also (`core/llm_gateway/`, `core/extraction/`, `core/db/`); `core/prompts.py` `metric_only`, `web/routes/metrics.py` → тема; ссылки на темы — в вводной строке и теме |

### `core/llm_gateway/` (14658 → 2943)
| Старый раздел / пункт | Решение |
|---|---|
| Шапка | оставлен → заголовок; строка-ссылка на тему |
| Точки входа: `client.py` (`call_llm`, `get_client`, кеш `_clients`, `parse_usage`, `_strip_fence`) | оставлен → Entry points (имена); кеш клиентов, `max_retries=0` → тема, Model choice; `parse_usage`, `_strip_fence` → тема, `call_llm`; сигнатура — есть в теме и grep |
| Точки входа: `errors.py`, `pricing.py`, `split.py` | оставлен → Entry points; реакции → тема, Exceptions |
| Точки входа: `stats.py` (перечень функций, `model_id`, `routed_model_id`) | оставлен → Entry points (`estimate_cost`); перенесён → тема, Cost estimate and statistics; перечень — есть в grep `^def` |
| Точки входа: `registry.py` (перечень чтения/изменения, `LLMSetupError` vs `LLMError`) | оставлен → Entry points; перенесён → тема, Registry; перечень функций убран: есть в grep `^def` |
| Точки входа: `purposes.py`, порядок импортов `registry`/`stats` | оставлен → Entry points, Traps 4; перенесён → тема, Purposes |
| Точки входа: `ping.py` (`--model`, код 1, печать, не запускать автоматически) | оставлен → Entry points (ручной платный, не автоматически); подробности → тема, Trial runs and model comparison |
| Инв.: `openai` только в `client.py` | оставлен → Invariants 1; «зовут `call_llm`» — повтор root Hard rules 1 |
| Инв.: шлюз пишет `llm_usage` и коммитит, LLM до своих изменений | перенесён → тема, Recording and commit; повтор root Cross-cutting invariants 1 |
| Инв.: размышление у `deepseek`, `extra_body` всегда, у `openai_compat` нет | оставлен → Invariants 1; перенесён → тема, Model choice |
| Инв.: модель по маршруту, выключенная — `LLMError`, без переключения; цены/пик/`json_mode` у модели; бюджет общий | оставлен → Invariants 2 (кратко); перенесён → тема, Model choice |
| Инв.: порядок в `call_llm`; с `client=` ключ не читается | оставлен → Invariants 2; `client=` → тема, `call_llm` |
| Инв.: JSON-режим, `response_format`, обёртка, `LLMResult.text` | перенесён → тема, `call_llm` |
| Инв.: кеш входа в `parse_usage` | перенесён → тема, `call_llm` |
| Инв.: тексты `LLMAuthError`/`LLMRejected` с именем провайдера | перенесён → тема, `call_llm` (дословно) |
| Инв.: повторы `RETRYABLE`, `RETRY_PAUSES`, 4xx/401/403 | оставлен → Invariants 5; подробности → тема, `call_llm` |
| Инв.: повторы не пишут строк, пауза блокирующая | оставлен → Invariants 5; перенесён → тема, `call_llm` |
| Инв.: платный негодный ответ записывается, шлюз не повторяет | оставлен → Invariants 4; перенесён → тема, Recording and commit |
| Инв.: `max_tokens` всегда, порядок выбора, `finish_reason == "length"`, новый `purpose` → 8000 | оставлен → Invariants 3, 4; перенесён → тема, Output limit |
| Инв.: бюджет до вызова и раньше пика, ничего не пишется | оставлен → Invariants 2; перенесён → тема, Budget |
| Registry: только `flush` | оставлен → Invariants 7 |
| Registry: ключ только шифротекстом, не в `LLMSetupError` и адресе | оставлен → Invariants 7; перенесён → тема, Registry |
| Registry: смена `base_url` стирает ключ; `kind` неизменен | оставлен → Invariants 7 |
| Registry: запасной `DEEPSEEK_API_KEY`, нечитаемый шифротекст → `None` | оставлен → Traps 3; нечитаемый → тема, Model choice |
| Registry: модель из `llm_routes` нельзя выключить/удалить; провайдер с моделями, модель с историей | оставлен → Invariants 8 (модель маршрута); полностью → тема, Registry |
| Registry: `updated_at` по часам Python | оставлен → Invariants 8; перенесён → тема, Registry |
| Registry: `resolve_model` не переключается | оставлен → Invariants 2 («no fallback model»); перенесён → тема, Model choice |
| Допустимый перерасход: неатомарность, без замка | оставлен → Invariants 6; перенесён → тема, Acceptable overspend |
| Допустимый перерасход: граница | оставлен → Invariants 6; перенесён → тема, Acceptable overspend |
| Допустимый перерасход: сбои с `cost 0` | перенесён → тема, Acceptable overspend |
| Допустимый перерасход: страховка в кабинете провайдера | оставлен → Invariants 6; перенесён → тема, Acceptable overspend |
| Ловушка: слово «JSON» в промпте; `USER_INSTRUCTION` | оставлен → Traps 1; тема, `call_llm`; список текущих инструкций убран: есть в `prompts/CLAUDE.md` и grep |
| Ловушка: `LLMAuthError` без текста API | оставлен → Traps 2; перенесён → тема, Recording and commit |
| Ловушка: `input_tokens` без кеша, токены размышления не в цене | перенесён → тема, `call_llm` |
| Ловушка: нет ключа — `LLMError`; ключ читается при создании клиента; смена ключа → новый клиент; патч `_clients`/`get_settings` | оставлен → Invariants 2 (нет ключа), Tests (патч); перенесён → тема, Model choice |
| Ловушка: `DEFAULT_MODEL`, `BASE_URL`, `_DEFAULT_PRICES` удалены, сид — в 0016 | перенесён → тема, Model choice (текущее: сид только в `0016_llm_models.py`); имена удалённых констант убраны: история |
| Ловушка: `split_on_reject` — удачная часть в `on_result`, остальное наружу | перенесён → тема, Exceptions (`split_on_reject`); вызывающие уже описаны в `core/extraction/`, `core/metrics/` |
| Ловушка: `*_trial` по `base_purpose`; `FALLBACK_COST_*`; тест кладёт `model_id` | оставлен → Traps 5; перенесён → тема, Purposes, Cost estimate and statistics |
| Как проверить: файлы тестов, команды | оставлен → Tests (`tests/test_llm_*.py`); команды — повтор root Commands |
| Как проверить: `FakeClient`, `make_response`, `now=`, `sleep=`; хелперы `test_llm_registry.py`; сидовая модель | оставлен → Tests |
| Как проверить: без `client` — патч `openai.OpenAI` (`fake_openai`) | оставлен → Tests |
| Как проверить: `ping` только с фейковым `client` | оставлен → Entry points (`ping.py`) |
| Связи: тема | оставлен → строка-ссылка на тему |
| Связи: ключи `monthly_limit_usd`, `reserve_usd`; `peak_hours_utc`/`llm_prices` не читаются; `llm_routes` | оставлен → See also (`core/db/settings.py`); перенесён → тема, Budget, Model choice; кто пишет (`web/routes/settings.py`) → тема, Budget |
| Связи: вызывающие | перенесён → тема, Purposes (таблица «Caller») |

### `docs/ARCHITECTURE.md` (127780)
1.1 — разрезание дословно (`## X` → `# X`, −1 байт на файл); столбец «Перевод» заполняет подзадача, переводящая тему.

| Старый раздел (байт) | 1.1 | Перевод |
|---|---|---|
| Вступление (947) | перенесён → `docs/architecture/README.md`; заголовок английский, строка с `grep … docs/ARCHITECTURE.md` → «оглавление ниже», + `## Contents` | |
| Поток данных (7747) | перенесён → `docs/architecture/data-flow.md` | |
| Статусы каналов и постов (6580) | перенесён → `docs/architecture/statuses.md` | |
| Тик воркера (9080) | перенесён → `docs/architecture/worker-tick.md` | |
| Шлюз LLM (17321) | перенесён → `docs/architecture/llm-gateway.md` | 1.4: переведён целиком (→ 17291), разбит на Model choice, Trial runs and model comparison, `call_llm`, Output limit, Budget, Acceptable overspend, Recording and commit, Purposes, Exceptions (+ Reactions by caller), Registry, Cost estimate and statistics; таблица исключений разделена на «исключение → когда → `llm_usage`» и «исключение × вызывающий → реакция» (строки ≤ 300); «больше не читает» → «ключи остаются в `settings`, шлюз их не читает»; «`BASE_PURPOSE` и `fallback_cost` не менялись» → текущее состояние (нет записи, `FALLBACK_COST_EXTRACTION`); «см. «Тик воркера»» → `docs/architecture/worker-tick.md`; добавлены подробности из `core/llm_gateway/` (см. его таблицу); в `docs/CHECKLIST.md` имя раздела рядом с путём «Допустимый перерасход» → «Acceptable overspend» |
| Промпты и снимки (4443) | перенесён → `docs/architecture/prompts.md` | |
| Метрики и версии (5854) | перенесён → `docs/architecture/metrics.md` | 1.3: переведён целиком (→ 6189), разбит на Versions, Scope, Where values come from, Backfill runs, Aggregates; ссылка «раздел «Шлюз LLM»» → `docs/architecture/llm-gateway.md`; добавлены подробности из `core/metrics/` (см. его таблицу) |
| Настройки (таблица settings) (11695) | перенесён → `docs/architecture/settings.md` | |
| Сводки, профиль, прогнозы, черновики (37862) | перенесён → `docs/architecture/digests-forecasts-drafts.md` | |
| Telegram: аккаунты, боты, цели (6631) | перенесён → `docs/architecture/telegram.md` | |
| Состояние системы (5916) | перенесён → `docs/architecture/system-state.md` | |
| Срочные уведомления (2937) | перенесён → `docs/architecture/alerts.md` | |
| Защита админки (1181) | перенесён → `docs/architecture/admin-security.md` | |
| Миграции (9586) | перенесён → `docs/architecture/migrations.md` | |
