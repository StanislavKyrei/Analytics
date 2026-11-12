# web — админка: FastAPI + Jinja2 + HTMX, без сборки фронта

Что делают разделы и какие статусы меняют кнопки — в `docs/ARCHITECTURE.md` («Статусы…», «Сводки, профиль, прогнозы, черновики», «Состояние системы», «Настройки»); здесь только правила правки.

## Точки входа
- `web/app.py`: `app`, `lifespan`; подключает роутеры из `web/routes/` и `/static`. При старте делает только `sync_prompts_at_startup` (`core/prompts.py`): загрузка `prompts/*` в таблицу, ошибка логируется и приложение не останавливает.
- `web/templating.py`: единственный `templates` (`Jinja2Templates`), фильтры `local_dt`, `clip`, `usd`, `metric_value`, глобалы `menu`, `status_label`, `budget_banner`, `worker_banner`.
- `web/deps.py`: `SessionDep`, `SettingsDep`, `LlmDep` (`get_llm` -> `call_llm`), `SenderDep` (`get_sender` -> `core.bot.send_message`; в `publish` зовётся с `token=` бота цели), `BotApiDep` (`get_bot_api` -> модуль `core.bot`: `get_me`, `get_chat`, `get_chat_member`, `send_message`, `check_publish_target`), `TgLoginDep` (`get_tg_login` -> модуль `core.collector.telegram`: `send_code`, `sign_in_code`, `sign_in_password`; Telethon подгружается при первом вызове). Тесты подменяют их через `app.dependency_overrides` фейками (`SimpleNamespace`).
- `web/routes/*.py`: по роутеру на раздел (`pages` — `/health` и заглушки). `web/templates/base.html` — каркас и баннеры; `_*.html` — частичные шаблоны, которые роуты отдают на HTMX-запрос; `web/static/` — `htmx.min.js`, `echarts.min.js`, `style.css`.

## Инварианты
- Свой `Jinja2Templates` не создавать: только `from web.templating import templates` (иначе пропадут фильтры, меню и баннеры).
- Миграции и роль `mcp_reader` делает не `app.py`, а команда `web` в `docker-compose.yml` (`alembic upgrade head`, потом `python -m mcp_server.db_role`, сбой роли игнорируется, потом `uvicorn`). Запуск `uvicorn web.app:app` в обход compose миграций не применит.
- Действие, которое тратит деньги, выполняется синхронно в запросе (обычный `def`, не `async`), вызов LLM — только через `LlmDep`, прямого `call_llm`/SDK в роутах нет. Цена показывается заранее: `estimate_cost` (`core/llm_gateway/stats.py`) попадает в контекст страницы, кнопка с `hx-confirm` предупреждает про платный вызов.
- LLM зовётся до изменений в базе; при `BudgetExceeded`, `PeakHoursDeferred`, `LLMError` — `session.rollback()` и ответ 400 с текстом (таблица реакций — в `docs/ARCHITECTURE.md`, «Шлюз LLM»). `base.html` подменяет в HTMX только ответы 2xx/3xx и 400.
- Админка не обращается к Telegram: «Добавить канал» только ставит `channels.status = 'new'` (`core.collector.channels`, без Telethon), остальное делает воркер. Исключения — только по явному нажатию в разделе «Разработчик» (`docs/requests/P5.md`, «Изменения правил»): (а) вход в аккаунт, который не является активным коллектором (веб и воркер не работают одной сессией); (б) Bot API: `getMe` при сохранении бота, `getChat` + `getChatMember` при проверке канала публикации, тестовое сообщение. Публикация черновика — как раньше: `POST /drafts/{draft_id}/publish`, лишь после `approve` (`core/drafts.py`); канал и токен бота берутся из базы (`default_publish_target`, `tg_targets` → `tg_bots`), не из `.env`. Аккаунт-коллектор по-прежнему ничего не отправляет.
- Раздел `/dev` (`web/routes/dev.py`, `dev.html`): секреты (api_hash, сессия, токены, состояние входа) в шаблоны не попадают — только «задан/не задан», `@username`, `me`, маска телефона. «Секрет не читается» определяется пробной расшифровкой (`SecretUnreadable`), результат выбрасывается. Таблицы — не больше 50 строк без перехода по страницам, при переполнении подпись «Показаны первые 50».
- Таблицы и ленты — по 50 строк (`PAGE_SIZE` в `channels`, `digests`, `drafts`; `DEFAULT_PAGE_SIZE` в `core/forecasts.py`; `CALLS_LIMIT` в `settings`) с переходом по страницам.
- JS — только локальные файлы из `web/static/`, внешних CDN нет. `*.min.js` не читать и не править.
- Время в шаблонах — только через `local_dt` (UTC в базе, показ по `app_tz`); деньги — через `usd`.
- Авторизации нет: админка рассчитана на локальный доступ (корневой `CLAUDE.md`, правило 9).

## Ловушки
- Порт: `docker-compose.yml` публикует `127.0.0.1:8000:8000`, но внутри контейнера `uvicorn` слушает `0.0.0.0`. «Только 127.0.0.1» обеспечивает именно `ports:`; при правке compose не убирать `127.0.0.1:`.
- `_roles` в `web/routes/channels.py` читает `roles` напрямую из модели `Setting`, минуя `get_setting` (известное нарушение, см. «Настройки» в ARCHITECTURE).
- `budget_banner` и `worker_banner` ходят в базу на каждую страницу через `session_factory` и глотают ошибки (страница не должна падать). Тесты подменяют `web.templating.session_factory`.
- Ответ HTMX на успешное действие — `HX-Redirect` (так в `digests`, `drafts`); обычная форма — `RedirectResponse(303)`. Ветка выбирается по заголовку `HX-Request`.
- Большие файлы: `web/routes/channels.py`, `metrics.py`, `prompts.py` — читать через `grep -n` и диапазоны.

## Как проверить
- Файлы: `tests/test_health.py` (`/health`, меню, локальный `htmx.min.js`), `tests/test_web_channels.py`, `test_web_dev.py`, `test_web_digests.py`, `test_web_drafts.py`, `test_web_forecasts.py`, `test_web_metrics.py`, `test_web_posts.py`, `test_web_prompts.py`, `test_web_settings.py`. Команды — в корневом `CLAUDE.md`, «Команды».
- Тесты используют `TestClient` на реальной базе; DeepSeek, Bot API и вход в Telegram подменяются через `app.dependency_overrides[get_llm]`, `[get_sender]`, `[get_bot_api]`, `[get_tg_login]`, сессия — `[get_session]`.
- Новый платный роут: добавить тест на отказ бюджета (400, откат, ничего не сохранено).

## Связи
- `core/llm_gateway/CLAUDE.md`: `call_llm`, `estimate_cost`, исключения; `core/digest/CLAUDE.md`: `build_digest`, `trial_digest`; `core/metrics/CLAUDE.md`, `core/extraction/CLAUDE.md`, `core/profile/CLAUDE.md`: что зовут роуты.
- `core/db/CLAUDE.md`: модели и `settings`; `core/prompts.py`: `active_prompt`, `sync_prompt_files`; `core/bot.py`: `send_message`, `check_publish_target`; `core/drafts.py`: `approve`, `publish`; `core/telegram_setup.py` (аккаунты, боты, цели, маршруты) и `core/collector/accounts.py` (вход) — их зовёт `web/routes/dev.py`; `core/secrets_box.py`: `SecretUnreadable`.
