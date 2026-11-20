# P18 — подписка аккаунта-коллектора на каналы (публичные и закрытые)
Ветка: task/P18-subscriptions

## Цель
Добавлять канал по @username или ссылке, в том числе по инвайту закрытого канала; активный аккаунт подписан на каждый канал в работе, а в архиве или отклонённый канал он покидает. Состояние подписки видно в админке. Telegram по-прежнему только читается, разрешены ровно 4 записывающих вызова.

## Контекст
- Постановка: `docs/requests/P18-subscriptions.md` (решения там — обязательны).
- Корневой `CLAUDE.md` (Hard rules 5 переписывается), `core/collector/CLAUDE.md`, `docs/architecture/telegram.md`, `statuses.md`, `worker-tick.md`, `settings.md`, `alerts.md`, `system-state.md`, `migrations.md`, `admin-security.md`.
- Код: `core/collector/telegram.py` (`TelegramCollector`, `_request`, `_entity`), `core/collector/worker_tasks.py` (`run_tick`, `_fetch_info`, `resolve_step`, `_require_username`), `core/collector/channels.py` (переходы, `queue_channel`, `normalize_username`), `core/collector/store.py` (`post_url`), `core/secrets_box.py`, `core/secrets_rekey.py` (`_TARGETS`), `core/telegram_setup.py` (`known_secrets`, `active_account`), `core/alerts.py`, `web/routes/channels.py`, `web/routes/settings.py` (`system_state`), `web/templating.py`, `mcp_server/db_role.py` (`READER_TABLES`).
- Telethon 1.42.0 (проверено в контейнере): `JoinChannelRequest`, `LeaveChannelRequest`, `ImportChatInviteRequest`, `CheckChatInviteRequest`, `ChatInviteAlready`/`ChatInvite`(`broadcast`, `request_needed`)/`ChatInvitePeek`, `InputPeerChannel`, ошибки `InviteHashExpiredError`, `InviteHashInvalidError`, `InviteHashEmptyError`, `InviteRequestSentError`, `ChannelsTooMuchError`, `ChannelPrivateError`, `UserAlreadyParticipantError`, `UserNotParticipantError`.

## Общие решения
**Миграция `0026_channel_subscription`**
- `channels.subscription` String NOT NULL default `'none'`, `ck_channels_subscription` IN `CHANNEL_SUBSCRIPTIONS` = (`none`, `want_join`, `joined`, `pending`, `want_leave`, `error`).
- `channels.subscription_error` Text (только фиксированные тексты ниже), `channels.subscription_at` timestamptz (время последнего вызова join/leave/check по каналу), `channels.subscribed_account_id` FK `tg_accounts.id` ON DELETE SET NULL, `channels.access_hash` BigInteger (от аккаунта, через который вступили/прочитали).
- Таблица `channel_invites`: `id` PK, `channel_id` FK `channels.id` ON DELETE CASCADE UNIQUE, `invite_enc` Text NOT NULL (хеш инвайта, `secrets_box`), `updated_at`. Отдельная таблица, потому что MCP читает `channels` целиком; `channel_invites` в `READER_TABLES` не входит.
- Глобальный UNIQUE `tg_id` (из `0002`, имя проверить инспектором) → частичный `uq_channels_tg_id_live` ON `tg_id` WHERE `status <> 'rejected'` (как у username; заодно лечит повторное добавление отклонённого канала).
- Данные: `subscription = 'want_join'` WHERE `status IN ('backfill','active','paused')`.

**Где нужна подписка** — `wants_subscription(ch)`: статус не `archived`/`rejected` и (закрытый — `username IS NULL` — или статус `backfill`/`active`/`paused`). Публичный `new`/`review` не подписан.

**Переходы `subscription`**
| Событие | Было → стало |
|---|---|
| закрытый добавлен (`queue_invite_channel`) | → `want_join` |
| `resolve_step` (публичный `new→backfill`), `approve_review` (публичный) | → `want_join` |
| `archive_channel`, `reject_review`, `_reject` | `joined`/`pending` → `want_leave`; `want_join`/`error` → `none` |
| `unarchive_channel` | если `wants_subscription` → `want_join` |
| «Повторить» в админке (+ новая ссылка) | `error` → `want_join` |
| воркер: вступил / уже участник | → `joined`, `subscribed_account_id`, `access_hash`, `tg_id` |
| воркер: заявка (`InviteRequestSentError`) | → `pending`; проверка инвайта раз в час: участник → `joined` |
| воркер: ошибка | → `error` + `subscription_error` |
| воркер: вышел / не был участником / подписан другой аккаунт | → `none`, `subscribed_account_id = NULL` |
| активный аккаунт сменился | `joined`/`pending` с другим `subscribed_account_id` у каналов, которым нужна подписка → `want_join` |
Пауза/возобновление подписку не меняют.

**Тексты `subscription_error`** (константы в `core/collector/subscriptions.py`):
`SUB_ERR_INVITE` `Инвайт-ссылка истекла или неверна — нужна новая ссылка`; `SUB_ERR_TOO_MANY` `У аккаунта слишком много каналов — отпишите его от лишних в Telegram`; `SUB_ERR_PRIVATE` `Канал закрыт для аккаунта (удалили или заблокировали)`; `SUB_ERR_NO_INVITE` `Ссылка не читается — вставьте её заново`; прочее — `Не удалось подписаться: <ИмяКласса>`.

**Модули**
- `core/collector/subscriptions.py` (без Telethon, его импортирует web): константы, тексты, `SubscriptionFailed(code, cls_name)` (коды `invite`, `too_many`, `private`, `other`), `ChannelRef(username, tg_id, access_hash)`, `parse_channel_ref(text) -> ("username", name) | ("invite", hash)` (`@name`, `t.me/name`, `https://t.me/name`, `t.me/+HASH`, `t.me/joinchat/HASH`; иначе `ValueError` с русским текстом), `save_invite`/`read_invite`, `wants_subscription`, `mark_join`/`mark_leave`, `retry_subscription`, `queue_invite_channel`, асинхронный `subscription_step` (коллектор передаётся параметром).
- `telegram.py`: методы чтения принимают `str | ChannelRef` (строка = username, публичные не ломаются); закрытый → `InputPeerChannel(tg_id, access_hash)`. 4 записывающих метода только через `_request`: `join_public(username)`, `check_invite(hash)`, `join_invite(hash)`, `leave(ref)`; результат — `dict` (`tg_id`, `access_hash`, `title`, `broadcast`, `member`); ошибки Telethon → `SubscriptionFailed`. `UserAlreadyParticipantError` → проверка инвайта; выход из канала, где не участник, → успех.
- `post_url(username, tg_msg_id, tg_id=None)`: закрытый → `https://t.me/c/<tg_id>/<msg_id>`.

**Лимит** (ключи `settings`, умолчания в коде читателя): `subscribe_per_tick` (1), `subscribe_per_hour` (20 — число каналов с `subscription_at >= now − 1 ч`). Каждый из 4 вызовов считается. Лимит исчерпан → очередь подписок не считается работой тика.

**Порядок в `run_tick`**: проверки аккаунта → перепривязка при смене аккаунта (без Telegram) → цикл подписок (`want_leave` первыми, затем `want_join`, затем проверки `pending`) → resolve/backfill/poll/recheck. Закрытые каналы читаются только при `subscription = 'joined'` и `subscribed_account_id` = активный; список `new` берётся после цикла подписок. `ChannelPrivateError` при чтении закрытого → `subscription = error`, `SUB_ERR_PRIVATE`.

## Допущения
- Закрытый канал при добавлении нельзя проверить на дубль (id неизвестен до вступления). Воркер после вступления находит `tg_id` у другой живой строки → новая строка `rejected` «Уже добавлен как …»; выходит из канала, только если ни одна другая строка с этим `tg_id` не держит подписку (`joined`/`pending`/`want_join`).
- Инвайт группы: `check_invite` → не `broadcast` → `rejected` «Это не канал (чат или группа)», без вступления.
- Подписка через старый аккаунт: воркер не может выйти чужим аккаунтом → `none`; на `/dev` подсказка, что старый аккаунт остаётся подписан.
- `pending` при архиве → `want_leave`: выход без членства считается успехом; если админ канала одобрит заявку позже, аккаунт останется в канале (отписка вручную).
- Лимит в час считается приближённо: по последнему вызову на канал.
- После сборки пункта 2 настоящий воркер начинает подписывать активный аккаунт на текущие каналы (по 1 за тик, до 20 в час) — так задумано в постановке.
- Черновик со ссылками `t.me/c/…`: на странице черновика предупреждение, ссылки не вырезаются.
- MCP `resolve_channel` по-прежнему ищет по username; закрытые доступны по id и в списках.
- `core/collector/cli.py add-channel` не меняется: `queue_channel` пропускает только username.

## Чего не делать
- Никаких отправок, реакций, чтения комментариев/чатов, вступления в группы, автоподписки на каналы из пересылок/упоминаний.
- Никаких записывающих вызовов Telegram, кроме 4 названных, и никаких в обход `_request`; веб не держит сессию.
- Без новых зависимостей, планировщиков, очередей; инвайт не показывать в админке, логах, `worker_status`, MCP, ошибках.

## Пункт 1. Схема, ядро подписки, секреты (без Telegram)
Результат: в базе есть состояние подписки и зашифрованные инвайты; переходы каналов в админке выставляют желаемое состояние; воркер пока ничего не делает с подписками. | Проверка пункта: полный набор тестов и lint зелёные, миграция применяется на чистой базе, `docker compose up -d --build`.
- [x] 1.1 Миграция 0026 и модели
  Файлы: `core/db/migrations/versions/0026_channel_subscription.py`, `core/db/models.py`, `tests/test_models.py`, `core/db/migrations/CLAUDE.md`, `docs/architecture/migrations.md` | Что сделать: всё из «Миграция 0026» в «Общих решениях»; `CHANNEL_SUBSCRIPTIONS`, модель `ChannelInvite`; `Index` `uq_channels_tg_id_live` в модели вместо `unique=True`. Downgrade: убрать колонки и таблицу, вернуть глобальный UNIQUE (сначала обнулить `tg_id` у `rejected`-дублей живой строки).
  Образец: `0025_channel_archived.py` + `test_migration_0025_downgrades_archived_to_paused`; `test_channel_tg_id_unique` (переписать под частичный индекс) | Рецепт: 1, 2 (константа + `ck_*`)
  Читать: `core/db/CLAUDE.md`, `core/db/migrations/CLAUDE.md`, `docs/architecture/migrations.md`
  Готово, когда: тесты `tests/test_models.py` (default `none`, CHECK, частичный tg_id: два `rejected` + один живой — можно, два живых — нельзя, `want_join` после миграции у `backfill/active/paused`, downgrade) и lint зелёные (корневой CLAUDE.md «Commands») | Документация: `core/db/migrations/CLAUDE.md`, `docs/architecture/migrations.md` (строка, убрать старейшую; индекс `uq_channels_tg_id_live` в таблице индексов)
- [x] 1.2 Модуль `core/collector/subscriptions.py`: ядро без Telegram
  Файлы: `core/collector/subscriptions.py`, `tests/test_subscriptions.py` | Что сделать: константы, тексты, `SubscriptionFailed`, `ChannelRef`, `parse_channel_ref`, `save_invite`/`read_invite` (через `core/secrets_box.py`; нечитаемый → `None`), `wants_subscription`, `mark_join(channel)`/`mark_leave(session, channel)` по таблице переходов (`mark_leave` учитывает другие строки с тем же `tg_id`), `retry_subscription(session, channel, invite_text=None)` (только из `error`; новая ссылка — только инвайт и только у закрытого, иначе `ValueError`), `queue_invite_channel(session, invite_hash, months, role, purpose, analyze_only)` (строка `new`, `username NULL`, `want_join`, инвайт сохранён). Только `flush`. Не импортировать `telegram.py`.
  Образец: `queue_channel`, `archive_channel` (`core/collector/channels.py`) + `tests/test_channels.py::test_archive_channel` | Рецепт: 8 (запись через `secrets_box`)
  Читать: «Общие решения» плана, `core/collector/channels.py`, `core/secrets_box.py`, `docs/architecture/telegram.md` (Tables and rules, Encryption)
  Готово, когда: `tests/test_subscriptions.py` (все формы ссылок и неверные, шифротекст в базе ≠ хеш, переходы, retry) и lint зелёные | Документация: `core/collector/CLAUDE.md` (Entry points)
- [x] 1.3 Подписка в переходах каналов
  Файлы: `core/collector/channels.py`, `tests/test_channels.py` | Что сделать: `approve_review` — публичный → `mark_join`; `reject_review`, `archive_channel` → `mark_leave`; `unarchive_channel` → `mark_join`, если `wants_subscription`; `pause`/`resume` не трогают подписку. `channels.py` по-прежнему без Telethon.
  Образец: `test_archive_channel`, `test_approve_review_moves_to_backfill` | Рецепт: нет
  Читать: «Переходы subscription» в плане, `core/collector/subscriptions.py`, `docs/architecture/statuses.md`
  Готово, когда: тесты `tests/test_channels.py` на каждую строку таблицы переходов админа (публичный и закрытый) и lint зелёные | Документация: `docs/architecture/statuses.md` — новый раздел «Подписка» с таблицей переходов
- [x] 1.4 Инвайт как секрет: rekey, redact, MCP
  Файлы: `core/secrets_rekey.py`, `core/telegram_setup.py`, `tests/test_secrets_rekey.py`, `tests/test_telegram_setup.py`, `tests/test_mcp_role.py` | Что сделать: `(ChannelInvite, "channel_invites", ("invite_enc",))` в `_TARGETS`; расшифрованные инвайты в `known_secrets` (нечитаемые пропускаются); тест, что `channel_invites` нет в `READER_TABLES`.
  Образец: `test_rekey_all_makes_secrets_readable_by_new_key`, `test_known_secrets`, `test_known_secrets_skips_unreadable` | Рецепт: 8 (`_TARGETS`, `known_secrets`)
  Читать: `core/secrets_rekey.py`, `core/telegram_setup.py` (`known_secrets`), `docs/architecture/telegram.md` (Encryption key and rekey), `docs/architecture/admin-security.md`
  Готово, когда: эти тесты, полный набор и lint зелёные; миграции применяются на чистой базе | Документация: `docs/architecture/telegram.md` (список колонок rekey), `docs/architecture/admin-security.md` (инвайты не читаются MCP)

## Пункт 2. Воркер: вступление, выход, заявки, закрытые каналы (Telegram замокан)
Результат: воркер подписывает/отписывает в пределах лимита, читает закрытые каналы по `tg_id + access_hash`, ошибки фиксирует в строке канала. | Проверка пункта: полный набор и lint зелёные, `docker compose up -d --build`; в логе воркера нет ошибок тика.
- [x] 2.1 Чтение по «ссылке на канал»
  Файлы: `core/collector/telegram.py`, `tests/test_telegram.py` | Что сделать: `_entity(ref: str | ChannelRef)`: строка или `ChannelRef` с username → `get_entity`; без username → `InputPeerChannel(tg_id, access_hash)` (без запроса); кеш по ключу username или `tg_id`. `get_channel_info`, `count_since`, `fetch_sample`, `iter_history`, `iter_new`, `fetch_by_ids` принимают `str | ChannelRef`; `get_channel_info` возвращает ещё `access_hash`. `ChannelPrivateError` при чтении → новое исключение `ChannelAccessLost` (без текста Telethon).
  Образец: `test_get_channel_info`, `test_fetch_by_ids_chunks_with_pauses`, `FakeClient` | Рецепт: нет
  Читать: `core/collector/subscriptions.py` (`ChannelRef`), `docs/architecture/telegram.md` (Collector client)
  Готово, когда: старые тесты `tests/test_telegram.py` без изменений и новые для закрытого `ChannelRef` и `ChannelAccessLost` зелёные; lint | Документация: `docs/architecture/telegram.md` (Collector client)
- [x] 2.2 Четыре записывающих вызова и Hard rule 5
  Файлы: `core/collector/telegram.py`, `tests/test_telegram.py`, `CLAUDE.md`, `core/collector/CLAUDE.md`, `docs/architecture/telegram.md` | Что сделать: `join_public`, `check_invite`, `join_invite`, `leave` (через `_request`) по «Модулям» из «Общих решений»; соответствие ошибок → `SubscriptionFailed`; `FloodWait` — как у чтения. Переписать Hard rule 5 по тексту постановки («Что меняется в правилах») в трёх документах; docstring модуля.
  Образец: `test_get_channel_info_unknown_username_is_channel_not_found` (`RaisingClient`), `test_flood_wait_over_threshold_raises_without_sleeping` | Рецепт: нет
  Читать: постановка, раздел «Что меняется в правилах»; `core/collector/subscriptions.py`
  Готово, когда: тесты на каждый вызов (успех, заявка, каждый класс ошибки, уже участник, выход без членства, длинный FloodWait → `FloodWaitTooLong`, пауза между запросами), lint зелёные; `grep` показывает, что новых `Request`, кроме 4, в `telegram.py` нет | Документация: корневой `CLAUDE.md` Hard rules 5, `core/collector/CLAUDE.md`, `docs/architecture/telegram.md`
- [x] 2.3 Закрытые каналы в сборе
  Файлы: `core/collector/worker_tasks.py`, `core/collector/store.py`, `tests/test_worker_tasks.py`, `tests/test_store.py` | Что сделать: `_require_username` → `_ref(channel)` (`ChannelRef`) во всех шагах; `_fetch_info` для закрытого обновляет `title`/`description`, но не трогает `username`; `resolve_step` публичного → `mark_join`; `_reject` → `mark_leave`; `post_url` с `tg_id` для закрытого; `save_posts` передаёт `tg_id`.
  Образец: `test_new_channel_is_resolved_and_starts_backfill`, `test_resolve_step_skips_analyze_only_channels` | Рецепт: нет
  Читать: `core/collector/subscriptions.py`, `docs/architecture/telegram.md` (Collection tick, Saving posts)
  Готово, когда: тесты (закрытый `joined` разрешается/догружается/опрашивается по `ChannelRef`; публичный после resolve — `want_join`; ссылки `t.me/c/…`) и lint зелёные | Документация: `docs/architecture/telegram.md`
- [x] 2.4 `subscription_step`: одна операция по одному каналу
  Файлы: `core/collector/subscriptions.py`, `tests/test_subscriptions.py`, `docs/architecture/settings.md` | Что сделать: `async subscription_step(session, collector, channel, account_id, now) -> str` (новое состояние): `want_join` публичного → `join_public`; закрытого → `read_invite` (`None` → `error` `SUB_ERR_NO_INVITE`) → `check_invite` (не канал → `rejected`; уже участник → `joined`) → `join_invite`; проверка дубля `tg_id` (Допущения); `pending` → `check_invite`; `want_leave` → `leave` (другой аккаунт → без вызова `none`). `SubscriptionFailed` → `error`; `subscription_at = now` после каждого вызова. Прочие исключения (сеть, `FloodWaitTooLong`) пробрасываются. Функции `subscription_limits(session)` и `due_subscription_ids(session, now)` (порядок и лимиты из «Общих решений»). Только `flush`.
  Образец: `resolve_step` (`worker_tasks.py`) + `test_new_channel_is_resolved_and_starts_backfill`; фейковый коллектор — простой класс в тесте | Рецепт: 3 (ключи `subscribe_per_tick`, `subscribe_per_hour`)
  Читать: «Общие решения» и «Допущения» плана, `core/collector/subscriptions.py`, `docs/architecture/settings.md`
  Готово, когда: тесты на каждую строку «воркер: …» таблицы переходов, дубль закрытого, инвайт группы, лимит в тик и в час, исключение сети не меняет состояние; lint | Документация: `docs/architecture/settings.md` (2 ключа)
- [x] 2.5 Подписки в `run_tick`
  Файлы: `core/collector/worker_tasks.py`, `tests/test_worker_tasks.py`, `docs/architecture/worker-tick.md`, `docs/architecture/telegram.md` | Что сделать: «Порядок в run_tick» из «Общих решений»: перепривязка при смене аккаунта; цикл подписок с commit по каналу, rollback + `errors` при сбое, `FloodWaitTooLong` → как в остальных циклах; очередь подписок (с учётом лимита) считается работой; закрытые читаются только `joined` текущим аккаунтом; `ChannelAccessLost` → `error` `SUB_ERR_PRIVATE`, commit, канал не ломает тик; `TickResult.subscribed` (число операций).
  Образец: `test_long_flood_wait_while_resolving_a_new_channel`, `test_archived_channels_are_not_resolved_backfilled_polled_or_rechecked` | Рецепт: нет
  Читать: `core/collector/worker_tasks.py` (`run_tick`), `core/collector/subscriptions.py`, `docs/architecture/worker-tick.md`
  Готово, когда: тесты (смена аккаунта → `want_join`; только подписки → соединение есть; лимит исчерпан и других дел нет → нет соединения; закрытый `new` после вступления разрешается в том же тике; длинный FloodWait на вступлении → `telegram_flood_until`; потеря доступа), полный набор и lint зелёные | Документация: `docs/architecture/worker-tick.md`, `docs/architecture/telegram.md`, `core/collector/CLAUDE.md`

## Пункт 3. Админка, алерт, живая проверка
Результат: канал добавляется по ссылке; в списке и карточке видна подписка с «Повторить»; состояние системы и алерт об ошибках подписки; автор проверил на живом аккаунте. | Проверка пункта: полный набор и lint зелёные, `docker compose up -d --build`, СТОП-проверка пройдена.
- [ ] 3.1 Форма добавления: @username или ссылка
  Файлы: `web/routes/channels.py`, `web/templates/channels.html`, `tests/test_web_channels.py` | Что сделать: `channels_add` → `parse_channel_ref`; username → `queue_channel` как сейчас; инвайт → `queue_invite_channel`, сообщение «Канал по ссылке добавлен, воркер подпишется и прочитает его»; неверный ввод → 400 с текстом; плейсхолдер «@channel или t.me/+…». Хеш инвайта не возвращается в форму при ошибке.
  Образец: `test_add_channel_queues_new_row_without_telegram`, `test_add_channel_already_exists` | Рецепт: 6 (изменяющее действие без `app.js`)
  Читать: `web/routes/CLAUDE.md`, `web/templates/CLAUDE.md`, `core/collector/subscriptions.py`
  Готово, когда: тесты (все 5 форм, неверный ввод 400, инвайт зашифрован, хеша нет в ответе — `assert_no_secrets` из `tests/test_web_dev.py`) и lint зелёные | Документация: `web/routes/CLAUDE.md`, если там описан `channels_add`
- [ ] 3.2 Бейдж «Подписка» и «Повторить»
  Файлы: `web/templating.py`, `web/templates/_channel_row.html`, `web/templates/channels.html`, `web/templates/channel.html`, `web/routes/channels.py`, `tests/test_web_channels.py`, `tests/test_web_ui.py` | Что сделать: `SUBSCRIPTION_LABELS` («нет», «подписываюсь…», «подписан», «заявка отправлена», «отписываюсь…», «ошибка: …») и `SUBSCRIPTION_TONES`; колонка в списке и строка в карточке; у закрытого «ссылка: задана / не читается» без значения; `POST /channels/{id}/subscription/retry` (поле `invite` необязательное, `type="password"` без `value`; HTMX → строка, форма → 303; `ValueError` → 400).
  Образец: `test_row_buttons_swap_the_row_and_archive_asks_to_confirm`, `_transition` в `web/routes/channels.py` | Рецепт: 6, 8 (шаблоны — только «задана»)
  Читать: `web/templates/_channel_actions.html`, `web/templates/CLAUDE.md`, `core/collector/subscriptions.py`
  Готово, когда: тесты (метка у каждого состояния, тест «у каждого состояния подписки есть тон», retry с новой ссылкой и без, retry не из `error` → 400, инвайта нет на страницах) и lint зелёные | Документация: `docs/architecture/statuses.md` (кто меняет `subscription` из админки)
- [ ] 3.3 Состояние системы и алерт `subscription`
  Файлы: `web/routes/settings.py`, `core/alerts.py`, `tests/test_web_settings.py`, `tests/test_alerts.py`, `docs/architecture/alerts.md`, `docs/architecture/system-state.md` | Что сделать: строка «Ошибки подписки на каналы: N» в `system_state` (живой запрос, тон `warn` при N > 0, ссылка на `/channels`); событие `subscription` в `EVENTS`, `EVENT_PATH` `/channels`, проверка в `evaluate` (`error` и `subscription_at <= now − 24 ч`), `sig` — отсортированные id каналов, `RECOVERY_TEXTS`; текст 1–3 строки без инвайтов.
  Образец: `_budget` + `test_budget_over_limit`; `test_system_block_shows_labels_and_hints` | Рецепт: 11
  Читать: `core/alerts.py`, `docs/architecture/alerts.md`, `docs/architecture/system-state.md`
  Готово, когда: тесты `ok → bad`, повтор без спама, `bad → ok`, ошибка младше суток не алертит; строка на `/settings`; lint | Документация: `docs/architecture/alerts.md`, `docs/architecture/system-state.md`
- [ ] 3.4 Подсказка на `/dev` и предупреждение в черновике
  Файлы: `web/templates/_dev_accounts.html` (или шаблон аккаунтов на `/dev`), `web/templates/draft.html`, `web/routes/drafts.py`, `tests/test_web_dev.py`, `tests/test_web_drafts.py` | Что сделать: при двух и более аккаунтах — подсказка «Подписки привязаны к активному аккаунту. При смене активного воркер подпишет новый на каналы в работе; старый останется подписан — отпишите его в приложении Telegram». В черновике со ссылкой `t.me/c/` — предупреждение «В тексте ссылки на закрытые каналы — читателям канала они не откроются».
  Образец: `test_create_from_story` (`tests/test_web_drafts.py`), соседние тесты страницы `/dev` | Рецепт: нет
  Читать: `web/templates/CLAUDE.md`, `docs/architecture/drafts-publishing.md`
  Готово, когда: тесты (подсказка есть/нет, предупреждение есть/нет), полный набор и lint зелёные; `docker compose up -d --build` | Документация: `docs/architecture/drafts-publishing.md` (одна строка)
- [ ] 3.5 **СТОП**: живая проверка автором
  Файлы: нет | Что сделать: автор на живом аккаунте добавляет 1 публичный и 1 закрытый канал (ссылка `t.me/+…`), ждёт «подписан» в `/channels` и видит подписку в приложении Telegram; закрытый канал разрешается, посты собираются, ссылки `t.me/c/…` открываются у участника; архивирует оба — подписка пропала в админке («нет») и в приложении. Старые каналы постепенно получают «подписан» (≤20 в час).
  Образец: образца нет | Рецепт: нет
  Читать: нет
  Готово, когда: автор подтвердил; найденные ошибки — отдельные подзадачи 3.6+ | Документация: нет

## Готово, когда (весь план)
- Полный набор тестов и lint зелёные, миграции применяются на чистой базе (корневой `CLAUDE.md` «Commands» и «Done when»); `docker compose up -d --build` выполнен.
- В `telegram.py` ровно 4 записывающих вызова, все через `_request`; Hard rule 5 переписан в корневом `CLAUDE.md`, `core/collector/CLAUDE.md`, `docs/architecture/telegram.md`.
- Инвайт нигде не показан: страницы, `worker_status`, логи, MCP (`channel_invites` вне `READER_TABLES`), тексты ошибок.
- `git diff main` проверен против Hard rules и инвариантов; СТОП 3.5 пройден.

## Отчёт
(после пункта и в конце: подзадачи → коммиты, проверено, упрощено, сомнения)
