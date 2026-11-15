# Архитектура geo-analytics

Единое место для того, что не видно из кода за минуту: поток данных, статусы и переходы, тик воркера, шлюз LLM, настройки, миграции.
Читать по разделам, а не целиком: `grep -n "^## " docs/ARCHITECTURE.md`, затем нужный диапазон; какой раздел когда нужен — корневой `CLAUDE.md`, «Где что читать».
Структура репозитория, жёсткие правила и словарь — в корневом `CLAUDE.md`; чек-листы изменений через несколько модулей — `docs/RECIPES.md`; запуск и вход — в `README.md` и `docs/CHECKLIST.md`.
Имена функций и статусов взяты из кода; при расхождении прав код.

## Поток данных

Цепочка: Telegram → `posts` → извлечение → значения метрик и прогнозы → сводка → черновики → публикация после одобрения.

| Шаг | Модуль | Кто запускает | Таблицы |
|---|---|---|---|
| Постановка канала в очередь | `core/collector/channels.py` (`queue_channel`) | админка: `POST /channels`; CLI `core/collector/cli.py` | `channels` |
| Разбор канала, история, опрос новых | `core/collector/worker_tasks.py` (`run_tick`), Telethon в `core/collector/telegram.py`, запись `core/collector/store.py` (`save_posts`) | шаг воркера (сбор), первым в `tick()` | `channels`, `posts` |
| Связывание повторов | `core/collector/origins.py` (`link_origins`), зовёт `save_posts` для новых и изменивших текст постов | шаг сбора (внутри `save_posts`, тот же коммит); миграция `0020` — для существующих постов | `posts.origin_post_id` |
| Быстрый анализ канала (роль, темы, цель) | `core/profile/quick.py` (`quick_analysis_step`) | шаг воркера `channel_quick` | `channels.quick` |
| Извлечение: итог, утверждения, прогнозы, цифры, события | `core/extraction/step.py` (`extraction_step`), `core/extraction/run.py` (`extract_posts`, `save_results`); повтор (`posts.origin_post_id` задан) получает копию извлечения оригинала без LLM — `core/extraction/reuse.py` (`reuse_extraction`) | шаг воркера `extraction` | `extractions`, `forecasts`, `prompt_snapshots`, `metric_values`, `posts.status` |
| Эталон и прогон по эталону | `core/extraction/gold.py` (`add_from_extraction`, `update_item`, `delete_item`, `score_item`, `score_set`, `run_gold`) | админка: `/gold` (список, правка JSON, удаление), `POST /posts/{post_id}/gold` — кнопка «В эталон» | `gold_items`, `gold_runs` |
| Пересчёт метрики по истории | `core/metrics/runs.py` (`metric_runs_step`; запуск — `create_run`) | шаг воркера `metric_runs`; заявка — действие в админке | `metric_runs`, `metric_values` |
| Сводка по сюжетам | `core/digest/schedule.py` (`digest_step`), `core/digest/build.py` (`build_digest`) | шаг воркера `digest` по слотам; вручную — `POST /digests/build` | `digests`, `posts.digest_id` |
| Уведомление автору о сводке | `core/telegram_setup.py` (`notify_target`, `send_via_target`) из `digest_step` | шаг воркера `digest` | `digests.sent_at` |
| Настройка Telegram — `/dev` | `web/routes/dev.py`, `core/telegram_setup.py`, `core/collector/accounts.py`, `core/bot.py` | админка: раздел «Разработчик» (аккаунты и вход, боты, каналы публикации, чаты уведомлений, маршруты, проверки и тестовые сообщения) | `tg_accounts`, `tg_bots`, `tg_targets`, `settings.notify_routes` |
| Профиль канала | `core/profile/profile.py` (`profile_step`) | шаг воркера `profile` | `channels.profile` |
| Черновик поста по сюжету | `core/drafts.py` (`create_draft`) | админка: `POST /digests/{digest_id}/stories/{story_key}/draft` | `drafts` |
| Одобрение и публикация | `core/drafts.py` (`approve`, `publish`), `core/bot.py` | админка: `POST /drafts/{draft_id}/approve`, `.../publish` | `drafts` |

- Все вызовы LLM идут через `core/llm_gateway`; Telegram читается только коллектором. Исключения админки — только по нажатию в `/dev`: вход в аккаунт, который не активный коллектор; Bot API (`getMe`, `getChat` + `getChatMember`, тестовое сообщение); публикация одобренного черновика.
- Публикация — только из статуса `approved`, действием человека; воркер ничего не публикует.
- Исход прогноза автор ставит в админке (`POST /forecasts/{forecast_id}/outcome`).

## Статусы каналов и постов

`channels.status` (`CHANNEL_STATUSES` в `core/db/models.py`): `new`, `review`, `backfill`, `active`, `paused`, `rejected`.
`posts.status` (`POST_STATUSES`): `new`, `skipped`, `done`, `error`. Оба значения защищены CHECK-ограничением.

Переходы канала:

| Из → в | Кто | Когда |
|---|---|---|
| — → `new` | `queue_channel` (`core/collector/channels.py`) через `channels_add` | канал добавлен; при «Быстром анализе» `analyze_only=true` |
| `new` → `backfill` | `resolve_step` (`core/collector/worker_tasks.py`) | канал найден в Telegram (не `analyze_only`) |
| `new` → `review` | `quick_fetch_step` (`worker_tasks.py`) | `analyze_only`: собраны счётчики и выборка текстов |
| `new` → `rejected` | `_reject` в `_fetch_info` (`worker_tasks.py`) | канал не найден, это не канал, либо `tg_id` уже есть у живого канала; причина — в `channels.error` |
| `review` → `backfill` | `approve_review` (`core/collector/channels.py`), `channel_approve` | автор выбрал период 1/3/6/12 месяцев |
| `review` → `rejected` | `reject_review`, `channel_reject` | автор отклонил после быстрого анализа |
| `backfill` → `active` | `backfill_step` (`worker_tasks.py`) | пустая пачка или самое старое сообщение старше `backfill_since`; ставятся `last_polled_at` и `last_recheck_at` |
| `backfill`/`active` → `paused` | `channel_pause` (`web/routes/channels.py`) | пауза из админки |
| `paused` → `active` / `backfill` | `channel_resume` | `active`, если история дочитана (`history_finished`: есть `last_polled_at`), иначе `backfill` |

- Ошибка в `resolve_step`/`backfill_step`/`poll_step`/`recheck_step` (сеть, FloodWait) статус не меняет: канал повторяется на следующем тике.
- `paused` не опрашивается и не догружается, но уже собранные посты продолжают извлекаться; `rejected` из извлечения исключён.

Переходы поста:

| Из → в | Кто | Когда |
|---|---|---|
| — → `new` / `skipped` | `save_posts` (`core/collector/store.py`) | пост с текстом / без текста |
| `skipped` → `new` | `save_posts` (upsert) | у пропущенного поста появился текст; `error` при upsert не сбрасывается |
| `done` → `new` | `save_posts` (`apply_text_change`, `core/collector/store.py`) | текст поста изменился (хеш нормализованного текста другой), а похожесть старого и нового ниже `TEXT_CHANGE_THRESHOLD` (95, `fuzz.ratio`); старый текст уходит в `post_versions`, `posts.text_changed_at` = момент правки. Небольшая правка (похожесть ≥ 95): версия и `text_changed_at` есть, статус `done` остаётся |
| `new` → `skipped` | `_prefilter` (`core/extraction/step.py`); `save_results` (`core/extraction/run.py`) | предфильтр отбросил пост без вызова LLM; модель вернула `skip: true` |
| `new`/`error` → `done` | `save_results` | извлечение сохранено, `posts.error` очищается |
| `new` → `done` / `skipped` | `reuse_extraction` (`core/extraction/reuse.py`), зовёт `_take_batch` до предфильтра | повтор (`origin_post_id` задан), у оригинала есть текущее извлечение: пост получает его копию без LLM (`skipped`, если у оригинала `skip`, иначе `done`) |
| `new` → `error` | `_mark_error` (`step.py`); `save_results` для `batch.failed` | API отклонило пост (`LLMRejected`); модель дважды ответила неверно; для поста нет результата после переспроса |
| `error` → `new` | `retry_errors` (`step.py`), `channel_retry_errors` | кнопка «повторить» в админке; `posts.error` очищается |

- `posts.error` ставят `_mark_error` (текст режется до `ERROR_MAX_LEN` = 1000) и `save_results` (причина из `batch.failed`); очищают `save_results` и `retry_errors`.
- Пост в `error` воркер сам не берёт, пока человек не нажмёт «повторить».
- Копия извлечения у повтора: `cost_usd = 0`, `snapshot_hash` и `model` оригинала, `data` — копия с `post_id` повтора, `quote_ok` пересчитан по тексту повтора, `data["reused_from"] = {"post_id", "extraction_id"}`; прогнозов нет; значения метрик копируются только для активных метрик, применимых к каналу повтора, и только текущей версии. Повтор, у оригинала которого статус `new` (канал оригинала не `rejected`), в выборку шага не попадает и ждёт разбора оригинала. Оригинал `skipped`, `error` или без текущего извлечения — повтор идёт обычным путём (предфильтр, LLM).
- Цитата проверяется кодом, а не моделью (`annotate_quotes`, `core/extraction/quotes.py`; подробности и пороги — `core/extraction/CLAUDE.md`): `quote_ok` = цитата найдена в тексте поста нечётко (`QUOTE_THRESHOLD` = 90); при нечётком совпадении у цитаты и найденного фрагмента должны совпасть отрицания («не», «нет», «без», `not`, `no`) и числа (`numbers_in`), у цифры (`numbers[]`) в цитате должно быть её значение. Утверждение без `quote_ok` не идёт ни в прогнозы, ни в сводку, ни в черновик.
- Отдельно `posts.digest_id` помечает посты, попавшие в сводку (`core/digest/build.py`); статус он не меняет.

## Тик воркера

При старте (до первого тика) `main()` зовёт `sync_prompts_at_startup`, затем `import_at_startup` (`core/env_import.py`): разовый импорт Telegram-переменных из `.env` в базу, ошибка логируется и не останавливает воркер; итог — одна строка `env import: …` (подписи без значений). Подробности — «Telegram: аккаунты, боты, цели».

`tick()` в `worker/main.py` вызывается раз в `TICK_SECONDS` = 60 с (`python -m worker.main`); `--once` — один тик и выход, `--force-poll` — см. ниже. Исключение в тике логируется, цикл продолжается.

Порядок:
1. Сбор: `run_tick` (`core/collector/worker_tasks.py`) — на каждом тике читает **активный аккаунт** Telegram из `tg_accounts` (смена аккаунта в админке применяется со следующего тика; нет активного → `no_account`, статус не `authorized` → `not_authorized`, секреты не читаются → `secret_unreadable`, `settings.telegram_flood_until` в будущем → `flood_wait`, без подключения; подключение при `not_authorized` от сервера переводит аккаунт в `error`; успешное пишет `last_check_at` и `me`). Далее — разбор каналов `new` (в т. ч. `analyze_only`), по одной пачке истории у `backfill` (включая только что разобранные), опрос `active`, у которых `last_polled_at` старше `poll_interval_hours`, затем повторный обход `active`, у которых `last_recheck_at` пуст или старше `recheck_interval_hours` (`recheck_step`: посты с `date` не старше `recheck_window_days` и `deleted_at IS NULL` читаются через `fetch_by_ids`; найденным обновляются `views`, `forwards`, `reactions` и правка текста через `apply_text_change`, пропавшим ставится `deleted_at`, строка остаётся; `last_recheck_at = now`; канал, закончивший историю, получает `last_recheck_at = now`; `TickResult.rechecked` — число опрошенных постов; без LLM). Ошибка одного канала откатывается, остальные идут дальше. FloodWait Telegram до 30 с (`FLOOD_WAIT_INLINE_MAX`) `_request` пережидает внутри тика (сон `seconds + 5 с`, до 2 повторов); дольше — `FloodWaitTooLong` прерывает сбор тика (откат, `telegram_flood_until = now + seconds + 5 с`, код `flood_wait`), а следующие тики пропускают Telegram-часть до этого времени без подключения и запросов (правило 5: ждём указанное время). Шаги LLM, сводка и уведомления идут как обычно.
2. Шаги LLM `LLM_STEPS` по порядку: `channel_quick` → `extraction` → `metric_runs` → `digest` → `profile` (каждый в своей сессии и своём `try`).
3. `record_status` — запись состояния системы.
4. Срочные уведомления: `_send_alerts(status)` — `core/alerts.check_and_send` по только что записанному статусу, в своей сессии с `commit`; без статуса (запись не удалась) шаг пропускается; любое исключение логируется, тик не падает. В лог попадают только имена отправленных событий.
5. Пинг внешнего монитора: `ping_healthcheck(settings, status)` — если задан `HEALTHCHECK_URL`, GET на него, а при `status is None`, `telegram != "ok"` или `deepseek != "ok"` — на `<url>/fail` (в т. ч. `flood_wait`); таймаут 5 с; любое исключение глотается, в лог — только имя класса (URL содержит токен). Без `HEALTHCHECK_URL` запросов нет.

Пульс: `touch_heartbeat()` (`worker/main.py`) обновляет mtime файла `HEARTBEAT_PATH` (`/tmp/heartbeat`; ошибки глотаются) после сбора, после каждого шага LLM (внутри `run_llm_steps`, параметр `heartbeat`, в том числе после упавшего шага) и после `record_status`. Healthcheck контейнера `worker` (`docker-compose.yml`): `python -c` проверяет, что mtime `/tmp/heartbeat` не старше 30 мин (1800 с); файла нет или он старше — `unhealthy` (`interval` 60 с, `timeout` 10 с, `retries` 3, `start_period` 120 с). Сам Docker контейнер не перезапускает — это делает cron на сервере (`docs/DEPLOY.md`). Логи всех сервисов ротируются драйвером `json-file` (`max-size` 10m, `max-file` 5; якорь `x-logging` в compose).

Лимиты за тик:
- `EXTRACTION_BATCHES_PER_TICK` = 10 пачек извлечения (в пачке до `BATCH_SIZE` = 8 постов; сначала поток (`is_backfill=false`), затем история).
- `METRIC_RUN_BATCHES_PER_TICK` = 10 пачек пересчёта метрик (на все заявки вместе).
- `quick_analysis_step` и `profile_step` — по 5 каналов (`max_channels`); `digest_step` — не более одной сводки.

`run_llm_steps(settings, session_factory, steps=None, heartbeat=touch_heartbeat)` возвращает `LLMStepsResult` (`results`, `auth_failed`, `last_error`):
- Перед шагами в своей сессии проверяется модель каждого шага (`registry.model_ready`; маршрут шага — `STEP_ROUTES`: `channel_quick`, `extraction`, `metric_runs` → `metric_run`, `digest`, `profile`; нет своей модели — `default`). Модель не готова (нет ключа, выключена модель или провайдер) — пропускается только этот шаг, остальные идут; `log.warning` один раз за процесс на пару (шаг, причина) (`_warned`). Сбой самой проверки (нет базы) — `log.exception`, все шаги пропущены. `DEEPSEEK_API_KEY` годится только как запасной ключ провайдера `kind = deepseek` без ключа в базе.
- `LLMAuthError` — предупреждение, `auth_failed=True`, оставшиеся шаги тика пропускаются; следующий тик пробует снова.
- `BudgetExceeded` — предупреждение, шаг стоит до следующего тика; остальные шаги идут. `PeakHoursDeferred` — info, то же самое. Ни то, ни другое не пишется в `last_error`.
- Любое другое исключение — `log.exception`, `last_error = (шаг, текст)`, следующие шаги идут.
- Что делают сами шаги при ошибках шлюза — в таблице раздела «Шлюз LLM».

`force_poll`: `run_tick` опрашивает все `active` каналы, не дожидаясь `poll_interval_hours`. В режиме цикла флаг действует на каждый тик; compose запускает воркер без него.

`record_status` (`worker/main.py`) в конце тика пишет `settings.worker_status` через `build_status`/`write_status` (`core/worker_status.py`); сбой записи логируется и не пробрасывается (возвращает записанный статус или `None`). Ошибка шага LLM приоритетнее ошибки сбора; без новой ошибки сохраняется прежняя. Поля — в разделе «Состояние системы».

## Шлюз LLM

Единственная точка вызова LLM — `call_llm` в `core/llm_gateway/client.py` (`openai` импортируется только там). Повторы и фейковый `client` — в `core/llm_gateway/CLAUDE.md`.

Выбор модели: `resolve_model` (`core/llm_gateway/registry.py`) берёт явный `model_id`, иначе модель маршрута `purpose` из `settings.llm_routes` (`base_purpose`, неизвестный и `ping` — `default`; `null` — тоже `default`). Нет модели, она или её провайдер выключены — `LLMError` без записи в `llm_usage`; на другую модель шлюз сам не переключается. Цены, часы пик, `json_mode`, `max_output_tokens`, адрес и ключ — у модели и её провайдера (`llm_models`, `llm_providers`); `thinking` передаётся только провайдеру `kind=deepseek`. Бюджет (лимит и резерв) — общий для всех моделей. Клиенты `openai` кешируются по (провайдер, `updated_at` провайдера): смена ключа или адреса даёт новый клиент.

Пробные прогоны в админке (извлечение, метрика, сводка, профиль, черновик) принимают необязательное поле `model_id`: роут проверяет модель (`resolve_model`, ошибка — 400) и зовёт ядро с `functools.partial(llm, model_id=...)`; без поля берётся модель задачи. Это способ сравнить модели на одних и тех же постах; результат показывает модель и цену прогона (`web/routes/llm.py`: `model_choices`, `trial_llm`). `python -m core.llm_gateway.ping --model <id>` проверяет конкретную модель.

Прогон по эталону (`POST /prompts/{id}/gold-run`, `web/routes/prompts.py`) — тоже пробный: `purpose=extraction_trial`, синхронно, `model_id` как выше. `run_gold` пишет `gold_runs` (модель, цена, оценки), роут коммитит и ведёт на `/gold`; бюджет, часы пик, `LLMError` и пустой эталон — откат и 400, строка не пишется.

`call_llm(session, *, purpose, priority, system, user, json_mode=True, thinking=False, items=None, max_tokens=None, model_id=None, ...)` → `LLMResult` (`text`, `data`, `cost_usd`, `usage`, `model` — имя модели у провайдера, `model_id`). `priority` — `daily` или `backfill`; `items` — число постов в пачке (для средней цены); `thinking` по умолчанию выключен. `llm_usage.model` — имя модели, `llm_usage.model_id` — её номер. `json_mode=True` просит JSON: `response_format` уходит, только если `json_mode` включён и у модели; ответ разбирается после снятия обёртки ```` ```json ````, невалидный — `LLMBadResponse`.

Лимит ответа `max_tokens` (ограничивает цену «убежавшего» ответа) шлюз передаёт всегда: явный параметр, иначе по `base_purpose` из `MAX_TOKENS` (`core/llm_gateway/client.py`), иначе `DEFAULT_MAX_TOKENS`; если у модели задан `max_output_tokens`, берётся меньшее. У `*_trial` лимит рабочего `purpose`.

| base purpose | `max_tokens` |
|---|---|
| `extraction`, `digest` | 16000 |
| `metric_run`, `draft`, `profile` | 4000 |
| `channel_quick` | 2000 |
| `ping` | 50 |
| остальные | 8000 (`DEFAULT_MAX_TOKENS`) |

Ответ, обрезанный по лимиту (`finish_reason == "length"`), — `LLMBadResponse` «ответ обрезан по max_tokens»; строка `llm_usage` пишется (`ok=false`, `error="truncated by max_tokens"`, настоящая цена). Вызывающие обрабатывают его как любой негодный ответ.

Бюджет (ключи `settings`, чтение — `get_setting`) общий для всех моделей:
- `monthly_limit_usd` (20) и `reserve_usd` (8): траты месяца (UTC) считает `month_spent` по `llm_usage`.
- Часы пик — у модели (`llm_models.peak_hours_utc`, `[]` — пиков нет): часы UTC, начало включительно, конец нет; интервал с началом больше конца переходит через полночь. Ключ `settings.peak_hours_utc` шлюз больше не читает.
- Цены — у модели (`llm_models.prices`): USD за 1 млн токенов — `input`, `input_cached`, `output`, `peak_multiplier` (в пик цена × множитель). Ключ `settings.llm_prices` шлюз больше не читает; запасных цен в коде нет.
- Кеш входа: `prompt_tokens_details.prompt_cache_hit_tokens` (DeepSeek), иначе `usage.prompt_cache_hit_tokens`, иначе `prompt_tokens_details.cached_tokens` (OpenAI).
- Границы ввода в админке: `monthly_limit_usd` > 0 и ≤ `MAX_MONTHLY_LIMIT_USD` (100; выше — поднимать константу в коде), `reserve_usd` от 0 до лимита (`web/routes/settings.py`). Цены и часы пик вводятся только в форме модели на `/llm`: `input` и `output` строго > 0, `input_cached` ≥ 0, `peak_multiplier` ≥ 1; разбор — `parse_prices` и `parse_peak_hours` из `web/routes/settings.py` (форм цен и пиков на `/settings` нет).
- `check_budget` (`core/llm_gateway/pricing.py`): `daily` — `BudgetExceeded`, если траты ≥ `monthly_limit_usd`, пик не мешает; `backfill` — `BudgetExceeded`, если траты ≥ `monthly_limit_usd - reserve_usd` (резерв только для `daily`), иначе `PeakHoursDeferred` в пик. Бюджет проверяется раньше пика.

Допустимый перерасход (проверка бюджета неатомарна):
- `check_budget` читает траты до вызова, а строка `llm_usage` пишется после ответа. Если несколько вызывающих проверили бюджет одновременно, каждый видит один и тот же остаток и все вызывают LLM. Замок на весь вызов LLM заблокировал бы веб и воркер на время ответа, поэтому не ставим: это сознательное допущение.
- Верхняя граница перерасхода: число одновременных вызывающих (воркер + открытые запросы админки) × цена одного вызова. Цена одного вызова ограничена `max_tokens` (таблица выше) плюс вход; в пик цена умножается на `peak_multiplier`.
- Неудачные вызовы (сеть, таймаут, 429, 5xx, `LLMRejected`) пишутся с `cost 0`, хотя провайдер мог их посчитать: в `llm_usage` такие траты не видны, и `month_spent` их занижает.
- Страховка от обоих эффектов — жёсткий лимит расходов в кабинете провайдера (у DeepSeek — platform.deepseek.com): месячный лимит в админке остаётся мягким.

Запись и коммит:
- Шлюз сам пишет строку `llm_usage` и делает `session.commit()` — в том числе коммитит всё, что вызывающий успел добавить в сессию.
- Поэтому вызывающий зовёт LLM до своих изменений и сохраняет результат после; при отказе — `session.rollback()` (так сделаны `web/routes/*`).
- Платный ответ записывается всегда, даже негодный (`LLMBadResponse`): цена учтена, а `cost_usd` вызывающему не возвращается.

`purpose` (пишется в `llm_usage.purpose`, `priority` — в `llm_usage.priority`):

| purpose | Кто зовёт | priority |
|---|---|---|
| `extraction` | `extraction_step`; `post_reextract` | `daily` (поток, `post_reextract`) / `backfill` (история) |
| `metric_run` | `metric_runs_step` | `backfill` |
| `channel_quick`, `profile`, `digest`, `draft` | шаги воркера; `profile_rebuild`, `digests_build`, `draft_create` | `daily` |
| `extraction_trial`, `metric_trial`, `digest_trial`, `profile_trial`, `draft_trial` | пробные прогоны в админке | `daily` |
| `ping` | `python -m core.llm_gateway.ping` | `daily` |

`base_purpose` (`core/llm_gateway/purposes.py`, реэкспорт в `stats.py`) сводит `*_trial` к рабочему (`metric_trial` → `metric_run`): цена пробного прогона считается по истории настоящего.

Исключения (все — подклассы `LLMError`; шаги воркера ловит `run_llm_steps`, см. «Тик воркера»):

| Исключение | Когда | Что в `llm_usage` | Что делает вызывающий |
|---|---|---|---|
| `BudgetExceeded` | `check_budget`: лимит (`daily`) или лимит минус резерв (`backfill`) | ничего | `extraction_step`, `metric_runs_step` (`core/extraction/step.py`, `core/metrics/runs.py`): шаг кончается, посты `new`, заявка `running`; `web/routes/*`: откат, 400 «Месячный лимит расходов на LLM исчерпан.»; пробный прогон извлечения (`web/routes/prompts.py`): готовые строки + предупреждение |
| `PeakHoursDeferred` | `backfill` в часы пик модели | ничего | `extraction_step`: пропускает только историю (поток уже обработан); `metric_runs_step`: шаг кончается; веб зовёт только `daily` и ловит его для порядка |
| `LLMRejected` | HTTP 4xx, кроме 401/403/429; без повторов | `ok=false`, токены 0, `error` с текстом API | `split_on_reject`: пачка делится пополам до одного поста — `extraction_step` ставит ему `error`, `metric_runs_step` пропускает, курсор идёт дальше; `quick_analysis_step`/`profile_step`: ошибка сохраняется в канале, повтор только кнопкой; `digest_step`: попытка в `digest_attempts`; `post_reextract`: пост `error`, 400; прочие `web/routes/*`: «Ошибка обращения к LLM: …» |
| `LLMAuthError` | HTTP 401/403; без повторов; текст API не пишется (в нём может быть ключ) | `ok=false`, `error` = `LLMAuthError: HTTP <код>`; в тексте исключения — имя провайдера | шаги пробрасывают; `run_llm_steps`: `auth_failed`, остальные шаги тика пропущены; веб: «Ошибка обращения к LLM: …» |
| `LLMBadResponse` | пустой ответ, не JSON, не объект; ещё `run_metric_only` — нет `values` | `ok=false`, **настоящие** токены и цена, `error` с причиной; для «нет `values`» шлюз пишет `ok=true` | `extract_posts`, `build_digest`, `create_draft`, `build_profile`, `analyze_quick` повторяют до `MAX_ATTEMPTS` = 2, затем `ExtractionFailed` (посты `error`), `DigestFailed` (попытка слота), `DraftFailed`, ошибка в канале; `metric_runs_step` — одна повторная попытка той же пачки сразу, второй негодный ответ — пачка пропускается (курсор вперёд, `done` растёт, значений нет, `log.warning`) |
| `LLMError` | нет ключа у провайдера модели; модель или провайдер выключены или не найдены; повторы исчерпаны (сеть, 429, 5xx); иная ошибка API | нет ключа, модель не выбрана — ничего; иначе `ok=false`, токены 0 | `extraction_step`, `metric_runs_step`: шаг кончается, `log.error`; шаги профиля, быстрого анализа, сводки: пробрасывают, `run_llm_steps` пишет `last_error`; веб: 400 «Ошибка обращения к LLM: …» |

`split_on_reject(items, call, on_result, on_reject)` (`core/llm_gateway/split.py`): при `LLMRejected` делит пачку пополам и повторяет каждую половину; удачная часть сразу уходит в `on_result` (вызывающий сохраняет и коммитит), отвергнутый одиночный пост — в `on_reject`. Остальные исключения летят наружу, уже обработанные части не теряются. Используют `extraction_step`, `metric_runs_step`, пробный прогон извлечения.

Оценка в админке: `estimate_cost(session, purpose, n_posts, model_id=None)` = `n_posts` × `avg_cost_per_item(session, purpose, model_id)` (сумма цен ÷ сумма `items` по успешным вызовам `base_purpose`). Без `model_id` берётся модель, назначенная на задачу (`registry.routed_model_id`); история считается только по ней (`llm_usage.model_id`). У модели без истории — запасные цены за пост, даже если есть история другой модели: `FALLBACK_COST_EXTRACTION` 0.0005 (всё, кроме двух ниже), `FALLBACK_COST_METRIC_ONLY` 0.0001 (`metric_run`), `FALLBACK_COST_DIGEST` 0.0005 (`digest`, за пост на входе). `cache_share(session, purpose, model_id=None)` фильтрует так же. `model_stats(session, now, days=30)` — по каждой модели с вызовами за окно: `calls`, `ok_share`, `cost`, `avg_post_cost` (только `extraction`, ok, `items > 0`), `avg_input` (`input_tokens + cached_tokens`) и `avg_output` по успешным вызовам; модели без вызовов в словаре нет.

## Промпты и снимки

Версии лежат в таблице `prompts` (`kind`, `version`, `text`, `note`, `is_active`). `kind` из `PROMPT_KINDS` (CHECK `ck_prompts_kind`): `extraction`, `metric_only`, `digest`, `channel_quick`, `profile`, `draft`. Рабочий текст берёт `active_prompt(session, kind)` (`core/prompts.py`); у kind без активной версии — `LookupError`.

- Файлы `prompts/<kind>_v<N>.md` — только стартовые тексты. Править файл уже загруженной версии бесполезно: в базе она не перезаписывается. Новый текст — новая версия.
- `sync_prompt_files`: вставляет отсутствующие пары (`kind`, `version`) (`ON CONFLICT DO NOTHING`); существующую версию и активную не трогает. Если у kind нет активной, активной становится наибольшая вставленная. Файл с чужим именем или неизвестным kind пропускается с предупреждением; `README.md` игнорируется.
- `sync_prompts_at_startup` (своя сессия, исключения не пробрасывает: таблицы может ещё не быть) зовут `web/app.py` и `worker/main.py` при старте.
- Не больше одной активной версии на kind: частичный уникальный индекс `uq_prompts_active_kind`. `activate` (`POST /prompts/{prompt_id}/activate`) сначала снимает флаг с прежней, затем ставит новый.
- `create_version` (`POST /prompts/{kind}`): неактивная версия `max(version) + 1`; `ValueError` для неизвестного kind, пустого текста и текста длиннее `PROMPT_TEXT_MAX` = 50 000 символов (веб отвечает 400 с сообщением, форма сохраняет ввод); гонку номеров отбивает `uq_prompts_kind_version` (веб ловит `IntegrityError`). Текст существующей версии не правится.
- Старые версии не удаляются; код ничего не удаляет из `prompts`.

Снимок и хеш (только извлечение):
- `build_prefix(prompt_text, metrics_block, topics, schema_version)` (`core/extraction/build.py`) собирает префикс: текст промпта + описание схемы по версии (`schema_description(topics, version)`; версия — `prompt.version` промпта `extraction`, для версий ниже 3 текст прежний; с v3 в нём добавлены поля `claims[].origin`, `forecast.condition`, `numbers[].indicator` и темы списком «код — название: подсказка») + темы (коды из `settings.topics`, `load_topics(session)`) + блок метрик канала. Блок метрик, список тем и версия описания входят в префикс, поэтому включение метрики, правка списка тем и новая версия метрики меняют хеш; при шести стандартных темах и версии ниже 3 хеш совпадает с записанным у извлечений, сделанных при списке тем из кода.
- `save_snapshot(session, text, prompt_id)` кладёт префикс в `prompt_snapshots` под `sha256` (UTF-8) и возвращает хеш; повтор не меняет строку (`prompt_id` остаётся от первого записавшего). Зовёт `save_results` (`core/extraction/run.py`).
- У извлечения (`extractions`) хранятся `snapshot_hash` (FK на `prompt_snapshots.hash`) и `model` (из `LLMResult.model`). Версия промпта — только через `prompt_snapshots.prompt_id` (может быть `NULL`, например у пробного прогона).
- Остальные kind снимков не пишут: `metric_only`, `digest`, `channel_quick`, `profile`, `draft` берут активный текст без хеша.

## Метрики и версии

Метрика — строка `metrics`, а не код: `code` (уникален, `CODE_RE`, не меняется), `name`, `instruction`, `type` (`METRIC_TYPES`), `params`, `applies_to`, `group_name`, `status` (`draft` / `active` / `off`), `version`, `history`. Создаёт `create_metric` (версия 1, по умолчанию `draft`), меняет `update_metric` (`core/metrics/store.py`). Длины (после `strip`): `name` не длиннее `METRIC_NAME_MAX` = 200, `instruction` — `METRIC_INSTRUCTION_MAX` = 4000; больше — `ValueError` по-русски до любых изменений (веб — 400). Цель канала (форма «Добавить канал» и карточка) — не длиннее `CHANNEL_PURPOSE_MAX` = 1000 (`web/routes/channels.py`, 400); `maxlength` в полях форм — только удобство.

Версии:
- Версию повышают только изменения `instruction`, `type`, `params` (`VERSIONED_FIELDS`), и только если значение реально отличается. Прежнее состояние дописывается в `metrics.history` (`version`, `instruction`, `type`, `params`, `changed_at`), `version` растёт на 1. История не удаляется.
- `name`, `group_name`, `applies_to` (`PLAIN_FIELDS`) и статус версию не меняют.
- `metric_values` уникальны по (`post_id`, `metric_id`, `metric_version`): `save_values` делает upsert. Значения старых версий остаются под своим номером; графики и агрегаты берут только текущую версию.
- Новая версия не пересчитывает старые посты сама: нужна заявка на пересчёт.
- `save_values` отбрасывает с предупреждением неизвестные или неактивные коды и значения, не прошедшие `validate_value`.

Где считать (`applies_to`): ровно один ключ — `{"all": true}`, `{"roles": [...]}` или `{"channel_ids": [...]}` (`validate_applies_to`). `applies` совпадает по `role_main` или `role_extra` канала; невалидный `applies_to` не применяется нигде. Проверка идёт на каждой пачке (`active_metrics_for`, `applicable_channel_ids`): смена роли канала или области действует со следующей пачки, уже сохранённые значения не удаляются.

Откуда значения:
- Извлечение: блок «Метрики» в префиксе для активных метрик канала; значения сохраняются с `extraction_id`.
- Пересчёт по истории и пробный прогон — режим «только метрика» (`run_metric_only`, `core/metrics/only.py`): одна метрика, пачка до `METRIC_ONLY_BATCH` = 20 постов, активный промпт `metric_only`. Сам ничего не сохраняет; ответ без объекта `values` — `LLMBadResponse`, `null` значит «нет значения». Пробный (`trial_run` в `web/routes/metrics.py`, `purpose=metric_trial`) показывает таблицу и не пишет в базу.

Пересчёт (`core/metrics/runs.py`, таблица `metric_runs`):
- `create_run` — только для `active` метрики; запоминает `metric_version`; `total` — посты без значения этой версии. Пустой `channel_ids` — все каналы, кроме `rejected`, к которым метрика применима; `since` — нижняя граница даты поста.
- Статусы (`METRIC_RUN_STATUSES`): `pending` → `running` → `done` / `stopped`. Берутся посты `done` с текущим извлечением, сначала новые (`date desc, id desc`).
- Курсор `cursor_date` / `cursor_post_id` — последний отправленный пост; следующая пачка строго после него, поэтому пост уходит в модель не более раза за заявку, даже без значения. Курсор двигается после каждой сохранённой части, рестарт воркера продолжает. Заявка `done`, когда после курсора постов нет; пустой ответ модели её не завершает. `done` — отправлено постов, `values_saved` — сохранено значений.
- Метрика выключена — заявка пропускается и ждёт включения. Версия метрики сменилась — заявка `stopped` (значения легли бы под новую версию), нужна новая. Статус перечитывается перед каждой пачкой, поэтому остановка из админки действует со следующей. Ошибки шлюза — в таблице раздела «Шлюз LLM».

Агрегаты (`core/metrics/aggregate.py`): только текущая версия, календарные месяцы по дате поста в UTC. `number` / `scale` → `avg`, `boolean` → `share` (линия); `choice` → `shares`, `list` → `counts` по `LIST_TOP` = 10 самых частых за весь период (столбцы); `text` не агрегируется (`chartable`). Значения неверной формы пропускаются.

## Настройки (таблица settings)

Таблица `settings`: `key` → JSON `value`. Доступ только через `get_setting` / `set_setting` (`core/db/settings.py`); `set_setting` — upsert, коммитит вызывающий. Значение по умолчанию живёт в коде у читателя: ключа может не быть. Стартовые значения кладут миграции `0002`, `0004` и `0018`; в «по умолчанию» — значение из кода, в скобках начальное из миграции, если оно другое.

| Ключ | Смысл | По умолчанию | Читает / пишет |
|---|---|---|---|
| `monthly_limit_usd` | месячный лимит расходов, USD | 20 | читает `core/llm_gateway/client.py`, `web/routes/settings.py`, `web/templating.py`; пишет `web/routes/settings.py` (`save_limits`); правила — «Шлюз LLM» |
| `reserve_usd` | резерв для `daily` | 8 | как `monthly_limit_usd` |
| `peak_hours_utc` | часы пик UTC (устарел) | `[[1, 4], [6, 10]]` | никто не читает и не пишет (часы пик — у модели, `llm_models.peak_hours_utc`, форма на `/llm`); миграция 0016 перенесла значение в сидовую модель; ключ остаётся в базе |
| `llm_prices` | цены за 1 млн токенов (устарел) | нет | никто не читает и не пишет (цены — у модели, `llm_models.prices`, форма на `/llm`); миграция 0016 перенесла значение в сидовую модель; ключ остаётся в базе |
| `llm_routes` | назначение моделей на задачи: `{"default": id модели, "extraction" \| "metric_run" \| "digest" \| "draft" \| "channel_quick" \| "profile": id \| null}`; `null` — значит `default` | миграция 0016: `default` = сидовая модель `deepseek-flash`, остальные `null` | читает и пишет `core/llm_gateway/registry.py` |
| `confidence_scale` | уровень уверенности прогноза → вероятность: список `{level, hedges, probability}` | `[]` (миграция: уровни 0–6) | читает `core/extraction/run.py` (`save_results`), `web/routes/settings.py`; пишет `save_confidence` (меняются только вероятности; в той же транзакции `recompute_probabilities` пересчитывает `forecasts.probability` всех прогнозов) |
| `digest_times` | слоты сводки, `HH:MM` по Asia/Tbilisi | `[]` (`["08:30", "19:00"]`) | читает `core/digest/schedule.py`, `web/routes/digests.py`, `web/routes/settings.py`; пишет `save_digest_times` |
| `roles` | список ролей каналов | `[]` (6 ролей) | читает `core/collector/channels.py` (`update_card`), `core/profile/quick.py`, `core/profile/profile.py`, `web/routes/metrics.py`, `web/routes/channels.py`; пишет `save_roles` |
| `schools` | список «школ» каналов | `[]` | читает `core/collector/channels.py`, `web/routes/channels.py`; пишет `save_schools` |
| `poll_interval_hours` | как часто опрашивать `active` канал | 3.0 (`DEFAULT_POLL_INTERVAL_HOURS`; не число или ≤ 0 — тоже 3.0) | читает `poll_interval` в `core/collector/worker_tasks.py`; из админки не меняется |
| `recheck_interval_hours` | как часто перечитывать свежие посты `active` канала (повторный обход) | 24 (`DEFAULT_RECHECK_INTERVAL_HOURS`; не число или ≤ 0 — тоже 24) | читает `recheck_interval` в `core/collector/worker_tasks.py`; из админки не меняется |
| `recheck_window_days` | насколько глубоко обход: посты не старше этого числа суток | 3 (`DEFAULT_RECHECK_WINDOW_DAYS`; не число или ≤ 0 — тоже 3) | читает `recheck_window` в `core/collector/worker_tasks.py`; из админки не меняется |
| `request_pause_seconds` | пауза между запросами к Telegram | 1.0 (`DEFAULT_REQUEST_PAUSE_SECONDS`; не число или < 0 — тоже 1.0) | читает `request_pause` в `core/collector/channels.py`; из админки не меняется |
| `telegram_flood_until` | до какого времени не слать запросы в Telegram после длинного FloodWait (ISO UTC) | нет ключа (`None`); не строка или не дата — игнорируется | пишет `run_tick` (`now + seconds + 5 с`), читает `flood_until` в `core/collector/worker_tasks.py`; из админки не меняется |
| `worker_status` | состояние после тика | нет (`None`) | пишет `write_status` (`core/worker_status.py`) из `record_status`; читают `build_status`, `web/routes/settings.py`, `web/templating.py`; поля — «Состояние системы» |
| `digest_attempts` | попытки сборки сводки текущего слота | нет (`None`) | пишет и сбрасывает `digest_step`, читает `_slot_attempts` (`core/digest/schedule.py`); ключ — `DIGEST_ATTEMPTS_KEY`; «Сводки, профиль, прогнозы, черновики» |
| `env_import` | отметка разового импорта Telegram-переменных из `.env`: `{"done_at": ISO, "imported": [подписи без значений]}` | нет (`None`) | пишет и читает `core/env_import.py` при старте воркера; «Telegram: аккаунты, боты, цели» |
| `notify_routes` | маршруты уведомлений: `{"urgent": id цели \| null, "digest": id цели \| null}`; цель — только `kind='notify'` | `{"urgent": null, "digest": null}` | читает и пишет `core/telegram_setup.py` (`notify_routes`, `set_notify_route`, `notify_target`); «Telegram: аккаунты, боты, цели» |
| `alerts_state` | состояние срочных уведомлений: `{event: {"state": "bad"\|"ok", "sig": str, "sent_at": ISO\|null}}` | `{}` | пишет и читает `check_and_send` (`core/alerts.py`); только после успешной отправки; «Срочные уведомления» |
| `topics` | список тем постов: `[{"code", "title", "hint"}]` (`hint` — пояснение для промпта) | `DEFAULT_TOPICS` в `core/topics.py` (те же шесть тем; миграция `0018`: шесть тем — `sanctions_trade`, `money_markets`, `war_security`, `energy_commodities`, `politics`, `other`) | читает `load_topics(session)` (`core/topics.py`: битое значение — умолчание `DEFAULT_TOPICS`, битая строка пропускается) — `core/extraction/run.py`, `core/extraction/gold.py`, `core/profile/quick.py` (быстрый анализ), `web/routes/channels.py` (фильтр по теме, подписи, совет быстрого анализа; подпись неизвестного кода — сам код); пишет `save_topics` на `/settings` (`parse_topics`: коды существующих тем не меняются и не удаляются, правятся `title`/`hint`, новая тема — одна строка, код `^[a-z][a-z0-9_]{1,39}$`, не занят) |

- Админка (`web/routes/settings.py`) пишет ключи группами: `apply` проверяет ввод и сохраняет всё одной транзакцией; ошибка ввода ничего не меняет.
- Новый ключ: читать только через `get_setting` с дефолтом в коде, добавить строку в таблицу. Начальное значение — миграцией.
- Известное нарушение: `_roles` в `web/routes/channels.py` читает `roles` через модель `Setting`, минуя `get_setting`.
- Секреты в `settings` не хранятся: `SECRETS_KEY` — в окружении (`DEEPSEEK_API_KEY` — запасной ключ провайдера `deepseek` без ключа в базе), ключи провайдеров LLM — в `llm_providers.api_key_enc` зашифрованными, секреты Telegram — в `tg_accounts`/`tg_bots` зашифрованными (`core/secrets_box.py`, доступ — `core/telegram_setup.py`).

## Сводки, профиль, прогнозы, черновики

Подробные инварианты `core/bot.py`, `core/drafts.py`, `core/forecasts.py` — здесь; `core/CLAUDE.md` — только карта модулей верхнего уровня и ловушки, `worker/CLAUDE.md` — правила правки тика. Внутренности `core/digest/` и `core/profile/` — в их `CLAUDE.md`.

Сводка (`core/digest/`):
- Расписание: `settings.digest_times` (`HH:MM`, `APP_TZ` = Asia/Tbilisi; в базе UTC). `due_slot` берёт только последний наступивший слот не старше `SLOT_LOOKBACK` = 48 ч; слот закрыт, если есть сводка с `created_at` не раньше него (любая, и ручная). Слоты, пропущенные в простое, дают одну сводку. Мусорные строки времени пропускаются.
- Отбор (`collect_input`): пост ждёт сводку, если он `done`, `is_backfill = false`, текущее извлечение не `skip`, `digest_id IS NULL`, `deleted_at IS NULL` (пост не удалён в Telegram; то же условие у `digest_expired_7d`), `origin_post_id IS NULL` (только собственные посты: повтор поста, оригинал которого в базе, в сводку не входит и `digest_id` не получает; то же у `digest_expired_7d`; пробная сводка по `digest_id` берёт посты как раньше) и `posts.created_at` (момент сбора, не дата публикации) не старше `MAX_AGE` = 72 ч. В элементе поста входа ключ `forwarded: true` есть только у пересылки из канала вне базы (`fwd_from_chat_id IS NOT NULL`, `origin_post_id IS NULL`); у остальных постов ключа нет. Поздно собранный пост попадает в ближайшую сводку; старше 72 ч — не попадёт никогда (и пост, не поместившийся в `MAX_POSTS`, если сводки подряд не успели его забрать).
- Связь пост↔сводка — `posts.digest_id`. Его ставят только постам, ушедшим в модель: в сводку берутся не более `MAX_POSTS` = 400 самых новых по `posts.date`, остальные (старейшие) остаются без `digest_id` и ждут следующую сводку, пока не старше `MAX_AGE`. Число оставшихся — `digests.content["left_posts"]` (в старых сводках ключа нет, это 0); страница сводки показывает «Ждут следующей сводки: N», если N > 0. `period_from`/`period_to` — только для показа.
- В модель уходят только утверждения и события с `quote_ok is True`. `clean_stories` выбрасывает чужие `post_ids` (нет во входе или пост другого канала, чем позиция), каналы не из входа, пустые позиции и сюжеты; ключ сюжета, не проходящий `STORY_KEY_RE`, заменяет на `story-<N>`, повторы — на `<key>-2`, `<key>-3` (сюжет из-за ключа не теряется; `continues` не меняется). Сводка, у которой отброшены все сюжеты, всё равно сохраняется, иначе те же посты уходили бы в модель каждый тик. Сюжет — `key`, `title`, `positions` и (после `clean_stories`, функция `add_sources`) `first_post_id` (самый ранний по `posts.date` пост сюжета) и `echo` — `[{"channel_id", "post_id"}]`: повторы постов сюжета в каналах, отличных от канала оригинала, по одному на канал (самый ранний); считается по базе на момент сборки, в старых сводках полей нет; `previous_stories` (ключи и заголовки прошлой сводки) нужны для `continues`.
- Нет постов → ни вызова LLM, ни записи, ни уведомления; слот остаётся открытым до 48 ч, шаг смотрит заново каждый тик.
- Замок сборки: `digest_lock` (`core/digest/build.py`) — advisory-замок PostgreSQL `pg_try_advisory_lock(DIGEST_LOCK_KEY)` на отдельном соединении; он не даёт воркеру и кнопке «Построить сейчас» собрать сводку одновременно (двойной платный вызов, дубль сводки). Охватывает `build_digest` и коммит вызывающего; занят — шаг воркера пропускает тик, кнопка отвечает 400. Это единственное место в проекте, где используется advisory-замок (правило 8: встроенное средство БД, не планировщик и не очередь).
- Повторы: `DigestFailed` и `LLMRejected` пишутся в `settings.digest_attempts` (`slot`, `count`, `last_at`, `error`), не пробрасываются. До `MAX_DIGEST_ATTEMPTS` = 3 попыток на слот, пауза `DIGEST_RETRY_PAUSE` = 15 мин; потом слот не трогают, новый слот начинает с нуля, успех сбрасывает запись. Ошибки бюджета, пика, авторизации, сети пробрасываются и не считаются. Текст ошибки показывает `last_digest_error`.
- Уведомление: сводка коммитится **до** отправки (сбой бота её не теряет). `send_via_target(session, notify_target(session, "digest"), format_notification(...))` — чат и бот берутся из маршрута `digest` в `settings.notify_routes`; маршрута нет — пропуск (`log.info`); `BotError` (в том числе нечитаемый токен бота) — warning, `sent_at` остаётся `NULL`, не повторяется. Ручная сборка (`POST /digests/build`) не уведомляет.

Канал: быстрый анализ и профиль (`core/profile/`):
- `quick_analysis_step`: каналы `review`, у которых в `channels.quick` есть выборка, но нет `suggestion`; пишет `quick["suggestion"]` (роль из `roles`, темы из `settings.topics` (`load_topics`), сторона, цель). Без выборки вызова нет: пишется `{"no_sample": true}`. `LLMBadResponse`/`LLMRejected` → `suggestion = {"error", "failed_at"}`, канал сам не повторяется, только «Повторить анализ» (`channel_quick_retry`). Автор потом выбирает период (`review` → `backfill`).
- `profile_step`: каналы `active` без профиля и без постов `new`; пишет `channels.profile` (статистика `channel_stats` + ответ модели), `profile_text`, `profile_verdict`, `profile_updated_at`. Ошибка модели → профиль со статистикой и `error`, без повтора; чинит «пересчитать» (`profile_rebuild`). Без проанализированных постов вызова нет. В статистике профиля (`channel_stats`) кроме долей реклам, репостов и пропусков — доли постов «только с медиа» (`media_kind` без текста), изменённых после разбора (`text_changed_at` позже `created_at` извлечения) и удалённых (`deleted_at`); у профилей, сохранённых до этих ключей, их нет.
- Остальные ошибки шлюза обоих шагов — в таблице раздела «Шлюз LLM».

Прогнозы (`core/forecasts.py`):
- Источник — `_forecast_rows` в `core/extraction/run.py`: утверждения `kind = forecast` **только при `quote_ok`**; у извлечения `skip` прогнозов нет. `probability` = `probability_for(confidence, confidence_scale)`; уровня нет в шкале → `NULL`. `condition` берётся из `claims[].forecast.condition`, `hedge` — из `claims[].hedge`; пустое или не строка → `NULL`. Условие показывается в строке прогноза (`_forecast_row.html`, «Условие: …»), оговорка хранится, но не показывается. Сохранение шкалы в админке (`save_confidence`) пересчитывает `probability` у всех прогнозов, в том числе неактуальных извлечений и с исходом, одним `UPDATE` (`recompute_probabilities(session, scale)`, только `flush`; коммитит роут в той же транзакции, что и шкалу); при ошибке ввода не меняется ничего.
- Статус не хранится: `forecast_status` считает его из `outcome` и `deadline` по `local_today`: `resolved` (есть исход) / `unverifiable` (нет срока) / `due` (срок прошёл) / `open`. Исход `yes`/`no`/`void` ставит автор (`set_outcome`, `resolved_at` = UTC); `None` очищает.
- Видимы прогнозы текущего извлечения или с исходом. Повторное извлечение поста создаёт новые прогнозы; `carry_outcomes` переносит исход на новый прогноз с тем же текстом (`fuzz.ratio` ≥ `QUOTE_THRESHOLD`, пары один к одному) и снимает со старого — дублей исхода нет. Не нашёлся двойник — старый остаётся видимым с `from_previous`.
- Рейтинг канала (`channel_ratings`): Brier по прогнозам с исходом `yes`/`no` **и** вероятностью (`n`); `void` и прогнозы без вероятности в Brier не входят. Показывается с `MIN_RATED` = 10; сглаживание — к `B_mean`, вес `SMOOTHING_K` = 10; `B_mean` — Brier по всем таким прогнозам всех каналов вместе (канал со ста прогнозами весит в сто раз больше канала с одним), а не среднее по каналам. `hit_share` («доля верных») = верные / учтённые среди `yes`/`no`: верен прогноз с (`probability` > 0.5 или `NULL`) и исходом `yes` либо с `probability` < 0.5 и исходом `no`; ровно 0.5 не учитывается; нет учтённых — `None` (в интерфейсе «—»).

Черновики и публикация (`core/drafts.py`, `core/bot.py`):
- `create_draft(session, digest, story_key)` — по кнопке в админке (не воркер); `purpose=draft`. В вход — сюжет, позиции и до `MAX_POSTS` = 20 постов с цитатами только при `quote_ok`. Ответ `{"text"}` длиннее `MAX_TEXT` = 4000 отвергается, не режется (иначе потеряются ссылки). Ссылки только из входа: ссылкой считается `https?://…` и `t.me/…` без схемы; хвостовая пунктуация `.,;:!?)»"'` отрезается, `t.me/…` сравнивается как `https://t.me/…`; любая ссылка не из `posts[].url` входа — `ValueError("В тексте ссылка не из постов сюжета: …")` (`parse_text(data, allowed_urls)`). Проверка в `generate_draft_text`, поэтому действует и для пробного прогона. 2 попытки, затем `DraftFailed`.
- Статусы `DRAFT_STATUSES`: `draft` → `approved` → `publishing` → `published` (`publishing` — миграция 0015). `update_text` у `approved` возвращает в `draft` (одобрять заново), у `publishing` и `published` — `DraftStateError`. `approve` — только из `draft` с непустым текстом.
- `publish`: только из `approved`, только по `POST /drafts/{draft_id}/publish`; воркер и сводка не публикуют. Строка блокируется `FOR UPDATE` и перечитывается — двойной клик не отправит дважды. `publish(session, draft, target, send=send_message)` шлёт через `send_via_target`: цель — строка `tg_targets` (`kind=publish`), токен — её бота из базы (расшифровывается в момент отправки). На странице черновика — `<select name="target_id">` из `publish_targets` (выбран default); `POST /drafts/{id}/publish` берёт `target_id` (нет — `default_publish_target`; не найден или `kind` не `publish` — 400). Кнопки нет, пока нет ни одного канала публикации. В ленте и на странице опубликованного — подпись канала (`target_id` NULL — «канал удалён»). Нет цели → `PublishError` «Не задан канал публикации — добавьте его в разделе «Разработчик»»; `BotError` (в том числе нечитаемый токен) → `PublishError`; после `BotError` статус возвращается в `approved`. Успех пишет `published_msg_id` и `target_id` (`drafts.target_id`, `ON DELETE SET NULL`).
- Порядок коммита `publish` (защита от двойной отправки, находка 6.3): после проверок и выбора цели статус `publishing` пишется и коммитится ДО отправки (единственный коммит внутри `core/drafts.py`; остальное, как раньше, коммитит вызывающий). Успех → `published` + `published_msg_id` + `target_id` (flush, коммит у роута); `BotError` → `approved` (коммит) и `PublishError`. Если после отправки процесс упал или финальный коммит не прошёл, в базе остаётся `publishing`: повторный `publish` бросает `DraftStateError` «Публикация уже идёт или прервалась — проверьте канал» и ничего не шлёт, `update_text` тоже запрещён. Страница черновика в `publishing` — баннер «Статус публикации неизвестен: проверьте канал» и две кнопки с `hx-confirm`: `POST /drafts/{id}/mark-published` (→ `published`, `published_msg_id` остаётся пустым: сообщение неизвестно) и `POST /drafts/{id}/back-to-approved` (→ `approved`); обе — `resolve_publishing(session, draft, published)`, только из `publishing` (иначе 400), ничего не отправляют. Счётчик «Редакция» в сайдбаре (`nav_counts`) считает `draft`, `approved` и `publishing`.
- Bot API — через `httpx`, без библиотек ботов. Общий `_call(method, token, payload, client=None)` возвращает объект `result`. Токен лежит в URL: ни URL, ни текст исключения `httpx` не логируются и не попадают в `BotError` (только имя класса и `description` из ответа Telegram; токен в нём заменяется на `***`). Собственные INFO-строки `httpx` содержат полный URL, поэтому логгеры `httpx` и `httpcore` — WARNING в воркере (`worker.main.configure_logging`) и MCP (`mcp_server.server.setup_logging`). Любая ошибка → `BotError`; тесты подменяют `send` или транспорт `httpx.MockTransport`.
- Методы: `send_message(chat_id, text, *, token, client=None)` (текст режется до 4096 символов; `token` обязателен, запасного токена из окружения нет), `get_me(token)`, `get_chat(token, chat_id)`, `get_chat_member(token, chat_id, user_id)`.
- `check_publish_target(token, chat_id, *, api=None)` — проверка канала публикации: `getMe` → `getChat` → `getChatMember` бота. Возвращает строку-итог и не бросает `BotError`: `creator` или `administrator` (для каналов — с `can_post_messages`; в группах поля нет, достаточно админа) → «ок: …»; иначе причина (чат не найден, бот не админ, нет права публикации, не состоит в чате).

## Telegram: аккаунты, боты, цели

Всё, что связано с Telegram, лежит в базе (`core/telegram_setup.py` — без Telethon и без сети; ни одна функция не коммитит). Секреты — только шифротекст (`core/secrets_box.py`), расшифровка в момент использования.
- Таблицы: `tg_accounts` (аккаунт-коллектор: `api_hash_enc`, `session_enc`, `login_state_enc`; не больше одного `is_active`), `tg_bots` (`token_enc`), `tg_targets` (`kind` = `publish` / `notify`, `chat_id`, `bot_id`, `is_default`). Уникальны `(kind, chat_id)` и один default на всю таблицу (только у `publish`).
- Формат токена бота — `BOT_TOKEN_RE` (`^\d+:[A-Za-z0-9_-]+$`, `fullmatch`) в `core/telegram_setup.py`: токен попадает в путь URL Bot API, поэтому `/`, `?`, `..` и пробелы недопустимы. `create_bot` при неверном формате бросает `SetupError("Токен бота должен иметь вид 123456:ABC…")` (значение в тексте не повторяется); `POST /dev/bots` проверяет формат до `getMe` и отвечает 400; импорт `BOT_TOKEN` из `.env` с неверным форматом пропускает бота (метка «бот пропущен: неверный формат токена», запроса к Telegram нет, чаты без бота тоже пропускаются).
- Ключ шифрования: `SECRETS_KEY`, а если он пуст — ключ из `POSTGRES_PASSWORD` (запасной; на странице «Состояние системы» об этом предупреждение). Перешифровать секреты с запасного ключа на `SECRETS_KEY` — `python -m core.secrets_rekey` (`core/secrets_rekey.py`, `rekey_all`; `secrets_box.rekey_value` на одно значение). Порядок: 1) задать `SECRETS_KEY` в `.env`; 2) `docker compose up -d` (контейнеры получают новый ключ; секреты пока читаются запасным ключом — вход и боты могут писать «секрет не читается»); 3) `docker compose exec -T web python -m core.secrets_rekey`. Команда обходит `tg_accounts.api_hash_enc`, `session_enc`, `login_state_enc`, `tg_bots.token_enc`, в одной транзакции; значение, читаемое уже новым ключом, не трогает (повторный запуск безопасен); при значении, которое не читается ни тем, ни другим ключом, откатывает всё и выходит с кодом 1, называя таблицу и id (значения не печатаются); без `SECRETS_KEY` выходит с кодом 1. Печатает только счётчики: перешифровано / уже под новым ключом / пустых. Цепочку «старый `SECRETS_KEY` → новый» не поддерживает.
- Цель привязана к боту: `send_via_target` шлёт токеном бота цели; токен не читается (сменился ключ) → `BotError` без секрета.
- Удаление: бота, на которого ссылается цель, удалить нельзя (`SetupError` «Бот используется в канале «…»»); цель из `settings.notify_routes` удалить нельзя; активный аккаунт удалить нельзя. Удаление цели не ломает `drafts` (`target_id` → `NULL`).
- Default: первая цель `publish` становится default; при удалении default он переходит к самой старой оставшейся `publish`; без `publish` default нет.
- Маршруты `urgent` / `digest` — в `settings.notify_routes`; выбрать можно только цель `notify`; маршрут не задан → `notify_target` = `None` (уведомление пропускается).
- `known_secrets(session)` — все читаемые секреты для `redact`; нечитаемые пропускаются.
- Импорт из `.env` — `core/env_import.py`, при старте воркера, один раз (отметка `settings.env_import` есть → ничего). `import_from_env(session, settings, *, get_me, session_from_file)` не коммитит; `import_at_startup` открывает свою сессию, коммитит и ловит исключения (при сбое ничего не сохранено, следующий старт повторит). Отметка и всё созданное — одна транзакция. `BOT_TOKEN` → бот «Бот из .env» (`username` через `getMe`, ошибка → `NULL`); `NOTIFY_CHAT_ID` (при боте) → цель `notify` «Уведомления из .env» в оба пустых маршрута; `PUBLISH_CHAT_ID` (при боте) → цель `publish` «Канал из .env» (первая — default); `TG_API_ID` + `TG_API_HASH` → аккаунт «Аккаунт из .env» без телефона: файл `TG_SESSION_PATH` есть и в нём вход → `session_enc` из `session_from_file`, `authorized`, активный (если активного ещё нет); иначе `new`, не активный, файл повторно не ищется. Id чатов без токена бота пропускаются. После импорта `TG_*`, `BOT_TOKEN`, `NOTIFY_CHAT_ID`, `PUBLISH_CHAT_ID` никто не читает (поля `core/config.py` оставлены только для импорта).
- Вход в аккаунт — `core/collector/accounts.py` (без Telethon; Telegram-вызовы подставляются как `fns`): `start_login` → `code_sent`, `submit_code` → `authorized` или `password_needed`, `submit_password` → `authorized`. Только для неактивного аккаунта с телефоном. Состояние между шагами — `login_state_enc` (шифрованный JSON); код и пароль 2FA не сохраняются. Ошибка входа: `last_error` пишется (flush) до проброса `LoginError`; `CodeExpired` возвращает аккаунт в `new`.

## Состояние системы

Воркер в конце каждого тика пишет `settings.worker_status` (`record_status` → `build_status`/`write_status`, `core/worker_status.py`); админка только читает (`system_state` в `web/routes/settings.py`, `worker_banner` в `web/templating.py`).
- Поля: `ts` (ISO, UTC), `telegram`, `deepseek`, `bot` (в базе есть хоть один бот), `urgent_chat`, `digest_chat` (задан маршрут `notify_routes`), `publish_chat` (есть default-цель `publish`) — последние четыре только «задан/нет», `secrets_key_fallback` (`core.secrets_box.fallback_key_in_use`: `SECRETS_KEY` пуст, ключ выводится из `POSTGRES_PASSWORD`; админка показывает строку «Ключ шифрования секретов» с тоном `warn` и текстом про `SECRETS_KEY` и перешифрование, при явном ключе — «задан», в старом статусе без поля строки нет; воркер пишет `log.warning` один раз при старте, `warn_if_fallback_key`), `posts_new`, `posts_error`, `digest_expired_7d` (число постов, вышедших за последние `EXPIRED_WINDOW` = 7 дней из окна `MAX_AGE` без сводки: `done`, не `is_backfill`, текущее извлечение без `skip`, `digest_id IS NULL`, `deleted_at IS NULL`, `origin_post_id IS NULL`, `created_at + MAX_AGE` в `[now - 7 дней, now)`; `expired_without_digest` в `core/digest/input.py`; админка показывает строку «Посты без сводки за 7 дней», при > 0 тон `warn`, в старом статусе без поля строки нет), `last_error` (`step`, `text`, `at`). Всё по таблицам P5, не по `.env`; `notify_chat` убран (старый статус без новых полей показывает «не задан» до следующего тика). Значение секрета в статус не попадает.
- Диск и база: `disk_free_pct` (свободно, %, 1 знак), `disk_free_gb` (ГБ, 1 знак) — `shutil.disk_usage('/')` внутри контейнера воркера (`build_status(..., disk_usage=...)` подменяется в тестах), `db_size_bytes` — `pg_database_size(current_database())`. Сбой измерения — `None`, статус всё равно пишется. Админка показывает строки «Диск» («свободно N% (M ГБ)», `ok` при ≥ `DISK_FREE_MIN_PCT` = 15, ниже — тон `warn`) и «Размер базы» (МБ/ГБ, без тона); у старого статуса без полей (или с `None`) строк нет.
- `redact(text, settings, extra=())` заменяет значения `DEEPSEEK_API_KEY`, `POSTGRES_PASSWORD`, `MCP_DB_PASSWORD`, `SECRETS_KEY`, `HEALTHCHECK_URL`, производные секреты (материал ключа шифрования `core.secrets_box.key_material` — в том числе выведенный из `POSTGRES_PASSWORD`; пароль из `DATABASE_URL` как есть, через `quote(safe="")` и `quote_plus`; пароль роли `mcp_reader` — `reader_password`) и `extra` на `***` **до** обрезки до 300 символов (обрезанный секрет не утечёт). `build_status` передаёт `extra=[*known_secrets(session), *provider_secrets(session)]` (`api_hash`, строки сессий, состояния входа и токены ботов из базы; ключи провайдеров LLM — `registry.provider_secrets`; нечитаемые пропускаются); `TG_API_HASH` и `BOT_TOKEN` из окружения не редактируются — их никто не читает. Новый секрет из `.env` добавлять в `_secret_values`, секрет из базы — в `known_secrets`.
- `telegram` — код из `run_tick`: `ok`, `no_account`, `not_authorized`, `secret_unreadable`, `flood_wait` (пауза до `telegram_flood_until`; не срочное событие уведомлений) (`no_credentials` и `no_session` убраны: учётные данные и сессия — в базе). Подсказки админки для Telegram, бота и чатов ведут в раздел «Разработчик» (`/dev`; `TELEGRAM_HINTS`, `FLAG_ROWS` в `web/routes/settings.py`); `deepseek` — состояние LLM (имя поля прежнее): `no_key` — хоть одна модель из `llm_routes` (`default` и назначенные) не готова по `registry.model_ready` (нет ключа, выключена модель или провайдер; нет `default` — тоже), `rejected` — `auth_failed` за тик, иначе `ok` (`_deepseek_code(settings, session, auth_failed)`; `no_key` важнее `rejected`). Подписи — `TELEGRAM_LABELS`, `DEEPSEEK_LABELS` (`no_key` — «модель не готова (нет ключа или выключена)»), подсказки ведут в «Модели LLM» (`/llm`); неизвестный код показывается как есть.
- `last_error` живёт, пока его не заменит новая ошибка шага: «здоровый» тик его не стирает. Ошибки бюджета и пика сюда не попадают.
- Баннер «Воркер не работает» — если `parse_ts` не вернул время (статуса нет) или с тика прошло больше `WORKER_STALE` = 5 минут. Сбой чтения статуса баннер не показывает и страницу не ломает.

## Срочные уведомления

`core/alerts.py`: `evaluate(session, status, now)` считает события (`telegram` — код `no_account` / `not_authorized` / `secret_unreadable`; `deepseek` — `rejected`, текст «Ключ LLM не принят: извлечение и сводки остановлены.», ссылка на `/llm`, «восстановлено» — «Восстановлено: ключ LLM снова принимается.» (код `no_key` не событие); `budget` — «Месячный бюджет LLM исчерпан…», «Восстановлено: месячный бюджет LLM больше не исчерпан» — `month_spent >= monthly_limit_usd`; `disk` — `disk_free_pct` из статуса — число и `< DISK_FREE_MIN_PCT` (15), `sig = "low"`, `None` или нет поля — не событие; текст «Мало места на диске сервера: свободно N% (M ГБ)…», ссылка на `/settings`, есть «восстановлено»; `step_error` — `last_error` из статуса, `sig` = шаг + первые 100 символов текста, где каждая группа цифр заменена на `#`, чтобы меняющиеся id, время и счётчики не давали новое сообщение; в сообщении текст исходный), `check_and_send(session, status, *, send, now)` сравнивает их с `settings.alerts_state` и шлёт сообщения.
- Антиспам: `ok → bad` или другой `sig` — сообщение сразу; тот же `bad` — повтор не раньше чем через `ALERT_REPEAT` (6 ч) после `sent_at`; `bad → ok` — одно «восстановлено». `step_error`: одно сообщение на новый `sig`, без повторов и без «восстановлено» (когда ошибка пропала, состояние тихо становится `ok`). Возвращает список отправленного: `event` или `event:recovered`.
- Маршрут — `notify_target(session, "urgent")`, отправка — `send_via_target` (токен бота цели). Нет маршрута, нечитаемый токен или `BotError` — warning в лог один раз за процесс, исключение не пробрасывается, `alerts_state` не меняется: сообщение уйдёт на следующем тике после исправления.
- Тексты — 1–3 строки по-русски, без секретов, в конце ссылка `ADMIN_URL` + `/dev` (telegram), `/llm` (deepseek) или `/settings` (остальное); слова «DeepSeek» в текстах нет — «LLM». Коммитит вызывающий (воркер, подзадача 4.3).

## Защита админки

Авторизации нет (правило 9), поэтому чужая страница в браузере автора не должна менять данные (`web/security.py`, подключено в `web/app.py`).
- `Host` — `TrustedHostMiddleware` (внешний): хост из `ADMIN_URL`, `127.0.0.1`, `localhost`, `testserver`; иначе 400. Защита от DNS-rebinding.
- `OriginCheckMiddleware`: для методов кроме GET/HEAD/OPTIONS `Origin` должен быть в `allowed_origins` (`ADMIN_URL` без пути, `http://127.0.0.1:8000`, `http://localhost:8000`), иначе 403 (`Origin: null` — тоже 403). Нет `Origin`, но `Sec-Fetch-Site` не `same-origin`/`none` — 403. Нет обоих заголовков (curl, healthcheck, TestClient) — запрос проходит: браузер их шлёт всегда.
- Всем ответам: `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`.
- Без логина, сессий и CSRF-токенов; доступ по-прежнему только с `127.0.0.1` (`ports:` в compose).

## Миграции

Файлы — `core/db/migrations/versions/`, цепочка без ветвлений `0001` → `0020`; у каждой есть `downgrade`. `alembic upgrade head` выполняет web при старте (`make migrate` — ручной запуск). Как писать новую миграцию — в `core/db/CLAUDE.md`.

| № | файл | что меняет |
|---|---|---|
| 0001 | `0001_empty.py` | пустая основа, без таблиц |
| 0002 | `0002_channels_posts.py` | `settings` (стартовые `roles`, `schools`, `poll_interval_hours`, `request_pause_seconds`), `channels` (CHECK `ck_channels_status`), `posts` (`uq_posts_channel_msg`, колонка `search` tsvector ru+en, GIN `ix_posts_search`) |
| 0003 | `0003_channel_queue.py` | `channels.tg_id` допускает NULL (канал ставят по username), `channels.error`, частичный уникальный `uq_channels_username_live` (`lower(username)`, кроме `rejected`) |
| 0004 | `0004_llm_usage.py` | `llm_usage`; стартовые `llm_prices`, `peak_hours_utc`, `monthly_limit_usd`, `reserve_usd`, `confidence_scale`, `digest_times` |
| 0005 | `0005_extraction.py` | `prompts` (`uq_prompts_active_kind`, `uq_prompts_kind_version`, `ck_prompts_kind`), `prompt_snapshots`, `extractions` (`uq_extractions_current` — один текущий на пост), `forecasts` |
| 0006 | `0006_metrics.py` | `metrics`, `metric_values` (`uq_metric_values_post_metric_version`) и 5 стартовых метрик в статусе `draft` (`tone`, `argument_type`, `has_primary_source`, `country_needs`, `sanctions_vs_russia_effective`) |
| 0007 | `0007_metric_runs.py` | `metric_runs` (заявки на пересчёт; CHECK статуса) |
| 0008 | `0008_digests.py` | `digests` (`content` JSONB, `period_from`/`period_to`, `sent_at`, `cost_usd`) |
| 0009 | `0009_channel_review.py` | статус `review` в `ck_channels_status`; `channels.analyze_only`, `quick`, `profile`, `profile_text`, `profile_updated_at`, `profile_verdict` (CHECK `ck_channels_profile_verdict`); `downgrade` переводит `review` в `rejected` |
| 0010 | `0010_drafts.py` | `drafts` (FK `digest_id`, `story_key`, CHECK статуса) |
| 0011 | `0011_post_error.py` | `posts.error` — причина статуса `error` |
| 0012 | `0012_post_digest.py` | `posts.digest_id` (FK `digests.id`, `ix_posts_digest_id`); уже построенным сводкам проставляет посты `done` не из истории по `period_from`/`period_to` |
| 0013 | `0013_metric_run_cursor.py` | `metric_runs.cursor_date`, `cursor_post_id`, `values_saved` |
| 0014 | `0014_telegram_setup.py` | `tg_accounts` (CHECK `ck_tg_accounts_status`, `uq_tg_accounts_active`, `uq_tg_accounts_phone`), `tg_bots`, `tg_targets` (CHECK `ck_tg_targets_kind`, `ck_tg_targets_default_publish`, `uq_tg_targets_kind_chat`, `uq_tg_targets_default_publish`; FK на бота `RESTRICT`), `drafts.target_id` (FK `tg_targets.id`, `SET NULL`); секреты в таблицах — только шифротекст |
| 0015 | `0015_draft_publishing.py` | `ck_drafts_status` с новым статусом `publishing` (черновик взят в публикацию); `downgrade` переводит `publishing` в `approved` |
| 0016 | `0016_llm_models.py` | `llm_providers` (CHECK `ck_llm_providers_kind`, `uq_llm_providers_name`; ключ — шифротекст `api_key_enc`), `llm_models` (`uq_llm_models_provider_model`; FK на провайдера `RESTRICT`; цены и часы пик модели в JSONB), `llm_usage.model_id` (FK `llm_models.id`, `SET NULL`, `ix_llm_usage_model_id`); сид: провайдер `DeepSeek` и модель `deepseek-flash` (цены и пики — из `llm_prices`, `peak_hours_utc`, а при повреждённых значениях запасные), старым строкам `llm_usage` с `model = 'deepseek-flash'` проставлен `model_id`; ключ `llm_routes` (`ON CONFLICT DO NOTHING`); `downgrade` убирает таблицы, колонку и `llm_routes`, `llm_prices` и `peak_hours_utc` остаются |
| 0017 | `0017_gold.py` | `gold_items` (эталонное извлечение поста: `data` JSONB, `note`; `uq_gold_items_post` — один эталон на пост; FK на `posts`), `gold_runs` (прогон промпта по эталонам: `prompt_id` FK `prompts`, `model_id` FK `llm_models` `SET NULL`, `model` — имя модели, `items`, `scores` JSONB, `cost_usd`); MCP эти таблицы не читает; `downgrade` удаляет обе таблицы |
| 0018 | `0018_extraction_v3.py` | `forecasts.condition`, `forecasts.hedge` (Text, NULL); ключ `settings.topics` — шесть стартовых тем (`ON CONFLICT DO NOTHING`); `downgrade` удаляет колонки и ключ |
| 0019 | `0019_post_recheck.py` | `posts.reply_to_msg_id`, `grouped_id` (BigInteger), `media_kind`, `reactions`, `deleted_at`, `text_changed_at`, `text_hash` (+ `ix_posts_text_hash`), все NULL; `post_versions` (прежние тексты поста: `post_id` FK `posts` без каскада, `text`, `edit_date`, `saved_at`; `ix_post_versions_post_id`); `channels.last_recheck_at`; данными: `text_hash` всех существующих постов (sha256 от `normalize`, копия `normalize` лежит в миграции, пустой текст — NULL). MCP новую таблицу не читает; `downgrade` удаляет всё добавленное |
| 0020 | `0020_post_origin.py` | `posts.origin_post_id` (FK `posts.id`, `ON DELETE SET NULL`, `ix_posts_origin_post_id`): корневой оригинал пересылки или повтора, NULL — собственный пост; данными, в SQL: (а) пересылка из канала в базе (`fwd_from_chat_id = channels.tg_id` и `fwd_from_msg_id = posts.tg_msg_id`, канал другой), (б) для постов без (а) с `length(btrim(text)) >= 200` — самый ранний пост другого канала с тем же `text_hash`, раньше не более чем на 7 дней; затем цепочки сжимаются до корня (не более 10 проходов — защита от цикла). Новых таблиц нет; `downgrade` удаляет индекс и колонку |

- Тесты строят схему через `alembic upgrade head` (`tests/conftest.py`, `tests/dbutil.py`), не через `create_all`: частичные индексы и `search` живут только в миграциях.
