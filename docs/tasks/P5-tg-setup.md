# P5 — раздел «Разработчик»: аккаунты Telegram, боты, каналы публикации и уведомления в базе

Ветка: task/P5-tg-setup

## Цель
Всё, что связано с Telegram (аккаунт-коллектор и его сессия, боты, каналы публикации, чаты уведомлений), живёт в базе — секреты зашифрованы — и меняется из раздела админки «Разработчик» (`/dev`) без перезапуска. Появляются срочные уведомления о сбоях. `.env` остаётся только для базы, DeepSeek и ключа шифрования; Telegram-переменные читаются один раз — при импорте.

## Контекст
- Постановка: `docs/requests/P5.md` (разделы «Изменения правил», «Общие решения», «Пункт 1–5», «Чего не делать»).
- `CLAUDE.md` (правила 2, 4, 5, 10, 11), `docs/ARCHITECTURE.md` («Тик воркера», «Настройки», «Сводки… черновики», «Состояние системы», «Миграции»).
- Вложенные: `core/collector/CLAUDE.md`, `core/db/CLAUDE.md`, `web/CLAUDE.md`, `tests/CLAUDE.md`, `mcp_server/CLAUDE.md`.
- Код: `core/config.py`, `core/collector/telegram.py` (`make_client`, `interactive_login`, `TelegramCollector`), `core/collector/worker_tasks.py` (`run_tick`, `TickResult`, `_warn_once`), `core/collector/login.py`, `worker/main.py` (`_collector`, `run_llm_steps`, `record_status`, `tick`, `main`), `core/bot.py` (`send_message`, `_post`, `BotError`), `core/drafts.py::publish`, `core/digest/schedule.py::digest_step`, `core/worker_status.py` (`build_status`, `redact`, `TELEGRAM_LABELS`), `web/routes/settings.py` (`TELEGRAM_HINTS`, список `bot/notify_chat/publish_chat`), `web/routes/drafts.py`, `web/deps.py` (`get_sender`), `web/templating.py` (`MENU`), `mcp_server/db_role.py` (`ensure_reader_role`, `reader_password` — образец HMAC), `core/llm_gateway/stats.py::month_spent`.

## Общие решения

### Таблицы — миграция `0014_telegram_setup.py`, модели в `core/db/models.py`
- `tg_accounts`: `id`, `title` text, `api_id` int, `api_hash_enc` text, `phone` text NULL (у импортированного из `.env` телефона нет), `session_enc` text NULL, `login_state_enc` text NULL, `status` text default `'new'`, `me` text NULL, `is_active` bool default false, `last_check_at` timestamptz NULL, `last_error` text NULL, `created_at`.
  - `TG_ACCOUNT_STATUSES = ("new", "code_sent", "password_needed", "authorized", "error", "disabled")`, CHECK `ck_tg_accounts_status`.
  - `uq_tg_accounts_active` — частичный уникальный по `is_active` `WHERE is_active`; `uq_tg_accounts_phone` — уникальный `phone` (NULL не конфликтует).
- `tg_bots`: `id`, `title`, `token_enc` text, `username` text NULL, `created_at`.
- `tg_targets`: `id`, `kind` text (`TG_TARGET_KINDS = ("publish", "notify")`, CHECK `ck_tg_targets_kind`), `chat_id` text, `title` text, `bot_id` FK → `tg_bots.id` `ON DELETE RESTRICT`, `is_default` bool default false, `checked_at` NULL, `check_result` text NULL, `created_at`.
  - `uq_tg_targets_kind_chat` (`kind`, `chat_id`); `uq_tg_targets_default_publish` — частичный уникальный по `kind` `WHERE is_default`; CHECK `ck_tg_targets_default_publish`: `NOT is_default OR kind = 'publish'`.
- `drafts.target_id` FK → `tg_targets.id` NULL, `ON DELETE SET NULL` (удаление канала не ломает историю черновиков; подпись — «канал удалён»).
- Ключи `settings` (дефолт в коде у читателя, миграция их не кладёт; секретов в них нет):
  - `notify_routes` = `{"urgent": <target_id|null>, "digest": <target_id|null>}`, по умолчанию оба `null`;
  - `alerts_state` = `{event: {"state": "bad"|"ok", "sig": str, "sent_at": ISO|null}}`, по умолчанию `{}`;
  - `env_import` = `{"done_at": ISO, "imported": [str, ...]}`, по умолчанию `None`.

### Шифрование — `core/secrets_box.py` (единственное место с `cryptography`)
- `encrypt(value: str, settings: Settings | None = None) -> str`, `decrypt(token: str, settings=None) -> str`, исключения `SecretUnreadable(Exception)` (русский текст, без значения) и `SecretsKeyMissing(RuntimeError)`.
- Материал ключа: `settings.secrets_key` (новое поле `secrets_key: SecretStr | None` в `core/config.py`), иначе `hmac(POSTGRES_PASSWORD, b"geo-analytics/secrets", sha256).hexdigest()`; ни того ни другого → `SecretsKeyMissing`. Ключ Fernet = `urlsafe_b64encode(sha256(материал).digest())` — подходит любая строка `SECRETS_KEY`.
- `decrypt` при `InvalidToken` и при отсутствии ключа → `SecretUnreadable`. Смена `SECRETS_KEY` или `POSTGRES_PASSWORD` делает старые значения нечитаемыми — это ожидаемо и документируется.
- Расшифровка только в `core/` в момент использования; шаблоны получают только «задан/не задан», `username`, `me`, маску телефона.

### Доступ и выбор — `core/telegram_setup.py` (без Telethon и без сети)
- `SetupError(ValueError)` — ошибка для админки, русский текст.
- `ClientParams(NamedTuple)`: `api_id: int`, `api_hash: str`, `session: str`.
- Аккаунты: `create_account(session, *, title, api_id, api_hash, phone)`, `update_account(session, account_id, *, title=None, api_id=None, api_hash=None, phone=None)` (пустой `api_hash` — не менять; смена `api_id`/`api_hash`/`phone` сбрасывает `session_enc`, `login_state_enc`, статус `new`; для активного — `SetupError`), `delete_account` (активный — `SetupError`), `set_active_account` (только `status='authorized'`; сначала снять флаг со всех, потом поставить), `disable_account` (`status='disabled'`, `is_active=false`, `login_state_enc=NULL`), `active_account(session) -> TgAccount | None`, `account_client_params(account) -> ClientParams` (нет `session_enc` → `SetupError`; не расшифровалось → `SecretUnreadable`).
- `normalize_phone` (оставить `+` и цифры), `mask_phone("+995555123412") -> "+995 *** ** 12"`.
- Боты: `create_bot(session, *, title, token, username)`, `delete_bot` (используется в цели → `SetupError` «Бот используется в канале «…» — сначала удалите или перенесите канал»), `bot_token(session, bot_id) -> str` (`SecretUnreadable`).
- Цели: `create_target(session, *, kind, chat_id, title, bot_id)` (дубль `(kind, chat_id)` → `SetupError`; первая цель `publish` становится default), `delete_target` (цель в `notify_routes` → `SetupError`; удалили default — default становится самая старая из оставшихся `publish`), `set_default_target`, `set_check_result(session, target_id, text, now)`, `publish_targets(session)`, `default_publish_target(session)`, `notify_targets(session)`.
- Маршруты: `ROUTES = ("urgent", "digest")`, `notify_routes(session) -> dict`, `set_notify_route(session, route, target_id | None)` (только цель `kind='notify'`), `notify_target(session, route) -> TgTarget | None`.
- `send_via_target(session, target, text, send=send_message) -> int`: токен бота цели → `send(target.chat_id, text, token=token)`; `SecretUnreadable` → `BotError("Токен бота не читается — введите его заново в разделе «Разработчик»")`.
- `known_secrets(session) -> list[str]`: все расшифровываемые `api_hash`, строки сессий, состояния входа и токены (нечитаемые пропускаются) — для `redact`.
- Ни одна функция не коммитит: коммитит вызывающий.

### Bot API — `core/bot.py`
- Общий `_call(method, token, payload, client=None) -> dict` (URL `https://api.telegram.org/bot{token}/{method}`, та же защита: в `BotError` только имя класса исключения httpx и `description` из ответа).
- `send_message(chat_id, text, *, token, client=None)` — `token` обязателен (запасной вариант из env убирается в подзадаче 2.5), `get_me(token) -> dict` (`id`, `username`), `get_chat(token, chat_id) -> dict`, `get_chat_member(token, chat_id, user_id) -> dict`.
- `check_publish_target(token, chat_id, *, api=core.bot) -> str` — человекочитаемый итог проверки: «ок: бот — администратор, может публиковать» / причина (не найден чат, бот не админ, нет `can_post_messages`). Для `getChatMember`: `status == "creator"` или (`"administrator"` и `can_post_messages` — для каналов; в группах поля нет → достаточно админа).

### Коллектор — `core/collector/telegram.py` (Telethon только здесь; API сверить с установленной `telethon` 1.42 в контейнере)
- `make_client(api_id, api_hash, session_string="")` → `TelegramClient(StringSession(session_string), …)`.
- Вход без консоли (все `async`, `client` подставляется для тестов): `send_code(api_id, api_hash, phone, *, client=None) -> CodeSent(session, phone_code_hash)`; `sign_in_code(api_id, api_hash, session, phone, code, phone_code_hash, *, client=None) -> LoginResult(status, session, me)` где `status` — `"authorized"` или `"password_needed"` (`SessionPasswordNeededError`); `sign_in_password(api_id, api_hash, session, password, *, client=None) -> LoginResult`.
- Ошибки Telethon → `LoginError(Exception)` с русским текстом (`PhoneNumberInvalid` «Неверный номер телефона», `PhoneCodeInvalid` «Неверный код», `PhoneCodeExpired` → подкласс `CodeExpired` «Код истёк — запросите новый», `PasswordHashInvalid` «Неверный пароль двухфакторной защиты», `ApiIdInvalid` «Неверные api_id или api_hash», `FloodWaitError` → подкласс `LoginFloodWait` с `.seconds`, «Telegram просит подождать N с», прочие `RPCError` → «Ошибка Telegram: <ИмяКласса>»). Текст исключения Telethon в сообщение не попадает.
- `session_from_file(path, api_id, api_hash) -> str` — файловая сессия → строка `StringSession` без подключения.
- `describe_me(me) -> str` («Имя Фамилия (@username)»), `TelegramCollector.whoami() -> str` (через `_request`, это `get_me`).
- `core/collector/accounts.py` (без Telethon): машина входа поверх `telegram_setup` и подставляемых функций `fns` (объект с `send_code`, `sign_in_code`, `sign_in_password`): `start_login(session, account_id, fns)`, `submit_code(session, account_id, code, fns)`, `submit_password(session, account_id, password, fns)`. Синхронные (внутри `asyncio.run`). Активный аккаунт → `SetupError`; без телефона → `SetupError` «Укажите телефон». Состояние между шагами — `login_state_enc` = `encrypt(json {"session", "phone_code_hash"})`. Успех: `session_enc`, `me`, `status='authorized'`, `login_state_enc=NULL`, `last_error=NULL`. `LoginError`: `last_error` = его текст, статус не меняется, кроме `CodeExpired` → `new` и очистка состояния; исключение пробрасывается. Пароль 2FA нигде не сохраняется и не логируется.

### Тик и статусы
- `run_tick(session_factory, collector_factory, now=None, force_poll=False, backfill_limit=…)`; `CollectorFactory = Callable[[ClientParams, Callable[[], float]], TelegramCollector]`. Активный аккаунт читается на каждом тике.
- `TickResult.telegram`: `ok` | `no_account` | `not_authorized` | `secret_unreadable` (`no_credentials`, `no_session` удаляются). Порядок: нет активного → `no_account`; статус не `authorized` или нет `session_enc` → `not_authorized` без подключения; не расшифровалось → `secret_unreadable`, аккаунту `status='error'`; нет работы → `ok` без подключения; `TelegramNotAuthorized` при подключении → `not_authorized`, аккаунту `status='error'`. Успешное подключение → `last_check_at = now`, `me` (если пусто — `whoami`). `last_error` аккаунта — только фиксированные русские тексты, без текста исключений.
- `worker_status`: поля `bot` (есть хоть один бот), `urgent_chat`, `digest_chat` (задан маршрут), `publish_chat` (есть default publish); `notify_chat` удаляется. `redact(text, settings, extra=())`, `build_status` передаёт `extra=known_secrets(session)`.

### Импорт из `.env` — `core/env_import.py`
- `import_from_env(session, settings, *, get_me=core.bot.get_me) -> list[str]`; зовёт `worker/main.py::main` при старте после `sync_prompts_at_startup` (своя сессия, исключения логируются, не пробрасываются).
- Если `env_import` уже есть — ничего. Иначе: `BOT_TOKEN` → бот «Бот из .env» (`username` через `get_me`, ошибка — `NULL`); `NOTIFY_CHAT_ID` (+ бот) → цель `notify` «Уведомления из .env», в оба маршрута; `PUBLISH_CHAT_ID` (+ бот) → цель `publish` «Канал из .env», default; `TG_API_ID`+`TG_API_HASH` → аккаунт «Аккаунт из .env»: если файл `TG_SESSION_PATH` (или `+ ".session"`) есть — `session_enc` из `session_from_file`, `status='authorized'`, активный; нет файла — `status='new'`, не активный. Отметка `env_import` и всё созданное — одной транзакцией. `imported` — подписи перенесённого (без значений).
- Поля `tg_*`, `bot_token`, `notify_chat_id`, `publish_chat_id` в `core/config.py` остаются только для импорта (комментарий); больше их никто не читает.

### Срочные уведомления — `core/alerts.py`
- `ALERT_REPEAT = timedelta(hours=6)`, события `telegram`, `deepseek`, `budget`, `step_error`.
- `evaluate(session, status, now) -> dict[event, Check(bad, sig, text)]`: `telegram` — код из `status["telegram"]` ∈ (`no_account`, `not_authorized`, `secret_unreadable`), `sig` = код; `deepseek` — `status["deepseek"] == "rejected"`; `budget` — `month_spent(session, now) >= monthly_limit_usd` (тот же порог, что у `daily` в `check_budget`); `step_error` — `sig` = `step + ": " + text[:100]` из `status["last_error"]` (текст уже отредактирован).
- `check_and_send(session, status, *, send=send_message, now) -> list[str]`: переход `ok→bad` (или другой `sig`) — сообщение; тот же `bad` — повтор не раньше 6 ч после `sent_at`; `bad→ok` — «восстановлено». `step_error` — одно сообщение на новый `sig`, без повторов и без «восстановлено». Состояние в `alerts_state` пишется только после успешной отправки; нет маршрута `urgent` или `BotError`/`SecretUnreadable` — лог (один раз за процесс), состояние не трогается. Коммит — у вызывающего.
- Текст: 1–3 строки по-русски, без секретов, ссылка `ADMIN_URL` + `/dev` (telegram) или `/settings` (остальное).

### Админка
- `web/deps.py`: `get_bot_api()` → модуль `core.bot` (`get_me`, `get_chat`, `get_chat_member`, `send_message`, `check_publish_target`), `get_tg_login()` → объект с `send_code`, `sign_in_code`, `sign_in_password` из `core/collector/telegram.py`; тесты подменяют через `app.dependency_overrides` фейками (`SimpleNamespace`).
- `web/routes/dev.py`, пункт меню `("/dev", "Разработчик")` последним в `MENU`; шаблоны `dev.html`, `_dev_accounts.html`, `_dev_login.html`, `_dev_bots.html`, `_dev_targets.html`, `_dev_routes.html`. Ошибки — 400 с текстом (как `_fail` в `web/routes/drafts.py`), успех — `HX-Redirect` на `/dev?notice=…` / `RedirectResponse(303)`.
- Роуты: `GET /dev`; `POST /dev/accounts`, `/dev/accounts/{id}`, `/dev/accounts/{id}/activate|disable|delete`, `/dev/accounts/{id}/login/start|code|password`; `POST /dev/bots`, `/dev/bots/{id}/delete`; `POST /dev/targets` (поле `kind`), `/dev/targets/{id}/check|default|delete`; `POST /dev/routes` (оба выбора), `/dev/routes/{route}/test`.

## Допущения
- **Бюджет в срочных уведомлениях** — прямая проверка `month_spent >= monthly_limit_usd`, без флага в `LLMStepsResult` (упрощение): `extraction_step` и `metric_runs_step` ловят `BudgetExceeded` сами, и флаг `run_llm_steps` срабатывал бы не всегда.
- `tg_accounts.phone` допускает NULL (импорт из `.env` телефона не знает); вход требует телефон — его вводят в форме правки аккаунта.
- «Сделать активным» — только для `authorized`. Перелогинить активный: сделать активным другой или «Отключить» этот.
- При `not_authorized`/`secret_unreadable` аккаунт остаётся активным со статусом `error`: событие `telegram` держится в `bad`, пока человек не исправит.
- `drafts.target_id` — `ON DELETE SET NULL`; цель из `notify_routes` удалить нельзя; при удалении default publish default переходит к самой старой оставшейся.
- `worker_status.notify_chat` заменён на `urgent_chat` и `digest_chat`; старый статус без новых полей просто показывает «не задано» до следующего тика.
- Таблицы `/dev` — не больше 50 строк без постраничного перехода (записей единицы; упрощение относительно правила «по 50 строк с переходом»), при переполнении — подпись «показаны первые 50».
- Импорт из `.env` при отсутствии файла сессии создаёт аккаунт без сессии (`new`), чтобы осталось только войти из `/dev`; повторно файл не ищется.
- `SECRETS_KEY` любой строкой; если его нет, ключ выводится из `POSTGRES_PASSWORD`. После пересборки в пункте 2 воркер на рабочей базе выполнит импорт этим ключом.
- `docker-compose.yml` не меняется: `.env` уже приходит во все контейнеры через `env_file`, `/secrets` у воркера остаётся.

## Чего не делать
- Всё из раздела «Чего не делать» `docs/requests/P5.md`: авторизация админки; несколько коллекторов одновременно и ротация; публикация от аккаунта; приём сообщений ботом (webhook, `getUpdates`); секреты в `settings` или открытым текстом; показ секретов после сохранения; правка `docker-compose.yml`; удаление `secrets/` и переменных `.env`; реальные вызовы Telegram и Bot API в тестах.
- Не читать и не выводить `.env`, `*.session`, `secrets/` (правило 2 остаётся).
- Не импортировать `telethon` вне `core/collector/telegram.py`, `cryptography` вне `core/secrets_box.py`.
- Не логировать и не класть в исключения, `last_error`, `check_result`, `worker_status`, HTML: токены, `api_hash`, строки сессий, коды и пароль 2FA.

## Пункт 1. Хранилище: таблицы, шифрование, доступ, MCP
Результат: новые таблицы, шифрование, модуль доступа, Bot API `getMe`/`getChat`/`getChatMember`, закрытые для `mcp_reader` секретные таблицы. Поведение системы не меняется.
Проверка пункта: миграции применяются на чистой базе (тест `migrated_db_url`), тесты и линтер зелёные; воркер и админка работают как раньше.

- [x] 1.1 Миграция 0014 и модели
  Файлы: `core/db/migrations/versions/0014_telegram_setup.py`, `core/db/models.py`, `tests/test_models.py`.
  Что сделать: таблицы `tg_accounts`, `tg_bots`, `tg_targets`, колонка `drafts.target_id` строго по «Общим решениям → Таблицы»; константы `TG_ACCOUNT_STATUSES`, `TG_TARGET_KINDS`; модели `TgAccount`, `TgBot`, `TgTarget`, поле `Draft.target_id`. Образец — `0013_metric_run_cursor.py`, правила — `core/db/CLAUDE.md`. Тесты: умолчания, CHECK статуса и вида, один активный аккаунт, один default publish, default только у `publish`, уникальность `(kind, chat_id)` и телефона, RESTRICT при удалении бота с целью, SET NULL у `drafts.target_id`, откат `test_migration_0014_…downgrades_to_0013`.
  Готово, когда: тесты `tests/test_models.py` и все тесты зелёные, линтер зелёный.
  Документация: `core/db/CLAUDE.md` (последняя миграция `0014`, новые индексы в «Идемпотентность держится на индексах»), `docs/ARCHITECTURE.md` («Миграции»: строка 0014, цепочка `0001` → `0014`).

- [x] 1.2 Шифрование секретов
  Файлы: `core/secrets_box.py`, `core/config.py`, `pyproject.toml`, `.env.example`, `tests/test_secrets_box.py`.
  Что сделать: модуль по «Общим решениям → Шифрование»; `cryptography` в зависимости с комментарием «только core/secrets_box.py (Fernet)»; поле `secrets_key`; в `.env.example` строка `SECRETS_KEY=` с русским комментарием (необязательно; без него ключ выводится из `POSTGRES_PASSWORD`; смена делает сохранённые секреты нечитаемыми). Тесты (настройки передаются объектом `Settings`, окружение не трогать): туда-обратно, шифртекст не содержит исходное значение, вывод из `POSTGRES_PASSWORD` детерминирован, `SECRETS_KEY` приоритетнее, чужой ключ → `SecretUnreadable`, мусор → `SecretUnreadable`, нет ключа → `SecretsKeyMissing`/`SecretUnreadable`, текст исключения не содержит значения.
  Готово, когда: после пересборки образа тесты и линтер зелёные.
  Документация: корневой `CLAUDE.md` («Стек»: `cryptography` — только `core/secrets_box.py`; «Структура»: строка `secrets_box.py`).

- [x] 1.3 Bot API: явный токен и проверочные методы
  Файлы: `core/bot.py`, `tests/test_bot.py`.
  Что сделать: `_call` и функции `get_me`, `get_chat`, `get_chat_member`, `check_publish_target` по «Общим решениям → Bot API». `send_message` пока сохраняет запасной токен из env (удаляется в 2.5). Тесты через `httpx.MockTransport` по образцу `test_send_message_returns_message_id_and_builds_request`: путь метода и тело запроса; `ok=false` → `BotError` с `description`; сетевая ошибка → `BotError` без токена; каждая ветка `check_publish_target` (creator, админ с `can_post_messages`, админ без него, участник, чат не найден); токен не встречается ни в одном тексте ошибки.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Черновики и публикация»: методы Bot API и защита токена).

- [x] 1.4 Модуль доступа: аккаунты и шифрованные поля
  Файлы: `core/telegram_setup.py`, `tests/test_telegram_setup.py`.
  Что сделать: из «Общих решений → Доступ и выбор» — `SetupError`, `ClientParams`, `normalize_phone`, `mask_phone`, все функции аккаунтов, `active_account`, `account_client_params`, `known_secrets` (пока по аккаунтам). Секреты пишутся только через `secrets_box.encrypt`. Тесты на фикстуре `db`: создание (в базе нет открытого `api_hash`), правка со сбросом сессии, пустой `api_hash` не меняет секрет, активация только `authorized` и переключение, отключение, удаление активного запрещено, `account_client_params` с чужим ключом → `SecretUnreadable`, маска телефона.
  Готово, когда: тесты и линтер зелёные.
  Документация: корневой `CLAUDE.md` — правило 2 переписать по `docs/requests/P5.md`, «Изменения правил → Правило 2»; «Структура» — строка `telegram_setup.py`; `docs/ARCHITECTURE.md` («Настройки»: последний пункт «Секреты… не хранятся» заменить на «секреты Telegram — в `tg_accounts`/`tg_bots` зашифрованными, `core/secrets_box.py`»).

- [x] 1.5 Модуль доступа: боты, цели, маршруты
  Файлы: `core/telegram_setup.py`, `tests/test_telegram_setup.py`.
  Что сделать: функции ботов, целей, маршрутов, `send_via_target`, дополнить `known_secrets` токенами — по «Общим решениям → Доступ и выбор». Тесты: удаление бота в цели → `SetupError` с подписью цели; дубль цели → `SetupError`; первая `publish` — default, перенос default при удалении; маршрут только на `notify`; удаление цели из маршрута запрещено; `notify_target` без маршрута → `None`; `send_via_target` передаёт токен своего бота (фейковый `send`), нечитаемый токен → `BotError` без секрета.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Настройки»: строки `notify_routes`; раздел «Telegram: аккаунты, боты, цели» — коротко: таблицы, модуль, правила удаления и default).

- [x] 1.6 MCP: секретные таблицы закрыты
  Файлы: `mcp_server/db_role.py`, `tests/test_mcp_role.py`.
  Что сделать: константа `SECRET_TABLES = ("tg_accounts", "tg_bots")`; в `ensure_reader_role` после `GRANT`/`ALTER DEFAULT PRIVILEGES` — `REVOKE ALL ON <таблица> FROM <role>` для каждой существующей (`to_regclass`), при каждом запуске. Тест: роль (фикстура `reader_role`) читает `tg_targets` и `posts`, не читает `tg_accounts` и `tg_bots` (`InsufficientPrivilege`); повторный вызов идемпотентен.
  Готово, когда: тесты `tests/test_mcp_*.py` и все тесты зелёные, линтер зелёный.
  Документация: `mcp_server/CLAUDE.md` («Инварианты»: `SECRET_TABLES`, новую секретную таблицу добавлять туда), `core/db/CLAUDE.md` («Ловушки»: права `mcp_reader`).

## Пункт 2. Перевод системы с .env на базу
Результат: сбор, публикация и уведомление о сводке идут через базу; при старте воркер один раз переносит настройки из `.env`; Telegram-переменные больше нигде не читаются.
Проверка пункта: тесты подтверждают — без записей в новых таблицах `run_tick` возвращает `no_account`, публикация — `PublishError` «Не задан канал публикации…», сводка без уведомления; с записями — сбор через активный аккаунт, публикация в цель через её бота, уведомление в маршрут `digest`. Поиск `tg_api_hash|bot_token|notify_chat_id|publish_chat_id|tg_session_path|tg_api_id` по `core/ web/ worker/` находит только `core/config.py` и `core/env_import.py`. После пересборки воркер в логах пишет итог импорта, `/settings` показывает Telegram «ок».

- [x] 2.1 Telethon: строковая сессия и вход без консоли
  Файлы: `core/collector/telegram.py`, `worker/main.py`, `tests/test_telegram.py`.
  Что сделать: по «Общим решениям → Коллектор»: новый `make_client(api_id, api_hash, session_string="")`, `send_code`, `sign_in_code`, `sign_in_password`, `LoginError` и подклассы, `session_from_file`, `describe_me`, `TelegramCollector.whoami`. Прежнюю файловую фабрику переименовать в `make_file_client(settings)` и поправить её вызовы (`worker/main.py::_collector`, `interactive_login`) — она живёт до 2.2/2.7. Сигнатуры Telethon (`send_code_request`, `sign_in(phone, code, phone_code_hash=…)`, `sign_in(password=…)`, `StringSession.save`) проверить в контейнере (`python -c "import inspect, telethon; …"`). Тесты на фейковом клиенте: каждый шаг входа, `password_needed`, отображение каждой ошибки (в тексте нет исходного сообщения Telethon), FloodWait с секундами, `session_from_file` на временном файле SQLite-сессии, созданном в тесте.
  Готово, когда: тесты и линтер зелёные.
  Документация: корневой `CLAUDE.md` — правило 5 по `docs/requests/P5.md` («Изменения правил → Правило 5»); `core/collector/CLAUDE.md` («Точки входа», «Инварианты»: вход — исключение из «только чтение»).

- [x] 2.2 Машина входа в аккаунт
  Файлы: `core/collector/accounts.py`, `tests/test_accounts_login.py`.
  Что сделать: `start_login`, `submit_code`, `submit_password` по «Общим решениям → Коллектор» (последний абзац). Тесты на фикстуре `db` с фейковыми `fns`: полный путь без 2FA и с 2FA; активный аккаунт отклонён; без телефона отклонён; неверный код — `last_error`, статус `code_sent`; просроченный — `new`, состояние очищено; FloodWait — текст с секундами; `login_state_enc` и `session_enc` зашифрованы; пароль и код не попадают ни в базу, ни в `caplog`.
  Готово, когда: тесты и линтер зелёные.
  Документация: `core/collector/CLAUDE.md` (машина входа, состояние `login_state_enc`, вход только для неактивного аккаунта).

- [x] 2.3 Тик воркера на активном аккаунте
  Файлы: `core/collector/worker_tasks.py`, `worker/main.py`, `tests/test_worker_tasks.py`.
  Что сделать: по «Общим решениям → Тик и статусы»: новая сигнатура `run_tick` и `CollectorFactory`, удалить `has_credentials`, `session_file_exists`, коды `no_credentials`/`no_session`, добавить `no_account`, `secret_unreadable` в `_TELEGRAM_WARNINGS`; запись `status`/`last_error`/`last_check_at`/`me` аккаунта; `worker/main.py::_collector(params, pause)` → `TelegramCollector(make_client(params.api_id, params.api_hash, params.session), pause=pause)`, вызов `run_tick` без `settings`; `make_file_client` больше не используется воркером. Тесты: каждый код; смена активного аккаунта между двумя вызовами `run_tick` берёт новый (фабрика получает другие `ClientParams`); успешное подключение пишет `last_check_at` и `me`; `not_authorized` переводит аккаунт в `error`; существующие тесты шагов переведены на аккаунт в базе.
  Готово, когда: тесты и линтер зелёные.
  Документация: `core/collector/CLAUDE.md` (сессия — строка в базе, активный аккаунт на каждом тике, коды), `docs/ARCHITECTURE.md` («Тик воркера» п. 1, «Состояние системы»: коды `telegram`).

- [x] 2.4 Импорт из .env при старте воркера
  Файлы: `core/env_import.py`, `worker/main.py`, `core/config.py`, `tests/test_env_import.py`.
  Что сделать: по «Общим решениям → Импорт из .env»; вызов в `main()` после `sync_prompts_at_startup`, итог — одна строка `log.info` с подписями (без значений); комментарий в `core/config.py` у Telegram-полей «только для разового импорта (core/env_import.py)». Тесты (`Settings` собирается в тесте, `session_from_file` и `get_me` подменяются): полный импорт (бот, две цели, оба маршрута, default, активный аккаунт), частичный (только бот / только аккаунт без файла → `new`, неактивный), повторный вызов ничего не дублирует, уже отмеченный импорт не трогает базу, `get_me` с ошибкой → `username` NULL.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Настройки»: `env_import`; «Тик воркера» или раздел «Telegram…»: импорт при старте), `core/collector/CLAUDE.md` (файл сессии нужен только для импорта), корневой `CLAUDE.md` («Структура»: `env_import.py`).

- [x] 2.5 Публикация через цель и бот из базы
  Файлы: `core/drafts.py`, `web/routes/drafts.py`, `core/bot.py`, `tests/test_drafts.py`, `tests/test_web_drafts.py`.
  Что сделать: `publish(session, draft, target: TgTarget | None, send=send_message)`: без цели — `PublishError("Не задан канал публикации — добавьте его в разделе «Разработчик»")`; отправка через `send_via_target`; успех пишет `target_id`. В `web/routes/drafts.py` пока: `can_publish` = есть `default_publish_target`, публикация в default (выбор канала — 3.7). В `core/bot.py` убрать запасной токен из `get_settings()` — `token` обязательный keyword. Фейковые `send` в тестах принимают `token=`; тесты: публикация в цель с токеном её бота, `target_id` сохранён, без цели — текст ошибки, `BotError` — статус `approved`.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Черновики и публикация»: цель из `tg_targets`, `drafts.target_id`), `web/CLAUDE.md` (Bot API в `publish` — через цель).

- [x] 2.6 Уведомление о сводке через маршрут
  Файлы: `core/digest/schedule.py`, `tests/test_digest_schedule.py`.
  Что сделать: в `digest_step` — `notify_target(session, "digest")`; нет маршрута — пропуск с `log.info`; отправка `send_via_target(session, target, text, send=send)`; `BotError` — как раньше. Тесты переводятся с `bot_token`/`notify_chat_id` в настройках на цель и маршрут в базе.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Сводки…»: пункт «Уведомление»), `core/digest/CLAUDE.md`, если там упомянут `NOTIFY_CHAT_ID`.

- [x] 2.7 Состояние системы и подсказки по базе
  Файлы: `core/worker_status.py`, `web/routes/settings.py`, `worker/main.py` (только если нужно для `record_status`), `tests/test_worker_status.py`, `tests/test_web_settings.py`.
  Что сделать: поля статуса и `redact(..., extra=known_secrets(session))` по «Общим решениям → Тик и статусы»; из `_secret_values` убрать `tg_api_hash` и `bot_token`; `TELEGRAM_LABELS` для `no_account`, `not_authorized`, `secret_unreadable`; в `web/routes/settings.py` `TELEGRAM_HINTS` и список строк «Бот / Срочные уведомления / Уведомление о сводке / Канал публикации» с подсказкой «настройте в разделе «Разработчик» (/dev)». Тесты: поля по базе, секрет из базы (токен, `api_hash`) заменён на `***` до обрезки, подсказки ведут на `/dev`.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Состояние системы»: поля, `redact` с секретами из базы).

- [x] 2.8 Консольный вход пишет в базу
  Файлы: `core/collector/login.py`, `core/collector/telegram.py`, `tests/test_login.py`, `tests/test_config.py`.
  Что сделать: `python -m core.collector.login` спрашивает подпись, api_id, api_hash, телефон (`getpass` для api_hash), создаёт или находит аккаунт по телефону (`normalize_phone`) и ведёт машину `start_login` → код → при необходимости пароль (`getpass`); активный аккаунт отклоняется с советом. Удалить `interactive_login`, `missing_settings`, `make_file_client`. Ввод и функции входа подставляемые; тесты с фейками; в `test_config.py` — поле `secrets_key` и что Telegram-поля по-прежнему читаются (для импорта).
  Готово, когда: тесты и линтер зелёные; поиск из «Проверки пункта» чист.
  Документация: `core/collector/CLAUDE.md` («Ловушки»: консольный вход — запасной путь, пишет в базу, воркер останавливать не нужно).

## Пункт 3. Раздел «Разработчик» в админке
Результат: `/dev` — аккаунты с входом по шагам, боты, каналы публикации, маршруты уведомлений с тестовым сообщением, статус импорта; на странице черновика выбирается канал.
Проверка пункта: `tests/test_web_dev.py` проходит сценарий целиком на моках — аккаунт (вход с 2FA) → активный, бот, канал публикации с проверкой, цель `notify` и оба маршрута, тестовое сообщение; черновик публикуется в выбранный канал (`tests/test_web_drafts.py`); ни в одном ответе нет секретов.

- [x] 3.1 Каркас раздела и зависимости
  Файлы: `web/routes/dev.py`, `web/app.py`, `web/deps.py`, `web/templating.py`, `web/templates/dev.html`, `tests/test_web_dev.py`.
  Что сделать: `get_bot_api`, `get_tg_login` (и `…Dep`) по «Общим решениям → Админка»; пункт меню; `GET /dev` — разделы-заглушки со списками только для чтения (аккаунты: подпись, маска телефона, `me`, статус, активный, `local_dt` проверки, ошибка, «секрет не читается»; боты: подпись, `@username`; цели по видам; маршруты; строка импорта «Импорт из .env выполнен <дата>: перенесено …; эти переменные можно удалить из .env» или «не выполнялся»). Фикстура `client` — по образцу `tests/test_web_drafts.py`. Тесты: страница открывается, меню содержит «Разработчик», значения `api_hash`/токена/сессии из базы не встречаются в HTML, нечитаемый секрет показан подписью.
  Готово, когда: тесты (включая `tests/test_health.py`) и линтер зелёные.
  Документация: `web/CLAUDE.md` — исключения из «Админка не обращается к Telegram» по `docs/requests/P5.md` («Изменения правил», третий пункт), раздел `/dev`, `get_bot_api`/`get_tg_login`; `docs/ARCHITECTURE.md` («Поток данных»: строка «Настройка Telegram — `/dev`»).

- [x] 3.2 Боты
  Файлы: `web/routes/dev.py`, `web/templates/_dev_bots.html`, `web/templates/dev.html`, `tests/test_web_dev.py`.
  Что сделать: форма «подпись + токен» (`type=password`, после сохранения поле пустое) → `bot_api.get_me(token)`; `BotError` → 400, ничего не сохранено; успех — `create_bot` с `username`. «Удалить» с `hx-confirm`; используемый бот → 400 с текстом `SetupError`. Тесты: успех, неверный токен ничего не создаёт, удаление используемого отклонено, токен не в ответе.
  Готово, когда: тесты и линтер зелёные.
  Документация: нет.

- [x] 3.3 Каналы публикации
  Файлы: `web/routes/dev.py`, `web/templates/_dev_targets.html`, `web/templates/dev.html`, `tests/test_web_dev.py`.
  Что сделать: форма (подпись, `chat_id` или `@username`, выбор бота) → `create_target(kind="publish")`; «Проверить» → `check_publish_target` с токеном бота цели → `set_check_result` (текст и время в таблице); «По умолчанию»; «Удалить» (`hx-confirm`). Тесты: добавление, дубль → 400, проверка пишет результат (фейковый `bot_api`), смена default, удаление.
  Готово, когда: тесты и линтер зелёные.
  Документация: нет.

- [x] 3.4 Уведомления: чаты, маршруты, тестовое сообщение
  Файлы: `web/routes/dev.py`, `web/templates/_dev_routes.html`, `web/templates/dev.html`, `tests/test_web_dev.py`.
  Что сделать: цели `kind="notify"` (добавить/удалить тем же `POST /dev/targets`); форма двух маршрутов «Срочные уведомления» и «Уведомление о сводке» — выбор цели `notify` или «не отправлять» → `set_notify_route`; «Отправить тестовое сообщение» по маршруту → `send_via_target(…, send=bot_api.send_message)`, текст «Тестовое сообщение geo-analytics: <маршрут>»; `BotError`/нет маршрута → 400. Тесты: сохранение маршрутов, тест уходит в нужный чат с токеном нужного бота, удаление цели из маршрута отклонено.
  Готово, когда: тесты и линтер зелёные.
  Документация: нет.

- [x] 3.5 Аккаунты: добавление и управление
  Файлы: `web/routes/dev.py`, `web/templates/_dev_accounts.html`, `web/templates/dev.html`, `tests/test_web_dev.py`.
  Что сделать: форма добавления (подпись, api_id, api_hash `type=password`, телефон) и правки (api_hash пустой — «задан — введите новый, чтобы заменить»); «Сделать активным» (`hx-confirm`: «воркер переключится со следующего тика»), «Отключить», «Удалить» (`hx-confirm`) — через функции `telegram_setup`, `SetupError` → 400. Тесты: добавление, активация неавторизованного отклонена, удаление активного отклонено, правка без api_hash сохраняет прежний, `api_hash` не в ответе.
  Готово, когда: тесты и линтер зелёные.
  Документация: нет.

- [x] 3.6 Вход в аккаунт по шагам
  Файлы: `web/routes/dev.py`, `web/templates/_dev_login.html`, `web/templates/_dev_accounts.html`, `tests/test_web_dev.py`.
  Что сделать: кнопка «Войти» только у неактивного; `POST …/login/start` → `start_login(…, tg_login)` → частичный шаблон с полем кода; `…/login/code` → либо готово (`HX-Redirect`), либо поле пароля 2FA (`type=password`, `autocomplete=off`); `…/login/password`. `LoginError`/`SetupError` → 400 с русским текстом (FloodWait — с секундами). Тесты (фейковый `tg_login`): путь без 2FA, путь с 2FA, неверный код, FloodWait, вход для активного → 400 и `fns` не вызваны, пароль и код не встречаются в ответах.
  Готово, когда: тесты и линтер зелёные.
  Документация: `tests/CLAUDE.md` («Инварианты»: как мокать вход и Bot API в вебе — `get_tg_login`, `get_bot_api`).

- [x] 3.7 Редакция: выбор канала публикации
  Файлы: `web/routes/drafts.py`, `web/templates/draft.html` и/или `web/templates/_draft_preview.html`, `web/templates/drafts.html`, `tests/test_web_drafts.py`.
  Что сделать: на странице черновика — `<select name="target_id">` из `publish_targets`, выбран default; `can_publish` — есть хотя бы одна цель `publish`, иначе подсказка «добавьте канал в разделе «Разработчик»»; `POST /drafts/{id}/publish` берёт `target_id` (нет — default; чужой `kind` или не найден — 400); в ленте и на странице опубликованного — подпись канала (`target_id` NULL → «канал удалён»). Тесты: публикация в выбранный не-default канал с токеном его бота, без каналов кнопки нет, подпись в ленте.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Поток данных», строка «Одобрение и публикация»: выбор канала).

## Пункт 4. Срочные уведомления
Результат: воркер в конце тика сообщает о сбоях в маршрут `urgent` без спама.
Проверка пункта: тесты на моках — сессия слетела → одно сообщение; следующие тики → тишина до 6 часов; через 6 ч — повтор; сессия вернулась → «восстановлено»; без маршрута — ни отправки, ни сброса состояния.

- [x] 4.1 События и тексты
  Файлы: `core/alerts.py`, `tests/test_alerts.py`.
  Что сделать: `evaluate` и тексты сообщений по «Общим решениям → Срочные уведомления» (без отправки и состояния). Тесты: каждое событие `bad`/`ok`; бюджет по `llm_usage` текущего месяца и `monthly_limit_usd`; `sig` у `step_error`; тексты 1–3 строки, ссылка на `/dev` или `/settings` от `ADMIN_URL`, секретов нет.
  Готово, когда: тесты и линтер зелёные.
  Документация: корневой `CLAUDE.md` («Структура»: `alerts.py`).

- [x] 4.2 Отправка и антиспам
  Файлы: `core/alerts.py`, `tests/test_alerts.py`.
  Что сделать: `check_and_send` и состояние `alerts_state` по «Общим решениям → Срочные уведомления». Тесты (фейковый `send`, `now` подставляется): `ok→bad` — одно сообщение; тот же `bad` через 1 ч — тишина, через 6 ч — повтор; другой `sig` — сразу; `bad→ok` — «восстановлено»; `step_error` — один раз на `sig`; нет маршрута — ничего, состояние не меняется, и после появления маршрута сообщение уходит; `BotError` не пробрасывается и состояние не меняется.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Настройки»: `alerts_state`; новый короткий раздел «Срочные уведомления»: события, антиспам, маршрут).

- [x] 4.3 Вызов в тике воркера
  Файлы: `worker/main.py`, `tests/test_worker_status.py` (или где тесты `record_status`/`tick`).
  Что сделать: `record_status` возвращает записанный статус (или `None` при сбое); в `tick()` после него — `_send_alerts(status)`: своя сессия, `check_and_send`, `commit`; любое исключение — `log.exception`, тик не падает; без статуса — пропуск. Тесты: исключение в `check_and_send` не роняет `tick`/обёртку; статус уходит в `check_and_send`.
  Готово, когда: тесты и линтер зелёные.
  Документация: `docs/ARCHITECTURE.md` («Тик воркера»: шаг 4 — срочные уведомления).

## Пункт 5. Документация и проверка вживую
Результат: документация отражает P5, автор проверил всё на живом проекте.
Проверка пункта: «Готово, когда (весь план)».

- [x] 5.1 Сверка CLAUDE.md и ARCHITECTURE
  Файлы: `CLAUDE.md`, `web/CLAUDE.md`, `core/collector/CLAUDE.md`, `core/db/CLAUDE.md`, `mcp_server/CLAUDE.md`, `tests/CLAUDE.md`, `docs/ARCHITECTURE.md`.
  Что сделать: пройти по списку из `docs/requests/P5.md`, «Пункт 5», первый абзац; дописать недостающее (подзадачи 1.1–4.3 уже обновляли свои места — только сверить с кодом через `grep`, не переписывать). В `docs/ARCHITECTURE.md` «Расхождения» — строки P5: `.env` → база (`core/telegram_setup.py`), коды `TickResult.telegram`, `worker_status.notify_chat` → `urgent_chat`/`digest_chat`, бюджет в уведомлениях без флага `LLMStepsResult`. Все упомянутые имена существуют в коде.
  Готово, когда: каждый пункт списка закрыт; линтер и тесты зелёные.
  Документация: это она.

- [x] 5.2 CHECKLIST, .env.example, README
  Файлы: `docs/CHECKLIST.md`, `.env.example`, `README.md`.
  Что сделать: шаги Telegram переписать на `/dev`: где взять api_id/api_hash (my.telegram.org), добавить аккаунт и войти (код, 2FA), сделать активным; бот у @BotFather, токен в `/dev`, бот — администратор канала с правом публикации, кнопка «Проверить»; как узнать `chat_id` (`@username` публичного канала или `-100…`); маршруты и тестовое сообщение. Шаг про `SECRETS_KEY` (задать до первого запуска или не задавать вовсе; смена — секреты вводить заново). `.env.example`: Telegram-переменные — в блок «только для разового импорта при первом старте воркера», `SECRETS_KEY` есть. `README.md`: одна строка про раздел «Разработчик».
  Готово, когда: в `docs/CHECKLIST.md` нет инструкций вписывать Telegram-ключи в `.env` как основной путь; линтер зелёный.
  Документация: это она.

- [x] 5.3 Итоговая проверка
  Файлы: нет (только исправления, если найдётся).
  Что сделать: пересборка; все тесты; линтер; миграции на чистой базе (тесты `migrated_db_url`, `temp_database`); `grep` из «Проверки пункта 2»; `grep -rn "telethon" --include=*.py` — только `core/collector/telegram.py` и тесты; `grep -rn "cryptography"` — только `core/secrets_box.py` и `pyproject.toml`; `docker compose logs worker` после старта — нет значений секретов (проверить по наличию строк `***` / отсутствию длинных токенов, сами значения не выводить).
  Готово, когда: всё перечисленное выполнено, результаты записаны в отчёт.
  Документация: нет.

- [ ] 5.4 СТОП: проверка вживую (делает автор) — отложена автором на после подключения аккаунта; ветка слита в main без неё
  Что сделать: дать автору нумерованный список шагов с ожидаемым результатом каждого:
  1. `docker compose up -d --build`; `docker compose logs worker --tail=50` — строка импорта из `.env` (перенесено: бот, уведомления, канал, аккаунт).
  2. `/dev`: аккаунт «Аккаунт из .env» — активный, `authorized`, после ближайшего тика с работой — `me` и время проверки; бот с `@username`; цель `notify` в обоих маршрутах; канал публикации — default; строка «Импорт из .env выполнен …». `/settings`: Telegram «ок», все строки Telegram заданы.
  3. Добавить второй аккаунт (api_id, api_hash, телефон) → «Войти» → код из Telegram → пароль 2FA, если есть → статус `authorized`, `me`. «Сделать активным» → через 1–2 мин в `/settings` Telegram «ок», у второго аккаунта обновилось время проверки; у первого — не активен.
  4. Канал публикации → «Проверить» → «ок: бот — администратор, может публиковать».
  5. «Отправить тестовое сообщение» для обоих маршрутов → два сообщения в чате уведомлений.
  6. Одобрить тестовый черновик → выбрать канал → «Опубликовать» → пост в канале, в ленте у черновика — подпись канала.
  7. По желанию: «Отключить» активный аккаунт → в течение тика срочное уведомление про Telegram; снова сделать активным → «восстановлено».
  8. После проверки автор сам убирает Telegram-переменные из `.env` и `secrets/` (не делать за него).
  Готово, когда: автор подтвердил шаги 1–6.
  Документация: нет.

## Готово, когда (весь план)
- Тесты и линтер зелёные, миграции применяются на чистой базе.
- Без Telegram-переменных в `.env` система полностью настраивается из `/dev`; смена активного аккаунта, канала по умолчанию и маршрутов применяется без перезапуска контейнеров.
- Секреты в базе зашифрованы, `mcp_reader` их не читает, ни один секрет не встречается в HTML, логах и `worker_status` (тесты 1.2, 1.4–1.6, 2.2, 2.7, 3.1–3.6).
- Срочные уведомления приходят при сбоях и не спамят (тесты 4.2).
- Документация обновлена по пункту 5; отчёт /auto перечисляет изменённые правила `CLAUDE.md` (2, 5, «Стек», «Структура»; `web/CLAUDE.md` — исключения по Telegram/Bot API).

## Отчёт
- В конце каждого пункта: подзадачи → коммиты; что проверено (тесты, линтер, «Проверка пункта»); что упрощено; сомнения и отступления субагентов от текста подзадач.
- В конце плана дополнительно: список изменённых правил и разделов `CLAUDE.md`; новые ключи `settings` и таблицы; что осталось сделать автору (5.4, удаление переменных `.env` и `secrets/`).
