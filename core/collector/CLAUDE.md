# core/collector — Telethon: разбор каналов, история, опрос новых постов, запись постов

## Точки входа
- `core/collector/telegram.py`: единственный файл с `import telethon`. `TelegramCollector` (`get_channel_info`, `count_since`, `fetch_sample`, `iter_history`, `iter_new`) отдаёт обычные `dict`, не объекты Telethon. `make_client` создаёт клиент без подключения, `interactive_login` — вход. Клиент и `sleep` подставляются снаружи (так работают тесты).
- `core/collector/worker_tasks.py`: `run_tick` — один проход сбора, его зовёт `tick()` в `worker/main.py` (порядок тика и лимиты — `docs/ARCHITECTURE.md`, «Тик воркера»). Шаги по одному каналу: `resolve_step`, `quick_fetch_step`, `backfill_step`, `poll_step`.
- `core/collector/store.py`: `save_posts` — upsert пачки сообщений в `posts`; `post_url`.
- `core/collector/channels.py`: `queue_channel` (канал в очередь, без Telegram), `approve_review` / `reject_review`, `update_card`, `request_pause`, `subtract_months`. Зовут админка и CLI.
- `core/collector/cli.py` (`add-channel`) только ставит канал в очередь; `core/collector/login.py` — разовый вход в Telegram (`python -m core.collector.login`).

## Инварианты
- Telethon — только в `telegram.py`, версия закреплена в `pyproject.toml` (`telethon>=1.42,<1.43`). Менять версию без отдельной задачи нельзя: API клиента между версиями ломается.
- `channels.py` не импортирует `core.collector.telegram`: web ставит каналы в очередь и без Telethon.
- Только чтение. Аккаунт-коллектор ничего не отправляет, не вступает в каналы и не отвечает; в коллектор нельзя добавлять методы записи.
- Каждый запрос идёт через `TelegramCollector._request`: пауза `request_pause_seconds` (читает `request_pause`; в `run_tick` — `lambda: request_pause(session)`) перед каждым запросом, кроме первого в сессии коллектора. При `FloodWaitError` ждёт `seconds + FLOOD_WAIT_EXTRA_SECONDS`, повторяет до `MAX_FLOOD_RETRIES`, затем пробрасывает. Обход `_request` ломает правило 5.
- Статусы каналов и таблица переходов — `docs/ARCHITECTURE.md`, «Статусы каналов и постов». Внутри папки переходы делают: `resolve_step` (`new` → `backfill`), `quick_fetch_step` (`new` → `review`), `_reject` в `_fetch_info` (`new` → `rejected`), `backfill_step` (`backfill` → `active`), `approve_review` / `reject_review`. Паузу и возобновление делает админка, не эта папка.
- Ошибка сети или FloodWait в шаге статус не меняет: `run_tick` откатывает канал, считает `errors`, остальные каналы идут дальше, повтор — на следующем тике.
- Идемпотентность: `save_posts` — `INSERT … ON CONFLICT` по `uq_posts_channel_msg` (индекс — `core/db/CLAUDE.md`); при конфликте обновляет только `text`, `edit_date`, `views`, `forwards`. `done` и `error` не сбрасываются, `skipped` с появившимся текстом становится `new`. Повторный сбор дублей не создаёт. `save_posts` не коммитит — коммитит `run_tick`.
- Файл сессии — `/secrets/collector.session` (`TG_SESSION_PATH`, в compose фиксируется для `worker`). Не читать, не выводить, не коммитить (правило 2).

## Ловушки
- Вход: `python -m core.collector.login` запускают при остановленном воркере, иначе два клиента делят один файл сессии. Полная команда — `docs/CHECKLIST.md` (шаг входа); из Git Bash пути контейнера — с `MSYS_NO_PATHCONV=1` (корневой `CLAUDE.md`, «Команды»). Без сессии `run_tick` пропускает Telegram (`no_credentials`, `no_session`, `not_authorized` в `TickResult.telegram`) и пишет предупреждение один раз за процесс.
- `iter_history` считает `limit` по сырым сообщениям, а служебные пропускает: короткая пачка не значит «история кончилась». `backfill_step` завершает загрузку только на пустой пачке или когда самое старое сообщение старше `backfill_since`; посты старше `backfill_since` не сохраняются.
- `iter_new` отдаёт сообщения от старых к новым, `poll_step` двигает `last_msg_id` после сохранения; `backfill_step` двигает `backfill_offset_id` — оба курсора позволяют продолжить после сбоя.
- `save_posts` дедуплицирует `tg_msg_id` внутри пачки: два одинаковых id в одном `INSERT` ломают `ON CONFLICT DO UPDATE`. Число новых строк берётся из `xmax = 0`.
- Правка текста уже извлечённого поста обновляет `posts.text`, но статус остаётся `done`: заново пост не извлекается.
- `count_since` — приближение (`total - older_total` из `limit=0`), два запроса; `fetch_sample` просматривает до `SAMPLE_SCAN` сообщений. Это данные только для быстрого анализа, постов они не создают.
- `queue_channel` вызывает `session.begin_nested()` и ловит `IntegrityError`: гонка двух добавлений проигрывает уникальному индексу, дубля нет.

## Как проверить
- Тесты: `tests/test_telegram.py` (пауза, FloodWait, постраничное чтение, нормализация), `tests/test_store.py` (upsert), `tests/test_channels.py`, `tests/test_login.py`, `tests/test_worker_tasks.py` (шаги и `run_tick` на настоящей базе). Команды — в корневом `CLAUDE.md`, «Команды».
- Telegram в тестах — только фейковый клиент и подменённый `sleep`; реальных вызовов нет.

## Связи
- `docs/ARCHITECTURE.md`: «Поток данных», «Статусы каналов и постов», «Тик воркера», «Настройки (таблица settings)» (`poll_interval_hours`, `request_pause_seconds`).
- `worker/main.py`: `_collector` собирает `TelegramCollector(make_client(settings), pause=pause)`.
- `web/routes/channels.py`: `channels_add`, `channel_approve`, `channel_reject`, пауза и возобновление; `core/db/CLAUDE.md`: модель `Channel` и индексы.
- `core/profile/quick.py` читает `channels.quick`, который пишет `quick_fetch_step`.
