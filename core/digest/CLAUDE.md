# core/digest — сводка по сюжетам: расписание, отбор постов, сборка и очистка ответа модели

Правила слота, отбора и повторов описаны в `docs/ARCHITECTURE.md`, «Сводки, профиль, прогнозы, черновики» — здесь не повторяются. Тут только то, что нужно знать при правке кода.

## Точки входа
- `core/digest/schedule.py`: `digest_step` — шаг воркера `digest` (`worker/main.py`, `LLM_STEPS`), не более одной сводки за тик. `due_slot` — чистая функция слота; `last_digest_error` и `format_notification` зовут `web/routes/digests.py` и сам шаг.
- `core/digest/input.py`: `collect_input` (вход модели, id ушедших в модель постов и число оставшихся — `(data, ids, left)`), `period_for` (период только для показа), `expired_without_digest` (посты, вышедшие из окна `MAX_AGE` без сводки за `EXPIRED_WINDOW`; поле `digest_expired_7d` статуса).
- `core/digest/build.py`: `digest_lock` (замок сборки), `build_digest` (боевая сборка; её же зовёт `POST /digests/build` в `web/routes/digests.py`), `trial_digest` (пробный прогон промпта в `web/routes/prompts.py`), `estimate_input_posts` (счётчик на странице сводок), `clean_stories`, `add_sources`, `parse_digest`.

## Инварианты
- Связь пост↔сводка — только `posts.digest_id` (миграция `0012_post_digest.py`; при миграции размечены посты `done`, не `is_backfill`, чья `date` попала в `period_from`..`period_to` уже построенных сводок). Период для отбора не используется (правило 6: повторный запуск не создаёт дублей).
- `build_digest` и `collect_input` не коммитят: `build_digest` только `flush`, коммитит вызывающий (`digest_step` или маршрут). Вызов LLM идёт раньше записи: шлюз сам коммитит сессию после `llm_usage`.
- Замок сборки: `digest_lock(session)` — `pg_try_advisory_lock(DIGEST_LOCK_KEY)` на отдельном соединении (`bind.connect()` для `Engine`; для `Connection` в тестах — оно само), `yield` `True`/`False`, в `finally` разблокировка (только если взят) и закрытие своего соединения. Замок охватывает `build_digest` **и** `session.commit()` вызывающего (`digest_step`, `digests_build`): иначе второй сборщик увидит посты без `digest_id` и вызовет LLM второй раз. Не взят: `digest_step` → `0` с `log.info`; `digests_build` → откат и 400 «Сводка уже собирается — обновите страницу через минуту». Уведомление в боте идёт после снятия замка. `trial_digest` замок не берёт (ничего не сохраняет).
- `digest_id` ставится после сохранения сводки и только при успехе: упавшая сборка посты не помечает, они ждут следующей попытки.
- Ответ модели — только данные: все ссылки (`post_ids`, `channel_id`) сверяются с входом в `clean_stories`: пост остаётся в позиции, только если во входе он того же канала, что и позиция (чужой канал — `log.warning`). Ключ сюжета, не проходящий `STORY_KEY_RE` (`^[a-z0-9][a-z0-9-]{0,62}$`), заменяется на `story-<N>` (N — номер сюжета в ответе), повтор — на `<key>-2`, `<key>-3`; замена не занимает ключ другого сюжета; `continues` не трогается, маршрут `{story_key:path}` принимает любые ключи старых сводок. Сортировка сюжетов: больше каналов, потом свежее, потом `key`.
- `add_sources(session, stories)` идёт после `clean_stories` в `build_digest` и `trial_digest`: возвращает новые словари сюжетов (вход не меняется, порядок тот же) с `first_post_id` (самый ранний по `posts.date`, при равенстве меньший id; `None`, если постов нет) и `echo` — `[{"channel_id", "post_id"}]`: повторы (`origin_post_id` в постах сюжета) в каналах, отличных от канала оригинала, по одному на канал (самый ранний), порядок по `(date, id)`. Два пакетных чтения на все сюжеты, без записи. Считается по базе на момент сборки: повтор, собранный позже, в `echo` этой сводки не попадёт; в старых сводках полей нет.
- `_ask_model` — общий путь боевой и пробной сборки: 2 попытки (`MAX_ATTEMPTS`) на неверный JSON или схему, потом `DigestFailed`; прочие ошибки шлюза (`BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`) пробрасываются без повтора. Приоритет вызова `daily`, `purpose` — `digest` или `digest_trial`.
- `trial_digest` ничего не сохраняет (пишет только шлюз в `llm_usage`): берёт посты последней сводки через `collect_input(..., digest=last)`, без правил ожидания и без `MAX_AGE`.
- Отказ по попыткам хранится в `settings.digest_attempts`; запись привязана к слоту и сбрасывается успехом. Мусор в записи читается как «попыток не было».

## Ловушки
- Удалённый в Telegram пост (`posts.deleted_at IS NOT NULL`, ставит повторный обход) не ждёт сводку: условие `deleted_at IS NULL` есть и в `collect_input`, и в `expired_without_digest`; `estimate_input_posts` идёт через `collect_input`. Пост, уже вошедший в сводку, остаётся в ней; пробный прогон (`digest=`) берёт посты по `digest_id` и `deleted_at` не смотрит.
- Повтор (`posts.origin_post_id IS NOT NULL`) не ждёт сводку и `digest_id` не получает: условие `origin_post_id IS NULL` стоит и в `collect_input`, и в `expired_without_digest` (правило «пост ждёт сводку» одно на оба места). Пробный прогон повторов не фильтрует. Элемент поста входа получает `"forwarded": true`, если `fwd_from_chat_id IS NOT NULL` и `origin_post_id IS NULL` (пересылка из канала вне базы); у остальных ключа нет.
- Слот закрывает любая сводка с `created_at` не раньше слота, и ручная `POST /digests/build` тоже: нажатие кнопки за минуту до слота пропускает его, а ручная сводка не уведомляет (`digest_step` в ней не участвует). `last_digest_error` для закрытого слота возвращает `None`.
- Попытки считает `digest_step`, а не `build_digest`: ручная сборка счётчик не трогает. Одна неудачная попытка шага = до 2 платных вызовов, слот = до 3 попыток, то есть до 6 вызовов.
- Переизвлечение поста (`save_results` в `core/extraction/run.py`) `digest_id` не сбрасывает: пост не попадёт в сводку второй раз.
- Посты, не поместившиеся в `MAX_POSTS` (берутся самые новые по `date`), `digest_id` не получают и уходят в следующую сводку, пока не старше `MAX_AGE`; `collect_input` возвращает id только ушедших, число оставшихся пишется в `content["left_posts"]` (в старых сводках ключа нет). В `content["input_posts"]` — число ушедших в модель. Пробный прогон берёт посты по `digest_id`, поэтому оставшихся не видит.
- `MAX_AGE` считается от `posts.created_at` (момент сбора), а не от `posts.date`; время слота — локальное, сравнение и хранение — в UTC.
- Сводка без сюжетов (все отброшены очисткой) сохраняется и помечает посты — это не ошибка, иначе те же посты уходили бы в модель каждый тик.

## Как проверить
- `tests/test_digest_schedule.py` (слоты, повторы, уведомление, шаг в воркере), `tests/test_digest_input.py` (отбор, `digest_id`, лимиты), `tests/test_digest_build.py` (очистка, пометка постов, пробный прогон). Команды — в корневом `CLAUDE.md`, «Команды».
- LLM и Bot API в тестах — подставные `llm` и `send` (`send(chat_id, text, *, token)`); для уведомления в базе нужны бот, цель `notify` и маршрут `digest` (фикстура `routed`).

## Связи
- `core/llm_gateway/CLAUDE.md`: `call_llm`, `LLMBadResponse`, `LLMRejected`; `core/db/CLAUDE.md`: `Digest`, `Post.digest_id`, `settings`; `core/extraction/CLAUDE.md`: текущее извлечение, `quote_ok`.
- `core/prompts.py`: `active_prompt(session, "digest")`; `core/telegram_setup.py`: `notify_target(session, "digest")`, `send_via_target` (чат и бот уведомления — из базы, маршрут `digest`; нет маршрута — без уведомления); `core/bot.py`: `send_message`, `BotError`; `core/drafts.py` берёт сюжеты сводки.
- `docs/ARCHITECTURE.md`: «Сводки, профиль, прогнозы, черновики», «Тик воркера».
