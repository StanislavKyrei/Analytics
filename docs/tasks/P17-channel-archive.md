# P17 — Каналы: пауза и архив из списка, «спящие» каналы не тратят LLM
Ветка: task/P17-channel-archive

## Цель
Канал можно поставить на паузу, возобновить, убрать в архив и вернуть прямо из списка `/channels` (HTMX, обновляется только строка) и из карточки. Канал на паузе, в архиве или отклонённый не опрашивается и не попадает ни в один платный шаг воркера; собранная история остаётся видна и участвует в вопросах, рейтинге, калибровке. Удаления нет.

## Контекст
- Корневой `CLAUDE.md`; `docs/RECIPES.md` п.1 (колонка/таблица), п.2 (новый статус), п.6 (страница админки).
- Темы: `docs/architecture/statuses.md`, `worker-tick.md`, `digests.md`, `questions-forecasts.md`, `metrics.md`, `admin-security.md`, `migrations.md`.
- P16 в репозитории нет (нет ветки, плана, коммитов): сейчас paused извлекается (`statuses.md`: «paused … its collected posts are still extracted»). По решению автора P16-поведение делается здесь же.
- Код: `core/db/models.py` (`CHANNEL_STATUSES`, `uq_channels_username_live` с `status <> 'rejected'`), `core/collector/channels.py` (`queue_channel`, `approve_review`, `reject_review`), `web/routes/channels.py` (`channel_pause`, `channel_resume`, `history_finished`, `_render_list`), `web/templating.py` (`STATUS_LABELS`, `STATUS_TONES`, `nav_counts`), `web/templates/channels.html`, `channel.html`, `web/security.py` (middleware: Origin для всех POST).
- Платные фильтры сейчас `!= "rejected"`: `core/extraction/step.py` `_live_posts`; `core/questions/candidates.py` `pending_forecasts`; `core/metrics/runs.py` `applicable_channel_ids`, `_remaining_posts` (без фильтра); `core/digest/input.py` `collect_input`, `expired_without_digest` (без фильтра); `core/digest/theses.py` `_story_claims` (без фильтра). Сбор (`run_tick`) берёт только `new`/`backfill`/`active`; `profile_step` — только `active`; `quick_analysis_step` — только `review`.

## Общие решения
- Новый статус `archived`: `CHANNEL_STATUSES = ("new","review","backfill","active","paused","archived","rejected")`. Миграция `0025_channel_archived.py` пересоздаёт `ck_channels_status` (образец `0015_draft_publishing.py`); `downgrade`: `archived` → `paused`. `STATUS_LABELS["archived"] = "архив"`, `STATUS_TONES["archived"] = "muted"`.
- Константа в `core/db/models.py`: `CHANNEL_IDLE_STATUSES = ("paused", "archived", "rejected")` — посты таких каналов не идут ни в один платный шаг воркера. Фильтр: `Channel.status.notin_(CHANNEL_IDLE_STATUSES)`.
- «Живой» канал для уникальности @username и `tg_id` остаётся `status <> 'rejected'`: архивный — живой, индекс `uq_channels_username_live` не меняется.
- Переходы — в `core/collector/channels.py`, по образцу `reject_review` (только `flush`, `ValueError` с русским текстом на недопустимый переход, коммит в роуте):
  | функция | из | в |
  |---|---|---|
  | `pause_channel` | backfill, active | paused |
  | `resume_channel` | paused | active, если `history_finished`, иначе backfill |
  | `archive_channel` | review, backfill, active, paused | archived |
  | `unarchive_channel` | archived | paused; если `analyze_only` (архивирован из review, история не выбиралась) — review |
  `history_finished` переезжает из `web/routes/channels.py` в `core/collector/channels.py` (роут импортирует).
- Роуты `POST /channels/{id}/pause|resume|archive|unarchive`: `HX-Request` → partial `_channel_row.html` (200; недопустимый переход → `rollback`, 400 та же строка с `p.status.fail`); обычная форма → 303 на `next` (`_safe_next`), недопустимый → 400 со страницей списка и ошибкой. Неизвестный id → 404. Origin проверяет middleware `web/security.py`.
- Кнопки: partial `_channel_actions.html` (переменные `ch`, `htmx`): «Пауза» (backfill/active), «Возобновить» (paused), «В архив» (review/backfill/active/paused; `hx-confirm` «Канал перестанет собираться и анализироваться. Данные сохранятся» и в строке, и в форме карточки — htmx подключён на всех страницах), «Из архива» (archived). В строке `htmx=true` (`hx-post`, `hx-target="closest tr"`, `hx-swap="outerHTML"`), в карточке — форма с `next=/channels/{id}`.
- Строка списка: `_channel_row.html` (`<tr>` из `channels.html`, переменная `item`); данные строки — функция `_list_item(session, channel, costs)` в `web/routes/channels.py`, общая для списка и HTMX-ответа.
- Вкладки: `GET /channels?tab=work|archive|rejected` (`Literal`, по умолчанию `work`; неизвестное → 422). work = new, review, backfill, active, paused; archive = archived; rejected = rejected. Счётчики — один `GROUP BY status`. `nav_counts` уже считает только `review` — тест, что архив не считается.
- Повторное добавление @username архивного канала: `queue_channel` возвращает его (`created=False`), `channels_add` пишет «Канал @x в архиве» со ссылкой `/channels/{id}` (поле контекста `existing`, ссылка строится в шаблоне, не HTML в строке).

## Допущения
- P16 («пауза не тратит LLM») делается в P17 через `CHANNEL_IDLE_STATUSES` (решение автора).
- `unarchive_channel` для канала с `analyze_only=true` возвращает `review`, а не `paused`: у него нет `backfill_since`, «Возобновить» отправило бы его в загрузку без периода.
- `new` в архив не уходит (идёт разрешение воркером) — 400, как в запросе.
- Существующее поведение pause/resume меняется: недопустимый переход теперь 400, а не тихий 303 (тест `test_pause_ignores_other_statuses_and_unsafe_next` переписывается).
- Ручные платные действия автора (пробные прогоны на `/prompts`, `/metrics`, повтор извлечения поста) для архивного канала остаются доступны: это не шаги воркера, у них своя цена и подтверждение. Списки каналов для просмотра истории (`/forecasts`, графики метрик, MCP) архивные показывают.
- Пересчёт метрики по истории (`metric_runs`) пропускает спящие каналы и при явном выборе; список каналов в форме пересчёта их не показывает.
- После HTMX-действия строка остаётся во вкладке до перезагрузки (показывает новый статус и кнопки).
- Посты, извлечённые до паузы и не попавшие в сводку, после возобновления идут в сводку, если не старше `MAX_AGE`.

## Чего не делать
Удаление каналов и данных; массовые действия; новые зависимости; изменение индекса `uq_channels_username_live`; изменения `outcome_hint_step` (вопрос, а не канал: архивные посты — доказательства из истории).

## Пункт 1. Статус `archived`; спящие каналы не идут в платные шаги
Результат: статус в базе и UI-метках, переходы в core с тестами, все платные шаги и сбор пропускают paused/archived/rejected. | Проверка пункта: полный набор тестов и ruff зелёные; миграция применяется и откатывается.

- [x] 1.1 Статус `archived` и константа спящих статусов
  Файлы: `core/db/models.py`, `core/db/migrations/versions/0025_channel_archived.py`, `web/templating.py`, `tests/test_models.py` | Что сделать: по «Общим решениям»: `CHANNEL_STATUSES`, `CHANNEL_IDLE_STATUSES`, миграция с `downgrade` (archived → paused), метка «архив», тон `muted`; тесты: check принимает `archived`, архивный блокирует второй канал с тем же username (индекс), downgrade переводит в `paused`.
  Образец: `0015_draft_publishing.py`; тесты `test_channel_status_check`, `test_channel_username_reusable_after_reject`, `test_migration_0011_downgrades_to_0010` | Рецепт: 1, 2
  Читать: `core/db/migrations/CLAUDE.md`, `docs/architecture/migrations.md`, `docs/architecture/statuses.md`
  Готово, когда: `tests/test_models.py`, `tests/test_web_ui.py -k tone` зелёные, `alembic upgrade head` в `web` проходит | Документация: `core/db/migrations/CLAUDE.md` (последняя миграция), `migrations.md` (строка, 3 последние), `statuses.md` (список статусов)

- [x] 1.2 Переходы в core
  Файлы: `core/collector/channels.py`, `web/routes/channels.py` (только импорт `history_finished`), `tests/test_channels.py` | Что сделать: `pause_channel`, `resume_channel`, `archive_channel`, `unarchive_channel`, перенос `history_finished` — по таблице «Общих решений»; тесты каждого разрешённого и каждого запрещённого перехода (ValueError), resume → active/backfill, unarchive → paused/review; `queue_channel` с архивным username → `created=False`, та же строка. Роуты pause/resume пока не трогать.
  Образец: `reject_review` + его тест в `tests/test_channels.py` | Рецепт: 2 (переходы)
  Читать: `core/collector/CLAUDE.md`, `docs/architecture/statuses.md`
  Готово, когда: `pytest -q tests/test_channels.py` зелёный | Документация: `statuses.md` (таблица переходов, кто: core-функции), `core/collector/CLAUDE.md` (точки входа)

- [x] 1.3 Извлечение пропускает спящие каналы
  Файлы: `core/extraction/step.py`, `tests/test_extraction_step.py` | Что сделать: в `_live_posts` оба фильтра (`Channel`, `root_channel`) → `notin_(CHANNEL_IDLE_STATUSES)`; docstring. Тесты: посты paused и archived каналов не берутся, LLM не вызывается; репост оригинала из paused/archived канала не ждёт его.
  Образец: `test_rejected_channels_and_done_posts_are_left_alone`, `test_repost_of_original_in_rejected_channel_does_not_wait` | Рецепт: 2 (выборки)
  Читать: `core/extraction/CLAUDE.md`
  Готово, когда: `pytest -q tests/test_extraction_step.py` зелёный | Документация: `statuses.md` (строка про paused/rejected → спящие), `data-flow.md` если там упомянут фильтр

- [x] 1.4 Связка прогнозов и пересчёт метрик пропускают спящие каналы
  Файлы: `core/questions/candidates.py`, `core/metrics/runs.py`, `web/routes/metrics.py` (список каналов формы пересчёта, ~стр. 199), `tests/test_questions_candidates.py`, `tests/test_metric_runs.py` | Что сделать: `pending_forecasts` → `notin_`; `applicable_channel_ids` исключает спящие в обеих ветках; `_remaining_posts` дополнительно фильтрует посты спящих каналов (уже созданный прогон их пропускает); форма пересчёта не показывает спящие. Пробный прогон (`_trial_channels`) не трогать.
  Образец: `test_pending_skips_rejected_channels`; соседний тест `applicable_channel_ids` в `tests/test_metric_runs.py` | Рецепт: 2
  Читать: `core/questions/CLAUDE.md`, `core/metrics/CLAUDE.md`
  Готово, когда: оба тестовых файла и `tests/test_web_metrics.py` зелёные | Документация: `questions-forecasts.md`, `metrics.md` («все каналы» = не спящие)

- [x] 1.5 Сводка и тезисы без спящих каналов
  Файлы: `core/digest/input.py`, `core/digest/theses.py`, `tests/test_digest_input.py`, `tests/test_digest_theses.py` | Что сделать: join `Channel` и `notin_(CHANNEL_IDLE_STATUSES)` в `collect_input` (ветка без `digest`) и в `expired_without_digest` — одинаково (ловушка `core/digest/CLAUDE.md`); в `_story_claims` — то же. Пробный прогон по `digest=` не фильтровать. Тесты: пост archived/paused канала не входит во вход и не считается просроченным; утверждения из него не идут в тезисы.
  Образец: тесты `deleted_at`/`origin_post_id` в `tests/test_digest_input.py` | Рецепт: 2
  Читать: `core/digest/CLAUDE.md`, `docs/architecture/digests.md`
  Готово, когда: `tests/test_digest_*.py` зелёные | Документация: `digests.md` (условия входа), ловушка в `core/digest/CLAUDE.md`

- [x] 1.6 Сбор и профиль не трогают архивные; сверка всех выборок
  Файлы: `tests/test_worker_tasks.py`, `tests/test_profile.py`, `tests/test_profile_quick.py`, `docs/architecture/statuses.md`, `docs/architecture/worker-tick.md` | Что сделать: тесты: archived не разрешается, не дособирается, не опрашивается, не обходится повторно (`run_tick`, Telegram замокан, клиент не вызван), не идёт в `profile_step` и `quick_analysis_step` (LLM не вызван). Код сбора не меняется, если тест не упадёт. `grep -n "rejected\|status" core/ web/routes/ mcp_server/` — каждую выборку отнести к «платная → спящие исключены» или «история/живость → archived виден»; найденный пропуск исправить с тестом. В `statuses.md` — абзац «Спящие статусы» со списком мест.
  Образец: `test_unknown_username_is_rejected` (`tick`), соседние тесты `profile_step`/`quick_analysis_step` | Рецепт: 2 (все `WHERE status`)
  Читать: `core/collector/CLAUDE.md`, `docs/architecture/worker-tick.md`, `docs/architecture/telegram.md` (раздел сбора)
  Готово, когда: полный набор и ruff зелёные (корневой `CLAUDE.md` Commands) | Документация: `statuses.md`, `worker-tick.md`

## Пункт 2. Управление из списка `/channels`
Результат: кнопки по статусу в строке (HTMX) и в карточке, вкладки со счётчиками, сообщение «канал в архиве». | Проверка пункта: тесты интерфейса зелёные; на живой базе канал проходит пауза → возобновление → архив → возврат.

- [ ] 2.1 Роуты переходов и строка списка
  Файлы: `web/routes/channels.py`, `web/templates/_channel_row.html`, `web/templates/_channel_actions.html`, `web/templates/channels.html`, `tests/test_web_channels.py` | Что сделать: `_list_item`; строка `<tr>` вынести в `_channel_row.html`, кнопки — в `_channel_actions.html` (по «Общим решениям», `hx-confirm` у «В архив»); роуты pause/resume переписать на core-функции, добавить archive/unarchive; HTMX → строка, форма → 303, недопустимый → 400. Тесты: каждый роут (HTMX: 200 и `<tr` в ответе, статус в базе; форма: 303 на `next`, небезопасный `next` → `/channels`), 400 и статус не изменён (setup с `db.commit()`), 404, кнопки по каждому статусу, текст подтверждения, POST с чужим `Origin` → отказ.
  Образец: `channel_card_save` + `_channel_card.html` и его тест; `test_pause_and_resume_restore_backfill_or_active`; Origin-тест в `tests/test_web_security.py` | Рецепт: 6 (изменяющее действие)
  Читать: `web/routes/CLAUDE.md`, `web/templates/CLAUDE.md`, `docs/architecture/admin-security.md`
  Готово, когда: `pytest -q tests/test_web_channels.py tests/test_web_security.py` зелёные | Документация: `web/routes/CLAUDE.md` (переходы каналов: HTMX-строка)

- [ ] 2.2 Вкладки и счётчики
  Файлы: `web/routes/channels.py`, `web/templates/channels.html`, `tests/test_web_channels.py`, `tests/test_web_ui.py` (если нужно) | Что сделать: `tab: Literal[...]` в `channels_page`; `_render_list` фильтрует по вкладке, считает счётчики одним `GROUP BY`; вкладки ссылками `?tab=` с числами (макрос `ui.tabs` из `_ui.html`, если подходит, иначе ссылки в том же классе); блок `stats` — по вкладке «В работе»; пустая вкладка — `ui.empty`. Тесты: каналы во вкладках по статусам, счётчики, `tab=x` → 422, бейдж `nav_counts["/channels"]` не считает archived.
  Образец: вкладки `/questions` (`web/routes/questions.py`, `_page_url`) | Рецепт: 6
  Читать: `web/templates/CLAUDE.md`, `web/templates/_ui.html` (макрос `tabs`)
  Готово, когда: `pytest -q tests/test_web_channels.py tests/test_web_ui.py` зелёные | Документация: нет

- [ ] 2.3 Карточка канала и «канал в архиве» при добавлении
  Файлы: `web/templates/channel.html`, `web/routes/channels.py`, `web/templates/channels.html`, `tests/test_web_channels.py` | Что сделать: в шапке `channel.html` вместо двух форм — `_channel_actions.html` (`htmx=false`, `next=/channels/{id}`); страницы канала и его постов открываются для archived. В `channels_add`: существующий канал `archived` → сообщение «Канал @x в архиве» со ссылкой на `/channels/{id}` (ссылка в шаблоне). Тесты: кнопки в карточке по статусам, страница archived открывается (200), повторное добавление архивного → сообщение со ссылкой, новой строки нет.
  Образец: `test_buttons_follow_status`; тест повторного добавления в `tests/test_web_channels.py` (`уже добавлен`) | Рецепт: 6
  Читать: `web/templates/CLAUDE.md`
  Готово, когда: `pytest -q tests/test_web_channels.py`, полный набор и ruff зелёные | Документация: `docs/CHECKLIST.md` — строка в «Первом запуске»: неудачный канал — «В архив»

- [ ] 2.4 **СТОП**: проверка автором на живой базе
  Файлы: нет | Что сделать: `docker compose up -d --build`; автор в `/channels` на одном канале: «Пауза» → «Возобновить» → «В архив» (подтверждение) → вкладка «Архив» → «Из архива» → «Возобновить»; строка меняется без перезагрузки; после 1–2 тиков у архивного канала не меняется `last_polled_at` и нет новых строк `llm_usage` по его постам (проверка через `SessionLocal` в `web`, только чтение).
  Образец: образца нет | Рецепт: нет
  Читать: нет
  Готово, когда: автор подтвердил | Документация: нет

## Готово, когда (весь план)
Полный набор тестов и ruff зелёные (корневой `CLAUDE.md` Commands); миграции применяются на чистой базе и `0025` откатывается; `git diff` сверен с Hard rules и инвариантами; автор подтвердил 2.4; `docs/architecture/statuses.md`, `web/routes/CLAUDE.md`, `core/collector/CLAUDE.md`, `docs/CHECKLIST.md` обновлены.

## Отчёт
(после пункта и в конце: подзадачи → коммиты, проверено, упрощено, сомнения)
