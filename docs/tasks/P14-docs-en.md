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
- [x] 2.1 `core/CLAUDE.md` + `core/profile/CLAUDE.md` (1,5 + 1,5 КБ). Читать: оба; grep имён `core/*.py`, `core/profile/*.py`.
- [x] 2.2 `core/db/CLAUDE.md` + новый `core/db/migrations/CLAUDE.md` + `docs/architecture/migrations.md`. Миграции вручную, нумерация, `downgrade`, тесты миграций, фраза `Latest migration: \`<имя>\`` — в новом файле; список `uq_*`-индексов идемпотентности — сжать до правила + имена в теме migrations или data-flow. Тест: `test_last_migration_is_named_in_db_claude_md` читает `core/db/migrations/CLAUDE.md` и английскую фразу; таблица миграций в теме с английским заголовком. Строка рецепта 1 в `docs/RECIPES.md` — новый путь. Читать: `core/db/CLAUDE.md`, `docs/architecture/migrations.md`, `tests/test_docs.py`, `ls core/db/migrations/versions`.
- [x] 2.3 `core/collector/CLAUDE.md` + `docs/architecture/telegram.md` (2,8 КБ). Сохранить: только чтение, FloodWait, исключения входа, шифрование секретов. Читать: оба; grep имён `core/collector/*.py`, `core/telegram_setup.py`.
- [x] 2.4 `core/extraction/CLAUDE.md` (2,8 КБ). Сохранить: prefilter → сборка → извлечение → цитаты, хеш промпта и модель, сверка ссылок ответа со входом. Читать: файл; grep имён `core/extraction/*.py`.
- [x] 2.5 `core/questions/CLAUDE.md` (3 КБ; сейчас 29 КБ — модель вопросов и привязки перенести в `docs/architecture/digests-forecasts-drafts.md` новым разделом на английском). Читать: файл; grep имён `core/questions/*.py`.
- [x] 2.6 `core/digest/CLAUDE.md` (2,5 КБ; модель сюжетов и расписания — в тему digests-forecasts-drafts, английский раздел). Читать: файл; grep имён `core/digest/*.py`.
- [x] 2.7 `docs/architecture/digests-forecasts-drafts.md`: перевести и сжать русскую часть, слить с английскими разделами из 2.5/2.6 без повторов. Читать: файл целиком по частям (`grep -n "^## \|^### "`), grep имён `core/drafts.py`, `core/forecasts.py`, `core/profile/`.
  Для всех 2.x: Образец — 1.3; Рецепт — нет; Готово, когда — размер в бюджете, строки ≤ 300, test_docs зелёный, таблицы приложения заполнены.

## Пункт 3. web, mcp, prompts, tests, ops, worker, docs, остальная архитектура, RECIPES
Результат: вся документация для агентов на английском. | Проверка пункта: test_docs, все тесты, линтер; `grep -rln "[А-Яа-я]" --include=CLAUDE.md .` пуст, кроме дословных строк в обратных кавычках.
- [x] 3.1 `web/CLAUDE.md` → `web/CLAUDE.md` (2) + новые `web/routes/CLAUDE.md` (2,2: правила роутов, частичные ответы HTMX, проверка Origin, приём платного действия: оценка цены до нажатия, тест отказа бюджета) + `web/templates/CLAUDE.md` (1,2: части `_*.html`, макросы `_ui.html`, `static/*.min.js` не читать) + `docs/architecture/admin-security.md`. Комментарии `web/routes/dev.py`, `web/routes/llm.py` — путь к новому файлу. Читать: `web/CLAUDE.md`, тема; grep `^def \|@router` в `web/routes/*.py`, `grep -n "macro" web/templates/_ui.html`.
- [x] 3.2 `mcp_server/CLAUDE.md` (2) + `prompts/CLAUDE.md` (2) + `docs/architecture/prompts.md`. Файлы промптов не трогать. Читать: три файла; `ls prompts`, grep имён `mcp_server/*.py`, `core/prompts.py`.
- [x] 3.3 `tests/CLAUDE.md` (2,8; таблица «модуль → тесты» с английской шапкой, образцы моков сохранить) + `ops/CLAUDE.md` (1) + `docs/CLAUDE.md` (1,2: полный перечень языковой политики из «Общих решений» (корень правило 12 — кратко, ссылкой сюда; бюджет файла можно до 1,6 КБ), страж test_docs без «пересборки образа» — dev-контейнер). Читать: три файла, `tests/test_docs.py`.
- [x] 3.4 `worker/CLAUDE.md` (1,2) + темы `data-flow.md`, `statuses.md`, `worker-tick.md` (переходы статусов — дословно по смыслу, таблицей). Читать: четыре файла; grep `_step` в `worker/main.py`, статусы в `core/db/models.py` (grep `STATUSES`).
- [x] 3.5 Темы `settings.md` (таблица ключей: ключ, умолчание, кто читает/пишет — ключи дословно), `system-state.md`, `alerts.md`. Читать: три файла; grep `get_setting(` по `core/ web/ worker/` для сверки ключей.
- [x] 3.6 `docs/RECIPES.md` на английский — те же 12 чек-листов, все пункты, ссылки на темы `docs/architecture/`. Проверить, что `.claude/*`, `docs/CLAUDE.md` ссылаются на актуальные пути и названия. Читать: `docs/RECIPES.md`, `docs/architecture/README.md`.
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
| `CLAUDE.md` (18951) | 13 разделов | развёрнута ниже (→ 5602) |
| `core/metrics/` (8740) | Шапка; Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 1815) |
| `core/llm_gateway/` (14658) | Точки входа; Инварианты; Инварианты registry.py; Допустимый перерасход; Ловушки; Как проверить; Связи | развёрнута ниже (→ 2943) |
| `core/` (5208) | Модули; Инварианты; Ловушки | развёрнута ниже (→ 1528) |
| `core/profile/` (6916) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 1449) |
| `core/db/` (15731) | Точки входа; Инварианты; Идемпотентность держится на индексах; Ловушки; Как проверить; Связи | развёрнута ниже (→ 2256; + новый `core/db/migrations/` 0 → 1218) |
| `core/collector/` (21895) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 2676) |
| `core/extraction/` (19542) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 2863) |
| `core/questions/` (29181) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 2826) |
| `core/digest/` (16924) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 2262) |
| `web/` (32934) | Точки входа; Инварианты; Интерфейс; Ловушки; Как проверить; Связи | развёрнута ниже (→ 1957; + новые `web/routes/` 0 → 2185, `web/templates/` 0 → 1198) |
| `mcp_server/` (9862) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 1928) |
| `prompts/` (17518) | Точки входа; Инварианты; Ловушки; Как проверить; Связи | развёрнута ниже (→ 1813) |
| `tests/` (7516) | Точки входа (фикстуры, таблица модуль → тесты); Инварианты (образцы моков); Ловушки; Как проверить; Связи | развёрнута ниже (→ 2865) |
| `ops/` (2924) | Точки входа; Инварианты; Ловушки; Как проверить | развёрнута ниже (→ 990) |
| `worker/` (3019) | Инварианты; Ловушки; Как проверить | развёрнута ниже (→ 1218) |
| `docs/` (3923) | Точки входа; Инварианты; Ловушки; Как проверить | развёрнута ниже (→ 1634) |
| `docs/ARCHITECTURE.md` (127780) | 13 разделов → 13 файлов `docs/architecture/` (1.1) | развёрнута ниже |
| `docs/RECIPES.md` (10197) | Вступление; Рецепты 1–12 | развёрнута ниже (→ 7460) |

Подзадача разворачивает строку своего файла в отдельную таблицу (раздел → решение; для крупных разделов — по пункту), заменяя эту строку.

### `CLAUDE.md` (18951 → 5602)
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
| Жёсткое правило 12 (язык) | заменён языковой политикой «Общих решений» → Hard rules 12 (+ дословные русские строки в обратных кавычках); 3.3: перечень человеческих документов → ссылка «full list: `docs/CLAUDE.md`» (полный перечень — там, Language) |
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

### `core/` (5208 → 1528)
| Старый раздел / пункт | Решение |
|---|---|
| Шапка; вводная (у подпапок свои CLAUDE.md, темы, общие правила — корень) | оставлен → заголовок, вводная строка; «общие правила — корень» убран: повтор root Cross-cutting invariants |
| Модули: столбец «Тема `docs/architecture/`» | оставлен → Entry points (таблица модуль → тема, имена файлов тем относительно `docs/architecture/`) |
| Модули: столбец «Тесты» | оставлен → вводная (`tests/test_<module>.py`); точные файлы — есть в `tests/CLAUDE.md` (таблица модуль → тесты) |
| Модули: `config.py` (пустая переменная = не задана, `SecretStr`) | оставлен → Entry points, строка `config.py` |
| Модули: описания `secrets_box`/`secrets_rekey`/`telegram_setup`/`env_import` (Fernet, без сети и Telethon, разовый импорт при старте воркера) | оставлен → Entry points (тема `telegram.md`); описания — есть в `docs/architecture/telegram.md`; «без Telethon» → Invariants 1 |
| Модули: описания `bot.py`, `drafts.py`, `forecasts.py` (рейтинг, навык, калибровка) | оставлен → Entry points (тема); описания — есть в `docs/architecture/digests-forecasts-drafts.md`; «любая ошибка — `BotError`» — есть там же (Bot API) |
| Модули: строка `questions/` | убран: свой `core/questions/CLAUDE.md` (вводная «Subfolders have their own») |
| Модули: `prompts.py`, `topics.py` (`DEFAULT_TOPICS`, `load_topics`, битое значение — умолчание, `topic_codes`) | оставлен → Entry points (тема `prompts.md`); `load_topics`, битое — умолчание — есть в `docs/architecture/settings.md` (ключ `topics`); перечень функций — есть в grep `^def` |
| Модули: `worker_status.py`, `alerts.py` | оставлен → Entry points (темы `system-state.md`, `alerts.md`) |
| Инв.: импорты (`core` не импортирует `web`/`worker`, `mcp_server` лениво, `env_import` — `session_from_file` в функции) | оставлен → Invariants 1 |
| Инв.: `telethon`/`openai`/`cryptography` — только в своих файлах | убран: повтор root Stack (Telethon, Fernet, SDK `openai`) и `core/llm_gateway/CLAUDE.md` Invariants 1 |
| Инв.: коммит — `flush`, коммитит вызывающий; исключения | оставлен → Invariants 2 (исключения); правило `flush` — повтор root Cross-cutting invariants 2 |
| Инв.: тексты исключений для человека — по-русски, без секретов | оставлен → Invariants 3 |
| Ловушка: `drafts.publish` — `publishing` до отправки, единственный коммит, `resolve_publishing`, без повторной отправки | оставлен → Traps 1; подробности — есть в теме digests-forecasts-drafts (порядок коммита `publish`) |
| Ловушка: `bot.py` — токен в URL, только имя класса и `description` | оставлен → Traps 2 |
| Ловушка: статус прогноза считает `forecast_status` | оставлен → Traps 3 |
| Ловушка: `alerts_state` — только после успешной отправки | оставлен → Traps 4 |
| Ловушка: `alerts.py` — новое событие → RECIPES п. 11 | убран: рецепты — в root Map (`docs/RECIPES.md`), п. 11 называется «Срочное уведомление» |
| Ловушка: поле `deepseek` — состояние LLM (имя историческое) | оставлен → Traps 5 |
| Ловушка: новый секрет → `redact` (`_secret_values`, `known_secrets`, `provider_secrets`) | оставлен → Traps 5 (ссылка `docs/RECIPES.md` 8); имена — есть в рецепте 8 и `docs/architecture/system-state.md` |
| Ловушка: `secrets_rekey` — только `_TARGETS` (`tg_accounts`, `tg_bots`), ключи провайдеров вводят заново на `/llm` | оставлен → Traps 6; имена таблиц — есть в grep `_TARGETS` и `docs/architecture/telegram.md` |

### `core/profile/` (6916 → 1449)
| Старый раздел / пункт | Решение |
|---|---|
| Шапка, вводная (ссылки на темы) | оставлен → заголовок, строка-ссылка на тему; ссылка на `llm-gateway.md` убрана: реакции на исключения шагов — в Invariants 3 |
| Точки входа: `quick.py` (`quick_analysis_step` первый в `LLM_STEPS`, до 5 каналов; `analyze_quick`, `clean_suggestion`) | оставлен → Entry points (шаг, порядок); «до 5 каналов» (`max_channels`) → тема, Channel profile details; `analyze_quick`, `clean_suggestion` — есть в grep `^def` |
| Точки входа: `profile.py` (`profile_step` последний; `build_profile` из `profile_rebuild` и пробного прогона, `store=False`, `purpose="profile_trial"`; перечень функций) | оставлен → Entry points; `purpose="profile_trial"`, `web/routes/prompts.py` → тема; перечень — есть в grep `^def` |
| Точки входа: `stats.py` (`channel_stats`, без LLM) | оставлен → Entry points |
| Инв.: выборка в `quick["sample"]` пишет сборщик; посты не хранятся | перенесён → тема, Channel profile details |
| Инв.: пустой `suggestion` (NULL или JSON `null`); «Повторить анализ» обнуляет | оставлен → Traps 2 (`channel_quick_retry`) |
| Инв.: ответ — подсказка: роль из `settings.roles`, темы из `load_topics` (≤ 5, параметром), примеры из выборки; остальное отбрасывается | оставлен → Invariants 1; регистр роли, канон. форма, `MAX_TOPICS`, параметр → тема, Channel profile details |
| Инв.: без данных вызова нет, результат пишется | оставлен → Invariants 2 |
| Инв.: `MAX_ATTEMPTS`, `LLMRejected` → `error`, только по кнопке; прочие ошибки кончают шаг; коммит по каналу | оставлен → Invariants 3 |
| Инв.: LLM до изменений; новый `dict` в JSONB | убран: повтор root Cross-cutting invariants 1 и 3 |
| Инв.: при `role_main` — вердикт `CHANNEL_VERDICTS` и текст, иначе повтор | оставлен → Invariants 4 |
| Инв.: `channel_stats` — `is_current`, JSON-совместимый словарь | оставлен → Invariants 5 |
| Инв.: агрегаты метрик через `aggregate_rows`, активные, текущая версия | перенесён → тема, Channel profile details |
| Ловушка: профиль один раз, пересчёт вручную; `active` с `new` пропускается | оставлен → Traps 1 |
| Ловушка: канал без проанализированных постов — профиль со статистикой, `answer = None` | оставлен → Invariants 2 (stats-only profile); `answer = None` → тема |
| Ловушка: ошибка модели — статистика заново, `sample_ids = []`, затраты только в `llm_usage` | перенесён → тема, Channel profile details |
| Ловушка: `posts_per_day`, доли от всех постов с `skipped`, старые профили без ключей, «—» в `_profile.html` | перенесён → тема, Channel profile details |
| Ловушка: реклама в `_ad_posts` (префильтр или «реклам» в `skip_reason`) | перенесён → тема, Channel profile details (`реклама`, `реклам` дословно) |
| Ловушка: `_clip` дублируется | оставлен → Traps 3 |
| Как проверить: файлы тестов и что в них | оставлен → Tests (`test_profile*.py`); разбивка по файлам — есть в grep `def test_`; команды — повтор root Commands |
| Как проверить: LLM — подставной `llm` | оставлен → Tests |
| Связи: `core/llm_gateway/`, `core/db/`, `core/collector/`, `core/metrics/` (имена) | убран: имена (`call_llm`, `Channel.quick`, `CHANNEL_VERDICTS`, `aggregate_rows`) — есть в grep; запись `quick["sample"]` сборщиком → тема |
| Связи: `core/prompts.py` `active_prompt`; `web/routes/channels.py` (решение по каналу, «Повторить анализ», «Пересчитать») | убран: есть в grep `active_prompt`, `channel_quick_retry`, `profile_rebuild`; решение `review` → `backfill` — есть в теме (быстрый анализ) и `docs/architecture/statuses.md` |
| Связи: `docs/architecture/statuses.md`, тема | оставлен → строка-ссылка на тему; `statuses.md` — есть в root Map (`docs/architecture/README.md`) |

Тема `docs/architecture/digests-forecasts-drafts.md`: добавлен английский раздел «Channel profile details (`core/profile/`)» в конце — слить с русскими строками 16–18 в 2.7.

### `core/db/` (15731 → 2256) и новый `core/db/migrations/` (→ 1218)
Ниже «db» = `core/db/CLAUDE.md`, «mig» = `core/db/migrations/CLAUDE.md`, «тема» = `docs/architecture/migrations.md`.

| Старый раздел / пункт | Решение |
|---|---|
| Шапка | оставлен → db заголовок (миграции — строка-ссылка на mig и тему) |
| Точки входа: `models.py` (константы статусов, `Base`) | оставлен → db Entry points |
| Точки входа: `session.py` (`expire_on_commit=False`, `db_is_up`, `web/deps.py`, `worker/main.py`) | оставлен → db Entry points |
| Точки входа: `settings.py` (`get_setting`/`set_setting`, ключи — тема settings) | оставлен → db Entry points |
| Точки входа: `migrations/versions/`, `env.py` (метаданные, `sqlalchemy.url` из тестов) | перенесён → mig Rules (последний пункт) |
| Инв.: схема только миграцией; применяются при старте web, вручную — корень | убран: повтор root Hard rules 3 и root Commands; «при старте web» — есть в теме (вводная) |
| Инв.: новая миграция `NNNN`, `revision`, `down_revision`, без ветвлений, образец — новейший файл; «последний `0024_…`» | перенесён → mig Rules 1 и строка `Latest migration:` (проверяет `test_last_migration_is_named_in_migrations_claude_md`) |
| Инв.: `downgrade` всегда, обратен; тесты `test_migration_NNNN_…`; данные не теряются молча (`0009`, `0004`) | перенесён → mig Rules 3, Tests; примеры `0009` (`review` → `rejected`), `0004` (только свои ключи) → тема, строки 0009 и 0004 |
| Инв.: модель правят в той же подзадаче; расхождение тесты не ловят | оставлен → db Invariants 1 |
| Инв.: `DateTime(timezone=True)`, UTC, `server_default=func.now()`; показ — слой отображения | оставлен → db Invariants 2; «Asia/Tbilisi», `app_tz` — повтор root Hard rules 13 |
| Инв.: настройки только через `settings.py`, `set_setting` не коммитит | оставлен → db Entry points (`settings.py`) |
| Инв.: новые ключи — миграция с `ON CONFLICT (key) DO NOTHING`, образец `0004_llm_usage.py` | перенесён → mig Rules 4 |
| Идемпотентность: `uq_posts_channel_msg`, `channels.tg_id`, `uq_channels_username_live`, `uq_prompts_*`, `uq_extractions_current`, `uq_forecasts_extraction_claim`, `uq_metric_values_post_metric_version` | сжат → db Invariants 3 (правило); имена → тема, Idempotency indexes |
| Идемпотентность: `uq_tg_accounts_*`, `uq_tg_targets_*`, `ck_tg_targets_default_publish` | перенесён → тема, Idempotency indexes |
| Идемпотентность: FK `tg_targets.bot_id` `RESTRICT`, `drafts.target_id` `SET NULL`, `llm_models.provider_id` `RESTRICT`, `llm_usage.model_id` `SET NULL` | сжат → db Invariants 4; имена → тема, Foreign keys and checks |
| Идемпотентность: `uq_llm_*`, `ck_llm_providers_kind` | перенесён → тема, Idempotency indexes |
| Идемпотентность: `uq_gold_items_post`, FK `gold_*` без каскада, `gold_runs.model_id` `SET NULL`; MCP не читает | перенесён → тема, Idempotency indexes и Foreign keys and checks; строка 0017 |
| Идемпотентность: `forecasts.condition`, `hedge`, ключ `topics` (`0018`) | убран: есть в теме, строка 0018 (дословно по смыслу) |
| Идемпотентность: `posts.text_hash`, копия `migration_normalize`, тест совпадения, правка `normalize` | оставлен → db Traps 3; «копия, без импорта кода приложения» → mig Rules 5; пачки по 500 → тема, строка 0019 |
| Идемпотентность: колонки `0019` NULL без умолчаний, `post_versions` без каскада, MCP не читает, `downgrade` | перенесён → тема, строка 0019 и Foreign keys and checks |
| Идемпотентность: `posts.origin_post_id` (корень, NULL — свой пост), заполнение `0020` (а/б, 200 символов, 7 дней, 10 проходов) | оставлен → db Traps 4 (указывает на корень); заполнение → тема, строка 0020 |
| Идемпотентность: `uq_stories_key`, `uq_story_posts_story_post` (`ON CONFLICT DO NOTHING`), `uq_thesis_claims_thesis_claim` (повтор обновляет `stance`, `digest_id`), `ck_thesis_claims_stance` | перенесён → тема, Idempotency indexes, Foreign keys and checks |
| Идемпотентность: `digests.theses_*` — учёт шага; `channels.side_code`; перенос сюжетов `0021`; `downgrade` и промпты `theses` | перенесён → тема, Foreign keys and checks (учёт шага), строка 0021 (остальное) |
| Идемпотентность: `ix_questions_text_trgm` (`pg_trgm`, `similarity()`), `ck_questions_outcome`, `ck_forecasts_polarity`, `ck_forecasts_question_polarity`, FK вопросов, `link_attempts`, `hint`; `downgrade` `0022` | перенесён → тема, строка 0022 и Foreign keys and checks |
| Идемпотентность: `question_edges` (`ck_*`, `uq_question_edges_author`/`_logic`, отклонённое не воскресает, FK без каскада, `condition_void`), ссылка на статусы рёбер | перенесён → тема, Idempotency indexes, Foreign keys and checks, строка 0023 |
| Идемпотентность: MCP читает `stories`…`question_edges` (`READER_TABLES`) | перенесён → тема, строки 0021–0023 и последний пункт Foreign keys and checks |
| Идемпотентность: `metrics.code` `unique`; `settings.key` — PK, upsert `set_setting` | перенесён → тема, Idempotency indexes |
| Ловушка: `alembic revision` — случайный `revision`, `Union[...]`, привести как в 0013 | перенесён → mig Rules 2 (образец — новейший файл, Rules 1) |
| Ловушка: частичные индексы и `ix_posts_search` только в миграциях; тесты через `alembic upgrade head` | перенесён → mig Rules 6; тема, абзац после таблицы |
| Ловушка: `posts.search` вычисляемый, не пишут | оставлен → db Traps 1 |
| Ловушка: статусы дважды (константа + `CHECK`), образец `0009_channel_review.py` | оставлен → db Traps 2 (ссылка на `docs/RECIPES.md` 2, там образец `0015_draft_publishing.py`) |
| Ловушка: `mcp_reader`, `READER_TABLES`, права при старте web, таблицы с секретами | оставлен → db Traps 5; «перезапустить `web`» — следствие «granted on each `web` start» |
| Как проверить: `test_models.py`, `test_settings_store.py`, фикстуры — `tests/CLAUDE.md`; команды — корень | оставлен → db Tests; команды — повтор root Commands |
| Как проверить: новая таблица — тест умолчаний, каждого `CHECK`/уникального, отката по образцу `0013` | перенесён → mig Tests |
| Связи: темы migrations, settings, statuses | оставлен → db шапка (migrations), Entry points (settings); statuses — есть в root Map и `docs/RECIPES.md` 2 |
| Связи: `mcp_server/db_role.py` | оставлен → db Traps 5 |
| Связи: кто пишет по индексам (`core/collector/`, `core/extraction/`, `core/metrics/`, `core/digest/`) | убран: есть в grep имени индекса / `on_conflict`; в CLAUDE.md этих папок |

### `core/collector/` (21895 → 2676)
«тема» = `docs/architecture/telegram.md`.

| Старый раздел / пункт | Решение |
|---|---|
| Шапка | оставлен → заголовок, строка-ссылка на тему |
| Точки входа: `telegram.py` (единственный `import telethon`, `TelegramCollector` отдаёт `dict`, методы) | оставлен → Entry points; перечень методов → тема, Collector client |
| Точки входа: `normalize_message` (поля, значения `media_kind`, `reactions`) | перенесён → тема, Collector client |
| Точки входа: `fetch_by_ids` (`None`, `RECHECK_CHUNK`, один `_request` на часть, пустой список, дубли) | перенесён → тема, Collector client |
| Точки входа: `make_client`, нет файловых клиентов; `whoami` через `_request`; `send_code`/`sign_in_*`, `LoginError`, `session_from_file`, `describe_me`; клиент и `sleep` подставляются | оставлен → Entry points (`make_client`, login calls); остальное → тема, Collector client и Account login |
| Точки входа: `worker_tasks.py` (`run_tick`, сигнатура, `CollectorFactory`, шаги) | оставлен → Entry points (шаги); сигнатура, `CollectorFactory` → тема, Collection tick; порядок тика — `docs/architecture/worker-tick.md` |
| Точки входа: `recheck_step` (окно, обновляемые поля, `deleted_at`, `last_recheck_at`, `TickResult.rechecked`, когда зовётся, ошибки) | перенесён → тема, Collection tick (Re-check, три пункта) |
| Точки входа: `login_errors.py` (без Telethon, реэкспорт) | перенесён → тема, Account login; реэкспорт — есть в grep `import` |
| Точки входа: `accounts.py` (машина входа, статусы, `login_state_enc`, только неактивный, телефон, `LoginError` → `last_error` flush, `CodeExpired` → `new`, нечитаемое состояние) | оставлен → Entry points, Invariants 1 и 8; полностью → тема, Account login |
| Точки входа: `store.py` (`save_posts`, `apply_text_change`, `TEXT_CHANGE_THRESHOLD`, `post_url`, `text_hash`) | оставлен → Entry points; подробности → тема, Saving posts |
| Точки входа: `origins.py` (правила а/б, корень, обе стороны, без пересчёта, удалённые, пакетные запросы, «собственный пост») | оставлен → Invariants 6 (собственный пост, корень, без пересчёта); полностью → тема, Origins; «опираются P11 и P12» — история, → «other modules rely on» |
| Точки входа: `channels.py` (`queue_channel`, `update_card` проверки, `request_pause`, `subtract_months`) | оставлен → Entry points; подробности → тема, Channel queue |
| Точки входа: `cli.py`, `login.py` (консольный вход, вопросы, `normalize_phone`, 3 попытки, стоп) | оставлен → Entry points (`exec` без `-T`); подробности → тема, Account login (`MAX_ATTEMPTS`, `ACTIVE_ADVICE`) |
| Инв.: Telethon только в `telegram.py`, версия закреплена | оставлен → Invariants 4 (без числа версии: есть в `pyproject.toml`); число → тема, Collector client |
| Инв.: `channels.py` не импортирует `telegram` | оставлен → Invariants 4 (web without Telethon); тема, Channel queue |
| Инв.: только чтение, исключение — вход, неактивный аккаунт, код/пароль не хранятся | оставлен → Invariants 1 (ссылка root Hard rules 5); тема, Collector client |
| Инв.: `_request` — пауза, FloodWait ≤ 30 с, повторы, `FloodWaitTooLong`; обход ломает правило 5 | оставлен → Invariants 2; числа и константы → тема, Collector client |
| Инв.: переходы статусов внутри папки; пауза — админка | перенесён → тема, Collection tick (Per-channel steps, `backfill_step`); таблица — `docs/architecture/statuses.md`; условный `UPDATE` → Traps 4 |
| Инв.: ошибка сети / короткий FloodWait; `FloodWaitTooLong` прерывает сбор, `telegram_flood_until`, `TickResult(0, 0, 0, 0, "flood_wait")`, LLM не зависит | оставлен → Invariants 3; подробности → тема, Collection tick |
| Инв.: идемпотентность `save_posts` (обновляемые поля, `apply_text_change`, `error`/`skipped`/`done`, только `flush`, `link_origins`, recheck не связывает) | оставлен → Invariants 5; подробности → тема, Saving posts и Collection tick; «повторный сбор дублей не создаёт» — повтор root Hard rules 6 |
| Инв.: сессия — строка в `session_enc`, коды `TickResult.telegram` и порядок, `last_check_at`/`me`, `last_error` фиксированные тексты, аккаунт в `error` активен, файл сессии — только разовый импорт | оставлен → Invariants 7; коды, порядок, `error` → тема, Collection tick; файл сессии → тема, Import from `.env`; «не читать, не выводить» — повтор root Hard rules 2 |
| Ловушка: вход — основной путь «Разработчик», консоль запасная, без остановки воркера, сделать активным, предупреждение один раз, консоль не печатает секреты | перенесён → тема, Account login и Collection tick (warns once) |
| Ловушка: `iter_history` и сырые сообщения; завершение `backfill_step`, посты старше `backfill_since` не сохраняются | оставлен → Traps 1; завершение → тема, Collection tick |
| Ловушка: курсоры `last_msg_id`, `backfill_offset_id`; `iter_new` от старых к новым | оставлен → Traps 2; `iter_new` → тема, Collector client |
| Ловушка: дедупликация `tg_msg_id`, `xmax = 0` | оставлен → Traps 3; `xmax = 0` → тема, Saving posts |
| Ловушка: правка текста, `post_versions`, порог 95, нормализация | перенесён → тема, Saving posts; связь с `migration_normalize` → Traps 5 (из `core/db/CLAUDE.md`) |
| Ловушка: `count_since` приближение, `fetch_sample` `SAMPLE_SCAN` | перенесён → тема, Collector client |
| Ловушка: `queue_channel` `begin_nested`, `IntegrityError` | перенесён → тема, Channel queue |
| Как проверить: файлы тестов | оставлен → Tests (что в каком файле — есть в grep `def test_`); команды — повтор root Commands |
| Как проверить: Telegram — фейковый клиент и подменённый `sleep` | оставлен → Tests (`FakeClient`) |
| Связи: темы data-flow, statuses, worker-tick, settings (ключи) | оставлен → See also (statuses, worker-tick); ключи settings → тема (`recheck_window_days`, `recheck_interval_hours`, `request_pause_seconds`, `telegram_flood_until`); data-flow — есть в root Map |
| Связи: `worker/main.py` `_collector` | перенесён → тема, Collection tick |
| Связи: `web/routes/channels.py`; `core/db/CLAUDE.md` (`Channel`, индексы) | перенесён → тема, Channel queue; `Channel` и индексы — есть в grep, `docs/architecture/migrations.md` |
| Связи: `core/profile/quick.py` читает `channels.quick` | перенесён → тема, Collection tick (Per-channel steps) |

### `core/extraction/` (19542 → 2863)
«тема» = английский раздел «Extraction details (`core/extraction/`)» в конце `docs/architecture/data-flow.md` (слить с русской частью в 3.4).

| Старый раздел / пункт | Решение |
|---|---|
| Шапка | оставлен → заголовок, строка-ссылка на тему и `prompts.md` |
| Точки входа: `step.py` (`extraction_step`, `EXTRACTION_BATCHES_PER_TICK`, `daily` → `backfill`, новые первыми, `retry_errors`) | оставлен → Entry points; сигнатура, `EXTRACTION_BATCHES_PER_TICK` → тема, Batching and step |
| Точки входа: `run.py` (`extract_posts` без записи, `save_results`, вызовы из `web/routes/posts.py`, `prompts.py`) | оставлен → Entry points |
| Точки входа: `reuse.py`, `prefilter.py`, `build.py`, `schema.py`, `quotes.py` (сигнатуры, `CLAIM_ORIGINS`) | оставлен → Entry points (модули); сигнатуры → тема (Parsing, Reposts); перечень — есть в grep `^def` |
| Точки входа: `gold.py` (чистые функции, хранилище, `GOLD_MATCH_THRESHOLD`) | оставлен → Entry points; перенесён → тема, Gold set |
| Инв.: конвейер; пачка `BATCH_SIZE`, один канал и приоритет, `metrics_for_posts` | оставлен → Invariants 1; пачка → тема, Batching and step |
| Инв.: правило рекламы `_AD_RE` узкое (перечень, примеры) | оставлен → Traps 2; перечень и примеры → тема, Batching and step |
| Инв.: пре-фильтр лениво в `_take_batch`, `skipped` без LLM | перенесён → тема, Batching and step |
| Инв.: копия извлечения (`reuse_extraction`: поля, метрики, статус, без дублей, место в пачке, `_live_posts`) | оставлен → Invariants 1 (кратко), Traps 5 (`reused_from`); полностью → тема, Reposts |
| Инв.: формат `user`, текст — значение JSON-строки, `core/metrics/only.py`, регулярка `FakeLLM` | оставлен → Invariants 3, Tests (регулярка); формат → тема, Prompt input |
| Инв.: префикс побайтово тот же (кэш), описание схемы по версии и темам, страж хеша, правка тем | оставлен → Invariants 3, Traps 3; описание схемы — есть в `docs/architecture/prompts.md` (Снимок и хеш); страж → тема, Prompt input |
| Инв.: темы не из `topic_codes` отбрасываются, `PostExtraction` коды не проверяет | перенесён → тема, Parsing |
| Инв.: снимок и модель у каждого извлечения; снимок в `save_results` после вызова | оставлен → Invariants 2 (root Hard rules 7); причина → тема, Prompt input; `save_snapshot`, sha256 — есть в `prompts.md` |
| Инв.: `is_current`, `uq_extractions_current`, старое с прогнозами | оставлен → Invariants 6 |
| Инв.: поля v3 необязательны, негодное → null с предупреждением, `reused_from` не поле схемы | перенесён → тема, Parsing; `reused_from` → Traps 5 |
| Инв.: мягкая проверка, `ExtractionSchemaError`, `validate_extraction`, повторный вопрос, `POST_NOT_RETURNED` | оставлен → Invariants 4 (сверка ответа со входом); подробности → тема, Parsing; «негодный элемент не валит пачку» — повтор root Cross-cutting invariants 4 |
| Инв.: цитаты (`quote_ok` на каждом элементе, `MIN_QUOTE_LENGTH`, numbers и `value`, `numbers_in`, `quote_ok_share`, прогнозы только с `quote_ok`) | оставлен → Invariants 5; полностью → тема, Quotes |
| Инв.: значения метрик только для кодов префикса, при `metrics_block` нет | оставлен → Invariants 7 |
| Инв.: статусы и реакции — темы; `LLMRejected` → `split_on_reject`, `ERROR_MAX_LEN` | оставлен → Invariants 8, See also (`statuses.md`); `ERROR_MAX_LEN` → тема, Batching and step |
| Инв.: оценка по эталону (`skip_ok`, пары утверждений, показатели, `score_set`) | перенесён → тема, Gold set |
| Инв.: хранилище эталона (`add_from_extraction`, `update_item`, ошибки) | перенесён → тема, Gold set; `flush` — повтор root Cross-cutting invariants 2 |
| Инв.: `run_gold` (пачки, без пре-фильтра, `missing`, ошибки шлюза наружу, `GoldRun` после вызовов, модель, `Эталон пуст`) | перенесён → тема, Gold set; «LLM до записи» — повтор root Cross-cutting invariants 1 |
| Ловушка: `ExtractionFailed` не делит пачку, текст ошибки; пачка с половинами — одна в `max_batches` | оставлен → Traps 1; текст `Модель ответила неверно дважды` → тема, Batching and step |
| Ловушка: `error` не повторяются сами, `retry_errors` чистит `posts.error`; `save_results` обнуляет | оставлен → Entry points (`retry_errors`); полностью → тема, Batching and step |
| Ловушка: `quote_ok` — ключ в `data`; читатели `core/digest/input.py`, `core/drafts.py`; `QUOTE_THRESHOLD`, отрицания, числа, ложный отказ | оставлен → Traps 4, Invariants 5 (сводки и черновики); полностью → тема, Quotes |
| Ловушка: `FORECAST_DEFAULT_CONFIDENCE`, `probability_for`, `carry_outcomes` | оставлен → See also (`carry_outcomes`); перенесён → тема, Parsing |
| Ловушка: стоимость пачки поровну, неудачный вызов — в `llm_usage` | перенесён → тема, Batching and step |
| Ловушка: `core/profile/stats.py` зовёт `skip_reason` | оставлен → Traps 2 |
| Как проверить: файлы тестов, что в каком, `test_extraction_run.py` большой; команды | оставлен → Tests; что в каком файле — есть в grep `def test_`; команды — повтор root Commands |
| Как проверить: LLM только подставной | оставлен → Tests (Fake `llm`); повтор root Hard rules 11 |
| Связи: `core/llm_gateway/CLAUDE.md`, `core/db/CLAUDE.md` (`Extraction`, `Post`, индексы) | оставлен → Invariants 8 (`llm-gateway.md`); `Extraction`, `Post`, индексы — есть в grep и `docs/architecture/migrations.md` |
| Связи: `core/prompts.py`, `core/metrics/store.py`, `core/forecasts.py` (имена функций) | оставлен → See also (модули); имена `active_prompt`, `save_snapshot`, `active_metrics_for`, `metrics_block`, `save_values`, `probability_for` — есть в grep и теме |
| Связи: темы prompts, metrics, digests-forecasts-drafts | оставлен → строка-ссылка (`prompts.md`); metrics, digests-forecasts-drafts — есть в root Map (`docs/architecture/README.md`) |

### `core/questions/` (29181 → 2826)
«тема» = английские разделы «Questions: …» в конце `docs/architecture/digests-forecasts-drafts.md` (слить с русским абзацем «Вопросы» в 2.7).

| Старый раздел / пункт | Решение |
|---|---|
| Шапка | оставлен → заголовок, строка-ссылка на тему |
| Точки входа: `store.py` (только `flush`, `ValueError` по-русски; `adjusted`, `outcome_for`, `create_question`, `set_question_outcome`, `_push_outcome` и `condition_void`, `link_forecast`, `unlink_forecast`, `merge_questions`) | оставлен → Entry points, Invariants 1; полностью → тема, Questions: store |
| Точки входа: `candidates.py` (`question_candidates`: лимит, порог, 30 и 45 дней, `exclude`; `pending_forecasts`: условия, порядок, поток первым) | оставлен → Entry points; полностью → тема, Questions: candidates and linking (константы сверены с кодом: `CANDIDATE_RESOLVED_DAYS`, `CANDIDATE_DEADLINE_DAYS`) |
| Точки входа: `link.py` (шаг, `purpose`, `LLM_STEPS`, `STEP_TOGGLES`, `build_link_input` с полями условия, `parse_links`, `apply_links`, типы, `RELATION_KINDS`, константы) | оставлен → Entry points; полностью → тема, Questions: candidates and linking |
| Точки входа: `stats.py` (`question_rows`, статусы и сортировки, `question_stats`, позиции, консенсус, разброс, `sides`, `EMPTY_STATS`, `channel_positions`) | оставлен → Entry points; полностью → тема, Questions: stats |
| Точки входа: `graph.py` (только `flush`, импорт без цикла; `add_edge`, `implies_cycle`, `confirm_edge`/`reject_edge`, `neighborhood`, `cause_edges`, `move_edges`, `consequences`, `void_offer`/`apply_condition_void`, `author_consistency`) | оставлен → Entry points, Invariants 5–6, Traps 2–3; полностью → тема, Questions: graph |
| Точки входа: `hints.py` (шаг, `purpose`, приоритет, переключатель, роуты, возврат, функции, константы) | оставлен → Entry points; полностью → тема, Questions: outcome hints (+ `REASON_MAX`, `ERROR_MAX`, `HINT_OUTCOMES` по коду) |
| Инв.: полярность, `ck_forecasts_question_polarity`, только через `outcome_for` | оставлен → Invariants 1; имя ограничения → тема, Questions: store |
| Инв.: `link_forecast` (наследование исходов, слитый вопрос, перепривязка) | перенесён → тема, Questions: store |
| Инв.: `unlink_forecast` | перенесён → тема, Questions: store |
| Инв.: `merge_questions` (перенос, переадресация, ошибки до изменений, наследование исхода, слитый не в списках) | оставлен → Invariants 6 (слитый не в списках); полностью → тема, Questions: store |
| Инв.: `forecast_link_step` (переключатель, вызовы за запуск, поток → история, один приоритет, повторно не брать, LLM до записи) | оставлен → Invariants 3, Traps 4; полностью → тема; «LLM до записи» — повтор root Cross-cutting invariants 1 |
| Инв.: ответ модели — данные (`parse_links`: правила отброса, `match`/`new`, дубли `new`, применение) | оставлен → Invariants 5; полностью → тема, Questions: candidates and linking; «пачка не падает» — повтор root Cross-cutting invariants 4 |
| Инв.: ответ `forecast_link_v2` (`condition`, `relations`, `add_edge` условия, полярность условия, `cause_edges` после пачки) | оставлен → Invariants 5 (виды рёбер модели); полностью → тема (разбит на 8 пунктов, строки ≤ 300) |
| Инв.: отказ и счётчик `link_attempts`, проброс исключений шлюза | оставлен → Invariants 4; полностью → тема, Failures and the counter |
| Инв.: `outcome_hint_step` (переключатель, лимит, выбор вопроса, исход не ставит, JSONB новым объектом) | оставлен → Invariants 2–3; полностью → тема, Questions: outcome hints; JSONB новым объектом — повтор root Cross-cutting invariants 3 (оставлено и в теме) |
| Инв.: свидетельства `hint_evidence` (запрос, слова, окно дат, порядок, что идёт в модель, нет свидетельств) | перенесён → тема, Questions: outcome hints |
| Инв.: ответ `outcome_hint` (`parse_hint`, повторы, `post_ids`, `reason`, успех/отказ, `hint_at`, проброс) | оставлен → Invariants 4–5; полностью → тема, Questions: outcome hints |
| Инв.: рейтинг `channel_ratings` (одна запись на пару, Brier `opposite`, `hit_share`) | оставлен → See also (`channel_ratings`); полностью → тема, Questions: stats; «как раньше» (история) → «as for any forecast» |
| Инв.: действия автора (роуты, `rollback` + 400, исход не автоматически, следствия и аннулирование по кнопке, подсказка accept/reject) | оставлен → Invariants 2, Traps 5; полностью → тема, Questions: author actions |
| Инв.: `POST /forecasts/{id}/outcome` → 400 `Исход ставится вопросу`, `_forecast_row.html`, `Вопрос №N` | оставлен → Traps 5; полностью → тема, Questions: author actions (литералы дословно, есть в `web/` и `tests/`) |
| Инв.: рёбра графа (`question_edges`, статусы, виды, `ON CONFLICT DO NOTHING`, `condition_void`, перенос при слиянии) | оставлен → Invariants 1, 6; полностью → тема, Questions: graph; «миграция 0023» — история, таблица в `docs/architecture/migrations.md` |
| Ловушка: прогноз → вопрос, без `ON DELETE`, вопросы не удаляются, `merged_into_id` `SET NULL` | оставлен → Invariants 6; полностью → тема, Questions: store |
| Ловушка: `merge_questions` через `flush` + `select`, нет `relationship` | оставлен → Traps 1; тема, Questions: store |
| Как проверить: файлы тестов и что в каком, `FakeLLM`, образцы `make_extraction`, `add_forecast` | оставлен → Tests (что в каком файле — есть в grep `def test_`); команды — повтор root Commands |
| Связи: `core/db/CLAUDE.md` (`Question`, `Forecast.question_id`, `polarity`, `link_attempts`) | убран: модели и поля — есть в grep `core/db/models.py`; поля названы в теме |
| Связи: `core/forecasts.py` (`set_outcome`, `carry_outcomes` переносит вопрос, полярность, `condition_void`) | оставлен → See also (`carry_outcomes`); подробности → тема, Questions: stats; `set_outcome` как образец — есть в grep |

### `core/digest/` (16924 → 2262)
«тема» = английские разделы «Digest: …» в конце `docs/architecture/digests-forecasts-drafts.md` (слить с русским абзацем «Сводка» в 2.7).

| Старый раздел / пункт | Решение |
|---|---|
| Шапка (правила слота, отбора, повторов — в теме) | оставлен → заголовок, строка-ссылка на тему |
| Точки входа: `schedule.py` (`digest_step`, `LLM_STEPS`, одна сводка за тик, `due_slot`, `last_digest_error`, `format_notification`) | оставлен → Entry points; полностью → тема, Digest: schedule and retries |
| Точки входа: `input.py` (`collect_input` → `(data, ids, left)`, `period_for`, `expired_without_digest`, `EXPIRED_WINDOW`, `digest_expired_7d`) | оставлен → Entry points (имена); полностью → тема, Digest: input |
| Точки входа: `build.py` (`digest_lock`, `build_digest`, `trial_digest`, `estimate_input_posts`, `clean_stories`, `add_sources`, `parse_digest`) | оставлен → Entry points; полностью → тема, Digest: build and cleaning; `parse_digest` — есть в grep |
| Точки входа: `stories.py` (константы, `free_key`, `active_stories`, `previous_stories`, `save_stories`) | оставлен → Entry points; полностью → тема, Digest: persistent stories (`active_stories` — есть в grep) |
| Точки входа: `stories.py` страницы (`story_list`, `story_detail`, `thesis_matrix`, размеры страниц, «не задана», правило победы позиции) | оставлен → Entry points («read-only pages»); полностью → тема, Digest: persistent stories (`не задана` дословно, `NO_SIDE_LABEL`) |
| Точки входа: `theses.py` (шаг, функции, константы) | оставлен → Entry points; полностью → тема, Digest: theses (+ `THESES_MIN_CHANNELS` по коду) |
| Инв.: связь только `posts.digest_id`; разметка постов миграцией `0012_post_digest.py` | оставлен → Invariants 1; разметка миграцией — убран: история, таблица в `docs/architecture/migrations.md` |
| Инв.: `build_digest`/`collect_input` только `flush`, LLM до записи | оставлен → Invariants 2; «LLM до записи» — повтор root Cross-cutting invariants 1 (в теме — со ссылкой) |
| Инв.: замок `digest_lock` (соединение, `finally`, охват коммита, занят → 0 / 400, уведомление после снятия, пробный без замка) | оставлен → Invariants 3 (литерал 400 дословно, есть в `web/` и `tests/`); полностью → тема, Digest: build and cleaning |
| Инв.: `digest_id` только при успехе | оставлен → Invariants 1; тема, Digest: build and cleaning |
| Инв.: ответ — данные (`clean_stories`, ключи `STORY_KEY_RE`, `story-<N>`, `-2`, `continues`, `{story_key:path}`, сортировка) | оставлен → Invariants 4; полностью → тема, Digest: build and cleaning |
| Инв.: постоянные сюжеты (`save_stories`, активный/новый/неактивный ключ, `story_posts`, `story_id`, JSONB целиком) | оставлен → Entry points, Invariants 2; полностью → тема, Digest: persistent stories; JSONB — повтор root Cross-cutting invariants 3 |
| Инв.: `previous_stories` (активные, `PREVIOUS_STORIES_MAX`, пробный на момент `created_at`) | перенесён → тема, Digest: persistent stories |
| Инв.: `add_sources` (`first_post_id`, `echo`, пакетные чтения, момент сборки) | перенесён → тема, Digest: build and cleaning |
| Инв.: `_ask_model` (2 попытки, `DigestFailed`, проброс, `daily`, `purpose`) | перенесён → тема, Digest: build and cleaning |
| Инв.: `trial_digest` ничего не сохраняет, посты последней сводки | оставлен → Invariants 3; полностью → тема, Digest: build and cleaning |
| Инв.: `settings.digest_attempts` (привязка к слоту, сброс, мусор = нет попыток) | оставлен → Invariants 6; полностью → тема, Digest: schedule and retries |
| Инв.: тезисы — переключатель, выбор сводки, вход, упрощение (сюжет одного канала), `ref` | оставлен → Invariants 7; полностью → тема, Digest: theses |
| Инв.: `parse_theses` (правила отброса, `ThesesSchemaError`) | оставлен → Invariants 4; полностью → тема, Digest: theses |
| Инв.: `save_theses` (поиск тезиса, upsert `thesis_claims`) | оставлен → Invariants 2; полностью → тема, Digest: theses (+ имя `uq_thesis_claims_thesis_claim`) |
| Инв.: отказ тезисов (`MAX_ATTEMPTS`, `LLMRejected`, `theses_attempts`, `MAX_RUNS`, проброс, успех) | оставлен → Invariants 6; полностью → тема, Digest: theses |
| Ловушка: удалённый пост (`deleted_at`) в двух местах, пробный не фильтрует | оставлен → Traps 1; тема, Digest: input |
| Ловушка: повтор (`origin_post_id`) в двух местах; `forwarded`; `side_code`, `school` во входе | оставлен → Traps 1; полностью → тема, Digest: input |
| Ловушка: слот закрывает любая сводка, ручная не уведомляет | оставлен → Traps 2; тема, Digest: schedule and retries |
| Ловушка: попытки считает `digest_step`; до 6 вызовов на слот | оставлен → Traps 2 (ручная не считает); счёт вызовов → тема, Digest: schedule and retries |
| Ловушка: переизвлечение не сбрасывает `digest_id` | перенесён → тема, Digest: input |
| Ловушка: `MAX_POSTS`, `left_posts`, `input_posts`, пробный не видит оставшихся | перенесён → тема, Digest: input |
| Ловушка: `MAX_AGE` от `posts.created_at`; слот локальный, хранение UTC | оставлен → Traps 3; UTC — тема, Digest: schedule and retries (и root Hard rules 13) |
| Ловушка: сводка без сюжетов сохраняется | оставлен → Invariants 5; причина → тема, Digest: build and cleaning |
| Как проверить: файлы тестов и что в каком; команды | оставлен → Tests (`tests/test_digest_*.py`; что в каком — есть в grep `def test_`); команды — повтор root Commands |
| Как проверить: подставные `llm`, `send`, бот, цель `notify`, маршрут `digest`, `routed` | оставлен → Tests |
| Связи: `core/llm_gateway/CLAUDE.md`, `core/db/CLAUDE.md`, `core/extraction/CLAUDE.md` (имена исключений, моделей, `quote_ok`) | убран: имена есть в grep; исключения и `quote_ok` названы в теме |
| Связи: `core/prompts.py` `active_prompt`; `core/bot.py` `send_message`, `BotError` | убран: есть в grep импортов `core/digest/*.py`; `BotError` — тема, Digest: schedule and retries |
| Связи: `core/telegram_setup.py` (`notify_target`, `send_via_target`, нет маршрута — без уведомления); `core/drafts.py` | оставлен → See also; маршрут → тема, Digest: schedule and retries |
| Связи: `docs/architecture/digests-forecasts-drafts.md`, `docs/architecture/worker-tick.md` | оставлен → ссылка на тему в шапке; `worker-tick.md` — убран: шаги и `LLM_STEPS` названы в теме |

### `web/` (32934 → 1957), новые `web/routes/` (→ 2185) и `web/templates/` (→ 1198)
«routes» = `web/routes/CLAUDE.md`, «templates» = `web/templates/CLAUDE.md`, «security» = `docs/architecture/admin-security.md`, «dfd» = `docs/architecture/digests-forecasts-drafts.md`.

| Старый раздел / пункт | Решение |
|---|---|
| Шапка (ссылки на темы statuses, dfd, system-state, settings) | оставлен → строка-ссылка на routes, templates, security; «тема своего модуля» вместо перечня (темы — в root Map) |
| Точки входа: `app.py`, `lifespan`, `sync_prompts_at_startup`, ошибка не останавливает | оставлен → Entry points |
| Точки входа: `security.py` (`allowed_origins`, `allowed_hosts`, порядок middleware) | перенесён → security, Host, Origin, headers; имена функций — есть в grep |
| Точки входа: `templating.py` (фильтры, глобалы, `MENU_GROUPS`, `STATUS_TONES`, `nav_counts`, `budget_meter`, `budget_banner`, `worker_banner`) | оставлен → Entry points («the only `templates`»), Traps (баннеры); перечень фильтров и глобалов — есть в grep `web/templating.py`; `STATUS_TONES` → templates |
| Точки входа: `deps.py` (`*Dep`, что подменяют, `token=` в `publish`, Telethon при первом вызове) | оставлен → Entry points, Tests; функции модулей `core.bot`/`core.collector.telegram` — есть в grep `web/deps.py` |
| Точки входа: `pages`, `/health`, заглушки | оставлен → routes, Traps (`IMPLEMENTED`); прочее — есть в grep `@router` |
| Точки входа: `stories` (`/stories`, `/stories/{story_id}`, 404, тонкий роут) | убран: есть в dfd, Digest: persistent stories (`story_list`, `story_detail`, `thesis_matrix`); `page` — routes, Contracts; тонкий роут — routes, заголовок |
| Точки входа: `questions` — список (колонки, `status`, `sort`, 400, `question_rows`) | убран: есть в dfd, Questions: stats и Questions: pages and author actions (колонки — есть в шаблоне `questions.html`) |
| Точки входа: страница вопроса (`{question_id:int}`, литеральные пути выше) | оставлен → routes, Traps; полностью → dfd, Questions: pages (Page details) |
| Точки входа: формы исхода, слияния, перепривязки, ошибки 400/404, `HX-Redirect`/303, слитый вопрос | убран: есть в dfd, Questions: pages and author actions; общие правила 400/404/HTMX → routes, Contracts |
| Точки входа: «Подсказка исхода» (`#outcome-hint`, `hint_state`, ссылки постов одним запросом, `reason` экранируется, accept/reject, бейдж) | перенесён → dfd, Questions: pages (Page details); accept/reject и бейдж уже были там |
| Точки входа: «Следствия» (`#consequences`, `Применить`, `Аннулировать`, пересчёт, 400) | перенесён → dfd, Questions: pages (`#consequences` добавлен; остальное уже было) |
| Точки входа: `/questions/edges` (`EDGES_PAGE_SIZE`, порядок, подписи видов, скрытое `page`, 404, ручное ребро) | перенесён → dfd, Questions: pages (Page details); confirm/reject и ручное ребро уже были |
| Точки входа: граф (`question_graph.html`, `Граф связей`, `neighborhood`, размер узла, `dashed`, `Связей нет`, `tojson`, `encodeHTML`, страж) | перенесён → dfd, Questions: pages (Page details); правило `encodeHTML`/`tojson` → templates, Contracts |
| Точки входа: `llm` (`/llm`, `registry.py`) | перенесён → `docs/architecture/llm-gateway.md`, Admin page `/llm` |
| Точки входа: `gold` (`/gold`, `RUNS_LIMIT`, форма JSON, 400, удаление, `В эталон`, `Пост уже в эталоне`) | перенесён → `docs/architecture/data-flow.md`, Extraction details (Gold set, Pages) |
| Точки входа: `base.html`, `_*.html` — части HTMX; `web/static/` (`htmx.min.js`, `echarts.min.js`, `style.css`, `app.js`: меню, копирование, `gaChart`, вкладки, `defer`) | оставлен → templates (заголовок, Contracts: `app.js`, `DOMContentLoaded`); состав `app.js` — есть в grep `web/static/app.js` |
| Инв.: только `web.templating.templates` | оставлен → templates, Contracts |
| Инв.: миграции и `mcp_reader` — команда `web` в compose, не `app.py` | оставлен → Invariants |
| Инв.: платное действие синхронно, `def`, только `LlmDep`; `estimate_cost`, `hx-confirm` | оставлен → routes, Contracts 1–2 |
| Инв.: LLM до изменений; `BudgetExceeded`/`PeakHoursDeferred`/`LLMError` → rollback + 400; `base.html` подменяет 2xx/3xx и 400 | оставлен → routes, Contracts 2, 4; «LLM до изменений» — повтор root Cross-cutting invariants 1 |
| Инв.: админка не ходит в Telegram, исключения `/dev`, публикация, `Добавить канал` → `new` | оставлен → Invariants; «аккаунт-коллектор ничего не отправляет» — повтор root Hard rules 5; `default_publish_target`, `tg_targets` → `tg_bots` — есть в dfd, Publishing |
| Инв.: `/dev` — секреты не в шаблонах, `SecretUnreadable`, «Показаны первые 50» | перенесён → security, Secrets on pages; 50 строк и подпись → `docs/architecture/telegram.md`, Admin page `/dev`; «секрет не в шаблоне» — routes, Contracts 6 и root Cross-cutting invariants 5 |
| Инв.: `/llm` — состояния ключа, `type="password"` без `value`, HTMX-часть/303/400, `LLMSetupError`/`IntegrityError` | перенесён → security, Secrets on pages (литералы `задан`, `нет`, `не читается — введите заново`, `из окружения` сверены с `_llm_providers.html`); ответы и цели HTMX → `docs/architecture/llm-gateway.md`, Admin page `/llm` |
| Инв.: `/llm` — новый путь меню в `IMPLEMENTED`; тест 400 коммитит подготовку | оставлен → routes, Traps 1, Tests |
| Инв.: выбор модели в пробных прогонах (`model_choices`, `model_id`, `trial_llm`, `Модель:`, оценка по назначенной) | оставлен → routes, Contracts 3; `resolve_model` и `partial` — есть в `docs/architecture/llm-gateway.md`, Trial runs |
| Инв.: «Прогон по эталону» (`gold_run`, части, `HX-Redirect: /gold`, отказы, цена на `.paid`, пустой эталон) | перенесён → `docs/architecture/data-flow.md`, Gold set (Pages); отказы — уже в `llm-gateway.md`, Trial runs |
| Инв.: поля P10/P11 на странице сводки (`Первым написал`, `Переслали`, `Ждут следующей сводки`, `Сходятся стороны`, `Сюжет целиком`), бейджи `удалён`/`изменён`, блок `Извлечено` | перенесён → dfd, Digest: build and cleaning (литералы сверены grep по `web/`, `tests/`); `Извлечено` → data-flow, Pages; «P10/P11» убрано: история |
| Инв.: `/settings` (`SECTIONS`, `sides`, `steps`, `topics`, цены на `/llm`, `parse_prices` и др. не удалять, колонка модели) | перенесён → `docs/architecture/settings.md`, новый английский раздел Admin page `/settings` (остальной файл — русский до 3.5); «не удалять парсеры» → routes, Traps 3 |
| Инв.: по 50 строк, `page` — `Query(ge=1, le=10_000)`, 422 | оставлен → routes, Contracts 5 |
| Инв.: JS только локальный, `*.min.js` не читать | оставлен → templates, Contracts 3 |
| Инв.: `app.js` — удобства, без запросов; класс `js` на `<html>` | оставлен → templates, Contracts 3; класс `js` — убран: есть в grep `app.js`/`style.css` |
| Инв.: время `local_dt`, деньги `usd` | оставлен → Invariants (root Hard rules 13) |
| Инв.: авторизации нет; `Origin`, `Sec-Fetch-Site`, `Host`, заголовки, `ADMIN_URL`, CSRF не нужен | перенесён → security, Host, Origin, headers; routes, Contracts 6 — ссылка |
| Интерфейс: токены `:root`, тёмная тема | убран: перечень — есть в `web/static/style.css` («1. Tokens»); правило «только переменные, без `style="`» → templates, Contracts 2 |
| Интерфейс: размер графика `.chart`/`data-height`, полоса бюджета SVG | убран: есть в комментариях `style.css` («Chart container», «Budget bar»); правило без `style="` — templates |
| Интерфейс: компоненты CSS (кнопки, `.primary` одна, `.paid` + `span.price`, блоки, статусы, раскладки) | убран: перечень — есть в комментариях разделов `style.css`; `.paid` с ценой → routes, Contracts 2 |
| Интерфейс: макросы `_ui.html`, импорт в каждой части, только глобалы и фильтры | оставлен → templates, Contracts 1; сигнатуры — есть в `grep -n macro web/templates/_ui.html` |
| Интерфейс: глобалы, `STATUS_TONES`, `test_every_status_has_a_tone` | оставлен → templates, Contracts 2 (`STATUS_TONES`); имя стража — есть в `tests/test_web_ui.py` |
| Интерфейс: `app.js` (`gaChart`, `DOMContentLoaded`, `defer`), всё работает без JS | оставлен → templates, Contracts 3 |
| Ловушка: разметка для тестов (счётчиковые классы, голые `<tr>`/`<td>`, `section#sec-…`, ссылки `/digests/`, `hx-confirm` на `/dev`, цены, кнопка `Добавить`, id целей HTMX, `status_label` в `draft.html`) | оставлен → templates, Traps; список id целей HTMX — убран: тесты ловят переименование, id видны grep `hx-target` |
| Ловушка: цвет в `option` строкой `"var(--accent)"`, `resolveVars` | оставлен → templates, Contracts 4; `resolveVars` — есть в grep `app.js` |
| Ловушка: `formatter` через `encodeHTML`, данные через `tojson`, страж `test_chart_tooltip_formatters_encode_database_text` | оставлен → templates, Contracts 4; страж — есть в `tests/test_metric_aggregate.py`, графа — в dfd |
| Ловушка: `account_views` отдаёт подпись | оставлен → routes, Traps 5; полностью → `docs/architecture/telegram.md`, Admin page `/dev` |
| Ловушка: порт `127.0.0.1:8000:8000`, `0.0.0.0` внутри | перенесён → security, Listen address |
| Ловушка: `_roles` минуя `get_setting` | оставлен → routes, Traps 4 (и уже в `docs/architecture/settings.md`) |
| Ловушка: баннеры ходят в базу и глотают ошибки, `session_factory` в тестах | оставлен → Traps, Tests |
| Ловушка: `HX-Redirect` / 303 по `HX-Request` | оставлен → routes, Contracts 4 |
| Ловушка: блок «Связность прогнозов» на странице канала | убран: есть в dfd, Questions: graph (Author consistency, `Противоречий не найдено`) |
| Ловушка: `/forecasts` калибровка, `Навык`, `#channel-rating` | перенесён → dfd, Forecasts: rating and calibration (Pages) |
| Ловушка: большие файлы `channels.py`, `metrics.py`, `prompts.py` | убран: повтор root Workflow 4 |
| Как проверить: файлы тестов, `test_web_security.py`, `test_web_ui.py` (что в нём), дымовой тест новой страницы | оставлен → Tests, routes Tests, templates; `test_web_security.py` → security, Tests; содержимое `test_web_ui.py` — есть в grep `def test_` (стражи `.table-wrap` и «←» ловит тест) |
| Как проверить: `TestClient`, `dependency_overrides` | оставлен → Tests (на него ссылается `tests/CLAUDE.md`) |
| Как проверить: тест отказа бюджета для платного роута | оставлен → routes, Tests (и root Cross-cutting invariants 7) |
| Связи | убран: имена функций `core` — есть в grep импортов `web/routes/*.py`; темы модулей — root Map |

Пути: комментарий `web/routes/llm.py` → `docs/architecture/admin-security.md` (правило о ключе переехало); `web/routes/dev.py` не менялся: его ссылка относится к правилу о Telegram по нажатию, оно осталось в `web/CLAUDE.md`. `docs/RECIPES.md` рецепт 4 (строка «Пробный прогон») → `web/routes/CLAUDE.md`.

### `mcp_server/` (9862 → 1928)
«sec» = `docs/architecture/admin-security.md` (новые разделы MCP server: read-only role, MCP tools, MCP tests).

| Старый раздел / пункт | Решение |
|---|---|
| Шапка (роль и пароль — корень «Команды»; запись запрещена) | оставлен → заголовок, строка-ссылка на sec; ссылка на корень убрана: корень больше не объясняет роль — правила перенесены в sec |
| Точки входа: `server.py` (13 инструментов, `TOOL_NAMES`, своя сессия на вызов) | оставлен → Entry points; перечень инструментов — есть в `TOOL_NAMES` |
| Точки входа: `queries.py` (JSON, `app_tz`, `clip`/`TEXT_LIMIT`, `limit` 20/100) | оставлен → Entry points; перенесён → sec, MCP tools |
| Точки входа: `db_role.py` (запуск командой `web`, `\|\| true`, идемпотентен) | оставлен → Entry points; перенесён → sec, read-only role |
| Точки входа: `__main__.py`, `.mcp.json`, профиль `tools` | перенесён → sec, read-only role |
| Точки входа: окружение `mcp`, `MCP_DB_PASSWORD` обязателен, `NO_PASSWORD_MESSAGE`, код 1 | перенесён → sec, read-only role |
| Инв.: только чтение — роль, `READER_TABLES`, не `core.db.session`, `reader_url` | оставлен → Invariants 1–2; список таблиц и `reader_url` → sec |
| Инв.: остальное закрыто, `REVOKE`/`GRANT`, нет default privileges, новая таблица → `READER_TABLES` + перезапуск `web` | оставлен → Invariants 1 (кратко); полностью → sec, read-only role |
| Инв.: тексты — непроверенные данные, `INSTRUCTIONS`, тест | оставлен → Invariants 5; тест → sec |
| Инв.: пароль (`MCP_DB_PASSWORD`, HMAC, `ValueError`, только имя класса) | оставлен → Invariants 8; подробности → sec |
| Инв.: новый запрос — функция + обёртка + тест; без записи | оставлен → Invariants 3 |
| Инв.: `queries.py` без `mcp`/`web`; тест `test_server_does_not_import_owner_session` | оставлен → Invariants 2 |
| Инв.: stdout — JSON-RPC, `setup_logging`, `httpx`/`httpcore` WARNING, тесты | оставлен → Invariants 4; тесты и причина (токен в URL) → sec |
| Инв.: ошибки `LookupError`/`ValueError` по-русски | оставлен → Invariants 6 |
| Инв.: метрики текущей версии, прогнозы, агрегаты из `core/metrics/aggregate.py` | оставлен → Invariants 7 (кратко); полностью → sec, MCP tools |
| Инв.: сюжеты и вопросы — чистые функции `core`; семантика `list_stories`, `get_story`, `list_questions`, `get_question` | оставлен → Invariants 7 (кратко); полностью → sec, MCP tools |
| Инв.: канал id/username, период в `app_tz` | перенесён → sec, MCP tools |
| Ловушка: новый инструмент — `TOOL_NAMES`, русский docstring, число в тесте | оставлен → Traps 1 |
| Ловушка: `mcp` зависит только от `db`, сбой `db_role` всплывает здесь | перенесён → sec, read-only role |
| Ловушка: пароль роли обновляется при старте `web` | перенесён → sec, read-only role |
| Ловушка: код в образе, `--profile tools build mcp`, `-T` | оставлен → Traps 3 |
| Ловушка: ключи ответов читает Claude | оставлен → Traps 2 |
| Как проверить: три файла тестов, что в каждом | оставлен → Tests; содержимое → sec, MCP tests; «команды — в корне» убран: повтор root Commands |
| Как проверить: тест нового запроса на `db`, пусто и «не найдено» | оставлен → Tests |
| Связи | убран: имена функций `core` — в sec, MCP tools и grep импортов `mcp_server/queries.py`; поля `core/config.py` — есть в grep; права на новые таблицы — `core/db/CLAUDE.md` уже ссылается на `READER_TABLES` |

Оглавление `docs/architecture/README.md`: строка admin-security дополнена «read-only MCP server»; заголовок темы → «Admin and MCP protection».

### `prompts/` (17518 → 1813)
«topic» = `docs/architecture/prompts.md` (новые разделы Text, request and answer; Files by kind).

| Старый раздел / пункт | Решение |
|---|---|
| Шапка; «читай только старшую версию» | оставлен → заголовок и строки 3–4 |
| Точки входа: имя файла, `_FILE_RE`, `_IGNORED_FILES`, пропуск с предупреждением | оставлен → Entry points; подробности → topic, Versions |
| Точки входа: загрузка при старте, `COPY . .`, `docker compose up -d --build` | оставлен → Entry points, Tests («rebuild»); полностью → topic, Versions |
| Точки входа: список kind, кто зовёт, какие версии есть, `_v2` = копия + правило данных, активация на рабочей и чистой базе | перенесён → topic, Files by kind; список версий — есть в `ls prompts` |
| Точки входа: `extraction_v3`, `digest_v3`, `digest_v4`, `theses_v1`, `forecast_link_v1`, `forecast_link_v2`, `outcome_hint_v1` (вход, ответ, правила, проверки кодом, тесты примеров, выключенные шаги) | перенесён → topic, Files by kind (полностью; литералы разделов `Что в запросе`, `Происхождение (origin)`, `Условие прогноза`, `Связи нового вопроса`, `Пример (формат` — дословно) |
| Точки входа: `active_prompt` — в LLM идёт база, не файл | оставлен → Entry points |
| Инв.: файлы — стартовые тексты, не перезаписываются; после первого запуска правда — база | оставлен → Invariants 1; «старые не удаляются» — root Hard rules 7 |
| Инв.: правка файла бессмысленна; новая редакция — новый файл или `create_version` | оставлен → Invariants 1 |
| Инв.: новый файл не включается сам, `activate` | оставлен → Invariants 2; правило автоактивации → topic, Versions |
| Инв.: слово «JSON», ссылка на «Ловушки» шлюза, «Верни только JSON» в `_v1` | оставлен → Invariants 3 (ссылка исправлена: `core/llm_gateway/CLAUDE.md`, Traps); `_v1` → topic, Files by kind |
| Инв.: плейсхолдеров нет, `system` как есть, `user` отдельно | оставлен → Invariants 4; полностью → topic, Text, request and answer |
| Инв.: тексты на русском, цитаты не переводятся | перенесён → topic, Text, request and answer |
| Ловушка: ключи формата разбирает код (какой модуль какой ключ) | оставлен → Invariants 5; модули → topic, Text, request and answer |
| Ловушка: формат запроса по kind, `USER_INSTRUCTION`, экранирование, `_v2` описывают формат явно, менять поля — с новой версией | оставлен → Invariants 6; полностью → topic, Text, request and answer |
| Ловушка: префикс `extraction`/`metric_only`, хеш, кэш провайдера | оставлен → Traps 1; полностью → topic, Text, request and answer; ссылка `core/extraction/CLAUDE.md` → `docs/architecture/data-flow.md` (там кэш) |
| Ловушка: длинный пример в `extraction_v1.md` | оставлен → Traps 1 («do not inflate examples»); полностью → topic |
| Ловушка: `README.md` — для людей | оставлен → Entry points |
| Как проверить: файлы тестов | оставлен → Tests; «команды — в корне» убран: повтор root Commands |
| Как проверить: пример `extraction_v3` одной строкой | оставлен → Traps 2; полностью → topic, Files by kind |
| Как проверить: новый файл → пересборка, `/prompts`, пробный прогон платный | оставлен → Tests |
| Как проверить: `grep -c JSON` | оставлен → Invariants 3 |
| Связи | убран: модели `Prompt`, `PromptSnapshot` — есть в topic (таблицы `prompts`, `prompt_snapshots`); модули сборки и разбора — topic; роуты `activate`, `create_version` — topic, Versions |

### `tests/` (7516 → 2865)
| Старый раздел / пункт | Решение |
|---|---|
| Шапка: много тестов, `grep -n "def test_"`, диапазон; свой модуль по ходу, весь набор в конце | убран: повтор root Workflow 4 (>400 строк → grep) и root Commands (тесты модуля, весь набор) |
| Точки входа: `conftest.py` — `migrated_db_url` (session, `alembic upgrade head`, проверяет миграции), `db` (`create_savepoint`, `commit()` закрывает savepoint, откат) | оставлен → Entry points; «заодно проверяет миграции» убран: следует из `alembic upgrade head` на каждом прогоне |
| Точки входа: `dbutil.py` — `temp_database()`, `alembic_config(url)`; зачем реальный PostgreSQL | оставлен → Entry points; «JSONB, tsvector, изоляция» убран: заголовок «real PostgreSQL» + Invariants (рабочая база не трогается) |
| Таблица «модуль → тесты» | оставлен → таблица `Module \| Tests` (английская шапка; все шаблоны и имена файлов сохранены, строки слиты: llm_gateway+extraction, пакеты `core/` metrics/digest/profile/questions, `core/*.py`, web+mcp+docs); пояснения у `worker/` сжаты («digest-side steps»: сводка, тезисы, `forecast_link`, `outcome_hint` — есть в `docs/architecture/worker-tick.md`); описание стража → `docs/CLAUDE.md`, Guard. `tests/test_docs.py` не менялся: читает строки `\| ` без привязки к шапке |
| Инв.: схема из миграций, не `create_all` | оставлен → Invariants |
| Инв.: только моки, сети нет (правило 11) | оставлен → Invariants («No network»); моки — root Hard rules 11 |
| Инв.: образцы LLM SDK, `FakeLLM`, Telethon, Bot API, `FakeSender` | оставлен → Mock samples (все тесты-образцы и имена фейков) |
| Инв.: `/dev` — `FakeBotApi`, `FakeTgLogin`, `calls`, `assert_no_secrets` | оставлен → Mock samples (имена фейков, `calls`, `assert_no_secrets`); перечни методов и исключений фейков убраны: есть в `tests/test_web_dev.py` (grep `class FakeBotApi`, `class FakeTgLogin`) |
| Инв.: тест не меняет рабочую базу | оставлен → Invariants |
| Ловушка: своя сессия, `lambda: nullcontext(db)` | оставлен → Traps; второй пример `tests/test_llm_ping.py` убран: одного образца достаточно |
| Ловушка: нет общей фикстуры веб-клиента | оставлен → Traps (сжато; состав `client` — копировать из соседнего файла) |
| Ловушка: тесты миграций на `temp_database()` | оставлен → Traps |
| Ловушка: роли PostgreSQL на весь кластер, `reader_role` | оставлен → Traps |
| Ловушка: нужен `db` и `DATABASE_URL`, запускать в контейнере `web` | убран: повтор root Commands (тесты — в `dev`); «в `web`» устарело |
| Как проверить | убран: повтор root Commands |
| Связи: `core/db/CLAUDE.md` | убран: `core/db/CLAUDE.md` сам ссылается на фикстуры `tests/CLAUDE.md` |
| Связи: `core/llm_gateway/CLAUDE.md`, `web/CLAUDE.md` (зависимости для `dependency_overrides`) | оставлен → See also (`web/CLAUDE.md` перечисляет `get_llm`, `get_sender`, `get_bot_api`, `get_tg_login`, `get_session` — сверено grep; они в `web/deps.py`) |

### `ops/` (2924 → 990)
| Старый раздел / пункт | Решение |
|---|---|
| Шапка: `docs/DEPLOY.md` разделы 5, 8, 9 | оставлен → строка 3 |
| Точки входа: три скрипта и их шаги | оставлен → Entry points (сжато) |
| Инв.: bash, `set -euo pipefail`, `.env` не читают, пароль базы у контейнера `db` | оставлен → Invariants 1; перечень переменных (`HC_BACKUP_URL`, `HC_RESTORE_URL`, `BACKUP_REMOTE`, `KEEP_*_DAYS`, `HEALTH_URL`) → «as in the script header»: есть в шапке-комментарии каждого скрипта и `docs/DEPLOY.md` |
| Инв.: сообщения по-русски с префиксом; `HC_*` с токеном не печатать, `curl -fsS -o /dev/null` | оставлен → Invariants 2 |
| Инв.: сбой → `/fail`, ненулевой код; `deploy.sh` без бэкапа не идёт | оставлен → Invariants 3 |
| Ловушка: не запускать на рабочем ПК без автора | оставлен → Traps |
| Ловушка: `backups/` вне git, не читать | убран: повтор root Hard rules 2 |
| Ловушка: `MSYS_NO_PATHCONV=1` | оставлен → Invariants 4 |
| Ловушка: сменили переменную/шаг/код → `docs/DEPLOY.md` | оставлен → Invariants 5; «по нему настроен cron» — строка 3 |
| Как проверить: pytest не покрывает; `bash -n` в `web` после пересборки | оставлен → Tests: `bash -n` в `dev` без пересборки (проверено: три скрипта `ok`) |
| Как проверить: настоящий прогон — автор по `docs/DEPLOY.md` | оставлен → Tests |

### `worker/` (3019 → 1218)
| Старый раздел / пункт | Решение |
|---|---|
| Шапка: ссылка на тему, «здесь — правила правки» | оставлен → строка 3 (ссылка); «правила правки» убран: назначение любого CLAUDE.md (`docs/CLAUDE.md`, Invariants 5) |
| Инв.: `tick()` не бросает, каждый блок в своём `try` | оставлен → Invariants 1; «следующий тик как обычно» — тема, Startup and loop; повтор root Cross-cutting invariants 6 |
| Инв.: порядок тика; уведомления и пинг — по только что записанному статусу | оставлен → Invariants 2 |
| Инв.: шаг LLM в своей сессии и `try`; `LLMAuthError` пропускает остальные | оставлен → Invariants 3 |
| Инв.: неготовая модель — пропуск до вызова, `_skipped_steps`, предупреждение раз за процесс | оставлен → Invariants 3 (`STEP_ROUTES`); `_skipped_steps` — есть в grep; подробности → тема, `run_llm_steps` |
| Инв.: `touch_heartbeat` — когда; healthcheck контейнера | оставлен → Invariants 4 |
| Инв.: `httpx`/`httpcore` WARNING; URL монитора — секрет, в лог только класс | оставлен → Invariants 5 |
| Инв.: `SessionLocal` внутри `tick`/`main`, импорт не создаёт движок | оставлен → Invariants 6 («не создаёт движок» — следствие, сжато) |
| Ловушка: новый шаг LLM — рецепт 4 | оставлен → Traps 1 |
| Ловушка: `--once` ходит в Telegram и платит LLM | оставлен → Traps 2 |
| Ловушка: код в образе, пересборка | оставлен → Traps 3 (команда — root Commands) |
| Как проверить: файлы тестов | оставлен → Tests: ссылка на строку `worker/` таблицы `tests/CLAUDE.md` (там те же файлы) + `test_extraction_step.py` (в строке таблицы его нет) |
| Как проверить: логи `docker compose logs worker` | убран: повтор root Commands (логи) |

### `docs/` (3923 → 1634)
| Старый раздел / пункт | Решение |
|---|---|
| Точки входа: `docs/architecture/`, оглавление, только нужная тема; RECIPES | оставлен → Entry points 1 |
| Точки входа: CHECKLIST, DEPLOY — для людей | оставлен → Entry points 2 |
| Точки входа: requests, spec, `STATUS.md` и планы | оставлен → Entry points 3 |
| (новое) Языковая политика «Общих решений» | добавлен → Language (полный перечень + дословные русские строки, grep перед правкой); root Hard rules 12 ссылается сюда |
| Инв.: порядок истины, противоречие → стоп | оставлен → Invariants 1 |
| Инв.: документация — часть задачи | убран: повтор root Workflow 3 |
| Инв.: жизненный цикл задания | оставлен → Invariants 2 |
| Инв.: текущее состояние, удалённое — только со следом в базе/окружении | оставлен → Invariants 3 |
| Инв.: тексты на русском; имена из кода в обратных кавычках; пути от корня | «на русском» → заменён Language; остальное оставлен → Invariants 4 |
| Инв.: устаревающие числа не пишутся, константы — рядом с именем | оставлен → Invariants 4 |
| Ловушка: что проверяет `tests/test_docs.py` (пути, шаблоны, миграции, таблица тестов, оглавление) | оставлен → Guard (+ `Latest migration` в `core/db/migrations/CLAUDE.md`, CLAUDE.md в каждой папке — сверено с тестом); «добавил тему — поправь оглавление» → «contents links» |
| Ловушка: тест читает документы из образа, нужна пересборка | заменён → Guard: «runs in `dev`, no rebuild» (репозиторий примонтирован) |
| Ловушка: постановки — снимок замысла, не переписываются | оставлен → Invariants 3 |
| Ловушка: тема и CLAUDE.md не дублируют | оставлен → Invariants 5 |
| Как проверить: команда в `web` после пересборки | убран: команда — root Commands (`dev`); «no rebuild» → Guard |

### `docs/ARCHITECTURE.md` (127780)
1.1 — разрезание дословно (`## X` → `# X`, −1 байт на файл); столбец «Перевод» заполняет подзадача, переводящая тему.

| Старый раздел (байт) | 1.1 | Перевод |
|---|---|---|
| Вступление (947) | перенесён → `docs/architecture/README.md`; заголовок английский, строка с `grep … docs/ARCHITECTURE.md` → «оглавление ниже», + `## Contents` | 3.6: переведён (2320 → 2078); «корневой `CLAUDE.md`, «Где что читать»» → root `CLAUDE.md` Map and Workflow; строки оглавления `data-flow.md`, `settings.md`, `migrations.md` дополнены по новым разделам тем (Extraction details/страницы, `/settings`, индексы и ключи) |
| Поток данных (7747) | перенесён → `docs/architecture/data-flow.md` | 3.4: русская часть переведена и слита с английскими разделами 2.4/3.1 (файл 18528 → 16335); порядок: таблица шагов → Rules → Admin pages for stories and questions → Extraction details (без изменений). Таблица: перечни функций в ячейках (`build_link_input`, `parse_links`, `apply_links`, функции `gold.py`, `stats.py`, `store.py`) убраны: есть в grep; длинные ячейки страниц сюжетов и вопросов → раздел Admin pages (порядок `last_seen_at` убыв., матрица, 404, фильтры `open`/`due`/`resolved`, `самые спорные`), полный список действий — `docs/architecture/digests-forecasts-drafts.md`; лимиты `forecast_link`/`outcome_hint` → Rules (+ ссылка на тему тика); подробности эталона (кнопка `В эталон`) — уже в Extraction details. Русские литералы `Разработчик`, `самые спорные` сверены grep |
| Статусы каналов и постов (6580) | перенесён → `docs/architecture/statuses.md` | 3.4: переведён (→ 4442); обе таблицы переходов сохранены построчно, значения статусов дословно (сверены с `CHANNEL_STATUSES`/`POST_STATUSES`), имена функций сверены grep; `Быстрый анализ` — литерал. Длинная ячейка `done` → `new` разбита: подробности версии текста — пункт под таблицей; + ссылка на `docs/architecture/telegram.md` (курсоры, условный `UPDATE`). Абзац о копии извлечения у повтора: условия выбора оставлены, состав копии — убран: повтор `docs/architecture/data-flow.md`, Reposts; «оригинал `skipped`/`error` — обычным путём» уточнено по коду `reuse.py`: «оригинал без текущего извлечения». Абзац о цитатах: правило «без `quote_ok` — ни в прогнозы, ни в сводку, ни в черновик» оставлено, пороги и отрицания — убраны: повтор data-flow, Quotes |
| Тик воркера (9080) | перенесён → `docs/architecture/worker-tick.md` | 3.4: переведён (→ 6114), разбит на Startup and loop, Order, Heartbeat and container health, Limits per tick, `run_llm_steps`, `record_status`; длинные пункты разбиты (строки ≤ 300). Пункт 1 (сбор): порядок, коды без подключения, смена аккаунта со следующего тика, пачка истории у только что разобранных, FloodWait — оставлены; подробности повторного обхода (`recheck_window_days`, `fetch_by_ids`, `deleted_at`, `last_recheck_at` у дочитавшего канала), `not_authorized` от сервера → `error`, `last_check_at`/`me`, сон `seconds + 5 с` и 2 повтора — убраны: повтор `docs/architecture/telegram.md` (Collector client, Collection tick). «правило 5» → root Hard rules 5; «раздел «Шлюз LLM»» / «Состояние системы» / «Telegram: аккаунты…» → пути тем. Добавлено по коду: `configure_logging` и `warn_if_fallback_key` при старте, `HEALTHCHECK_TIMEOUT` |
| Шлюз LLM (17321) | перенесён → `docs/architecture/llm-gateway.md` | 1.4: переведён целиком (→ 17291), разбит на Model choice, Trial runs and model comparison, `call_llm`, Output limit, Budget, Acceptable overspend, Recording and commit, Purposes, Exceptions (+ Reactions by caller), Registry, Cost estimate and statistics; таблица исключений разделена на «исключение → когда → `llm_usage`» и «исключение × вызывающий → реакция» (строки ≤ 300); «больше не читает» → «ключи остаются в `settings`, шлюз их не читает»; «`BASE_PURPOSE` и `fallback_cost` не менялись» → текущее состояние (нет записи, `FALLBACK_COST_EXTRACTION`); «см. «Тик воркера»» → `docs/architecture/worker-tick.md`; добавлены подробности из `core/llm_gateway/` (см. его таблицу); в `docs/CHECKLIST.md` имя раздела рядом с путём «Допустимый перерасход» → «Acceptable overspend» |
| Промпты и снимки (4443) | перенесён → `docs/architecture/prompts.md` | 3.2: переведён целиком (→ 11539), разбит на Versions, Snapshot and hash, Text, request and answer, Files by kind; длинный пункт о `build_prefix` разбит (строки ≤ 300); `worker/main.py` тоже зовёт `sync_prompts_at_startup` (сверено grep); добавлены подробности из `prompts/` (см. его таблицу) |
| Метрики и версии (5854) | перенесён → `docs/architecture/metrics.md` | 1.3: переведён целиком (→ 6189), разбит на Versions, Scope, Where values come from, Backfill runs, Aggregates; ссылка «раздел «Шлюз LLM»» → `docs/architecture/llm-gateway.md`; добавлены подробности из `core/metrics/` (см. его таблицу) |
| Настройки (таблица settings) (11695) | перенесён → `docs/architecture/settings.md` | 3.5: переведён и слит с английским разделом Admin page `/settings` из 3.1 (файл 12956 → 10091); таблица ключей разделена на две: «ключ → смысл → умолчание» и «ключ → кто читает → кто пишет» (строки ≤ 300); длинные ячейки (`llm_routes` с `ROUTE_KEYS`, `confidence_scale` с `recompute_probabilities`, флаги платных шагов `get_setting(…, False) is True`, `topics` с `load_topics`/`parse_topics`/`TOPIC_CODE_RE`) → раздел Key details; подробности `STEP_TOGGLES`/`enabled`/`spent_by_purpose` у трёх флагов — убраны из таблицы: повтор раздела Admin page; «Шлюз LLM», «Состояние системы», «Сводки…», «Telegram…», «Срочные уведомления» → пути тем. Ключи и читатели сверены grep `get_setting(`/`set_setting(`/`_KEY =` по `core/ web/ worker/`: добавлены читатели `core/alerts.py` (`monthly_limit_usd`), `web/routes/dev.py` (`env_import`), `web/routes/settings.py` (`roles`, `schools`, `sides`, флаги, `topics`), писатель `save_routes` (`llm_routes`), функции `import_from_env`, `llm_routes`; `web/templating.py` у `reserve_usd` убран (не читает). Правила (группы через `apply`, новый ключ, нарушение `_roles`, нет секретов) — оставлены → Rules. Литералы `Такой стороны нет в настройках.`, `не задана`, `Стороны`, `Платные шаги` сверены grep |
| Сводки, профиль, прогнозы, черновики (37862) | перенесён → `docs/architecture/digests-forecasts-drafts.md` | 2.7: русская часть переведена и слита с английскими разделами 2.1/2.5/2.6 (файл 69852 → 44049); порядок Digest → Channel quick analysis and profile → Forecasts → Forecasts: rating and calibration → Questions → Drafts → Publishing → Bot API. Вводная: «внутренности `core/digest/`, `core/profile/` — в их CLAUDE.md» → «подробности этих папок здесь, в CLAUDE.md — правила правки»; ссылка на `worker/CLAUDE.md` убрана (есть в root Map); «Остальные ошибки шлюза — раздел «Шлюз LLM»» → путь `docs/architecture/llm-gateway.md`. Абзац «Сводка» — убран: повтор разделов Digest (2.6) по каждому пункту; недостававшее добавлено: `Ждут следующей сводки: N` (Digest: input), блок `Сходятся стороны` и ссылка `Сюжет целиком` (Digest: build and cleaning), «связь только `posts.digest_id`», кнопка `Построить сейчас`. Профиль (строки 17–18) слит с Channel profile details в один раздел (выбор каналов шагами, поля `suggestion`, `no_sample`, `error`/`failed_at`, `Повторить анализ`, `Пересчитать`, `review` → `backfill`). Прогнозы — переведены полностью, рейтинг и калибровка — отдельный раздел (длинный пункт разбит, строки ≤ 300); пункты «Rating» и `carry_outcomes` из Questions: stats слиты туда (повтор). Абзац «Вопросы» — убран: повтор разделов Questions (2.5); недостававшее добавлено: вводная модели вопроса (Questions: store), `QUESTION_EDGE_KINDS`/`QUESTION_EDGE_STATUSES` и уникальность рёбер (Questions: graph), `prompts/forecast_link_v2.md` сам не активируется, `Противоречий не найдено`, `самые спорные`, `Платные шаги`; раздел author actions расширен до «pages and author actions» (`GET /questions`, страница вопроса, 404/303/`HX-Redirect`, `hx-confirm`, `/questions/edges`, ручное ребро, граф, `Следствия`, `Подсказка исхода`, `есть подсказка`). Черновики/публикация/Bot API — переведены полностью, разбиты на три раздела; «находка 6.3», «как раньше», «миграция 0015/0023» — убраны: история. Русские литералы оставлены в обратных кавычках (сверены grep по `web/`, `core/`, `tests/`). Строка оглавления `docs/architecture/README.md` не менялась (описание прежнее) |
| Telegram: аккаунты, боты, цели (6631) | перенесён → `docs/architecture/telegram.md` | 2.3: переведён целиком (→ 16606 вместе с collector), разбит на Tables and rules, Encryption key and rekey, Import from `.env`, Account login; длинные пункты разбиты на несколько (строки ≤ 300); регулярка `BOT_TOKEN_RE` сверена с кодом (без `^…$`, `fullmatch`); «странице «Состояние системы»» → блок на `/settings`; добавлены разделы Collector client, Collection tick, Saving posts, Origins, Channel queue из `core/collector/` (см. его таблицу); строка темы в `docs/architecture/README.md` дополнена «collector» |
| Состояние системы (5916) | перенесён → `docs/architecture/system-state.md` | 3.5: переведён (→ 4465), разбит на Fields, Codes, Rules; длинные пункты (поля, `redact`, коды) разбиты (строки ≤ 300); «по таблицам P5», «`notify_chat` убран», «`no_credentials` и `no_session` убраны», «имя поля прежнее» → текущее состояние (история; «старый статус без полей показывает `не задан`» оставлен); «300 символов» → `ERROR_TEXT_LIMIT` (300), сверено с кодом. Все поля, правила `redact`/`known_secrets`/`_secret_values`, `last_error`, баннер `WORKER_STALE` — оставлены. Литералы `Ключ шифрования секретов`, `Посты без сводки за 7 дней`, `Диск`, `Размер базы`, `свободно N% (M ГБ)`, `задан`/`не задан`, `Воркер не работает`, `модель не готова (нет ключа или выключена)`, `Разработчик`, `Модели LLM` сверены grep |
| Срочные уведомления (2937) | перенесён → `docs/architecture/alerts.md` | 3.5: переведён (→ 2347); длинный абзац о событиях → таблица Events (событие → когда плохо → `sig`/тексты), anti-spam и маршрут → Rules; «первые 100 символов» → `STEP_SIG_TEXT_LIMIT` (100), сверено с кодом; «подзадача 4.3» → убрана (история), коммитит вызывающий `worker/main.py`; «`alerts_state` только после успешной отправки» (из таблицы settings) — продублировано правилом. Тексты уведомлений — литералами, сверены grep по `core/alerts.py`, `tests/test_alerts.py` |
| Защита админки (1181) | перенесён → `docs/architecture/admin-security.md` | 3.1: переведён целиком (→ 2406), разбит на Host, Origin, headers; Listen address; Secrets on pages; Tests; «правило 9» → root Hard rules 9; «по-прежнему» убрано (история); добавлены из `web/` (см. его таблицу): 403 текстом `FORBIDDEN_TEXT`, имена `LOCAL_HOSTS`/`SECURITY_HEADERS`, `ADMIN_URL` вместо обхода, порт `127.0.0.1:8000:8000` и `0.0.0.0` внутри, показ секретов `/dev` и `/llm`, поле ключа `type="password"`; 3.2: + разделы MCP server: read-only role, MCP tools, MCP tests из `mcp_server/` (см. его таблицу), заголовок → «Admin and MCP protection» |
| Миграции (9586) | перенесён → `docs/architecture/migrations.md` | 2.2: переведён целиком (→ 11449); заголовок таблицы английский, длинные строки таблицы разбиты на строки-продолжения `\| \| \| …` (строки ≤ 300); «как писать новую миграцию» → `core/db/migrations/CLAUDE.md`; добавлены разделы Idempotency indexes и Foreign keys and checks из `core/db/` (см. его таблицу) |

### `docs/RECIPES.md` (10197 → 7460)
Все 12 рецептов переведены, нумерация сохранена (на номера ссылаются `core/CLAUDE.md` 8, `core/db/CLAUDE.md` 2, `worker/CLAUDE.md` 4). Имена из кода сверены grep по `core/ web/ worker/ mcp_server/ tests/`.

| Старый раздел / пункт | Решение |
|---|---|
| Вступление: чек-листы, «подробности — в `CLAUDE.md` папки», `/task` раскладывает, исполнитель сверяется, без рецепта — не нужен | оставлен → вступление (+ «или тема») |
| 1. Таблица или колонка: 5 пунктов (миграция + модель, тесты `test_models.py`, последняя миграция и строка темы migrations, `READER_TABLES`, секрет → 8) | оставлен → 1, все 5 пунктов |
| 2. Новый статус: 4 пункта (`*_STATUSES` + `ck_*`, `downgrade`; `STATUS_TONES`/`STATUS_LABELS`; тема statuses; выборки и `nav_counts`) | оставлен → 2, все 4 пункта |
| 3. Ключ `settings`: 4 пункта (`get_setting`/`set_setting`, миграция `ON CONFLICT`, строка темы settings, без секретов) | оставлен → 3, все 4; длинная строка 1 разбита на два предложения (≤ 300) |
| 4. Задача LLM и шаг воркера: 8 пунктов (`MAX_TOKENS`, `ROUTE_KEYS`/`ROUTE_LABELS`, `BASE_PURPOSE` + `model_choices`/`trial_llm`, `fallback_cost`, «JSON» и сверка ссылок, порядок вызова/`MAX_ATTEMPTS`/отказ, `LLM_STEPS`/`STEP_ROUTES`, темы llm-gateway и worker-tick) | оставлен → 4, все 8 |
| 5. Вид промпта: 4 пункта (`PROMPT_KINDS` + `ck_prompts_kind`, файл `_v1.md`, `KIND_LABELS`, вместе с 4) | оставлен → 5, все 4; + ссылка `docs/architecture/prompts.md` |
| 6. Страница админки: 6 пунктов (роутер, меню и `IMPLEMENTED`, шаблон и `_ui.html`, страницы > 50 строк, тесты, без `app.js`) | оставлен → 6, все 6; + ссылки `web/routes/CLAUDE.md`, `web/templates/CLAUDE.md`, `docs/architecture/admin-security.md` (Origin) |
| 7. Платное действие: 4 пункта (`def` и `LlmDep`, `estimate_cost` + `.paid`, исключения → rollback и 400, тест отказа бюджета) | оставлен → 7, все 4; + ссылки `web/routes/CLAUDE.md`, `docs/architecture/llm-gateway.md` |
| 8. Новый секрет: 5 пунктов (окружение; база `*_enc`, `redact`, `_TARGETS`; шаблоны; исключения и логи; тест `assert_no_secrets`) | оставлен → 8; пункт «из базы» разбит на два (≤ 300), + ссылки `docs/architecture/telegram.md`, `docs/architecture/system-state.md`; «правило 2 корневого» → root Hard rules 2 |
| 9. Инструмент MCP: 4 пункта (`queries.py` + обёртка с русским описанием, `TOOL_NAMES` и счётчик, `READER_TABLES` и перезапуск `web`, тест) | оставлен → 9, все 4; + ссылка `docs/architecture/admin-security.md` |
| 10. Зависимость: 3 пункта (только с разрешения, `pyproject.toml` + `constraints.txt` и запись в CLAUDE.md/«Стек», пересборка) | оставлен → 10, все 3; «Стек» → root Stack, «правило 4» → root Hard rules 4; + «root Commands, also the `dev` profile» (пересборка `dev` — в root Commands) |
| 11. Срочное уведомление: 4 пункта (`EVENTS`/`EVENT_PATH`/`evaluate`/`RECOVERY_TEXTS`, стабильный `sig`, текст 1–3 строки по-русски, тема alerts и тест) | оставлен → 11, все 4 |
| 12. Переменная окружения: 3 пункта (`core/config.py` + `.env.example` + правило 2, `environment` сервиса `mcp`, секрет → 8 и CHECKLIST/DEPLOY) | оставлен → 12, все 3 |
