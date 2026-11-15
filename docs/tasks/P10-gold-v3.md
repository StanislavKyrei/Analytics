# P10 — исправления расчётов, эталонный набор, схема извлечения v3, сбор и повторы

Ветка: task/P10-gold-v3

## Цель
1. Убрать искажения в рейтинге прогнозов, сводке и проверке цитат.
2. Измерять качество извлечения числом: эталонный набор и прогон по нему.
3. Расширить схему извлечения полями для P11 и P12 (`origin`, `condition`, `indicator`, темы как данные). Активная v2 при этом не меняется.
4. Видеть правки и удаления постов, не платить за повторы, отличать репост от собственного поста.

## Контекст
- Постановка: `docs/requests/P10.md`, пункты 1–5. Первая из трёх (P10 → P11 → P12).
- Правила: корневой `CLAUDE.md` («Жёсткие правила», «Сквозные инварианты»), `docs/RECIPES.md` (рецепты 1, 3, 6, 7).
- Ключевые файлы: `core/forecasts.py`, `core/extraction/{quotes,schema,build,run,step}.py`, `core/digest/{input,build}.py`, `core/collector/{telegram,store,worker_tasks}.py`, `core/profile/{stats,quick}.py`, `core/worker_status.py`, `web/routes/{settings,posts,prompts,digests,channels}.py`, `web/templates/{_extraction,digest,_posts,_profile,_settings_forms,settings}.html`, `prompts/extraction_v2.md`, `prompts/digest_v2.md`.
- Последняя миграция — `0016_llm_models.py`. Новые: `0017` (пункт 2), `0018` (пункт 3), `0019` (пункт 4), `0020` (пункт 5).

## Общие решения

### Определения
- **Собственный пост** — пост с `origin_post_id IS NULL`. На это определение опираются P11 и P12.
- **Хеш текста** — `text_hash(text)`: sha256 (hex, UTF-8) от `normalize(text)` (`core/extraction/quotes.py`). Пустой текст после нормализации — `None`. Функция живёт в `core/collector/store.py`.
- **Похожесть текстов** — `fuzz.ratio(normalize(a), normalize(b))` (rapidfuzz, 0..100).
- `channels.tg_id` и `posts.fwd_from_chat_id` хранят один и тот же «голый» положительный id канала Telethon: `entity.id` и `fwd_from.from_id.channel_id`, без `-100`. Сравниваются напрямую. Исполнитель 5.2 перепроверяет это по `core/collector/telegram.py`.

### Константы (имя — где живёт — значение)
- `TEXT_CHANGE_THRESHOLD` — `core/collector/store.py` — 95: пост `done` с похожестью старого и нового текста ниже порога возвращается в `new`.
- `RECHECK_CHUNK` — `core/collector/telegram.py` — 100: id сообщений в одном запросе повторного обхода.
- `DEFAULT_RECHECK_INTERVAL_HOURS` = 24, `DEFAULT_RECHECK_WINDOW_DAYS` = 3 — `core/collector/worker_tasks.py`.
- `ORIGIN_WINDOW` = 7 дней, `ORIGIN_MIN_TEXT` = 200 символов — `core/collector/origins.py`.
- `GOLD_MATCH_THRESHOLD` = 80 — `core/extraction/gold.py`.
- `EXPIRED_WINDOW` = 7 дней — `core/digest/input.py`.

### Ключи `settings` (рецепт 3; строки в `docs/ARCHITECTURE.md`, «Настройки»)
- `topics` — `[{"code", "title", "hint"}]`. Миграция `0018` кладёт шесть нынешних тем: `code` из `TOPICS`, `title` из `TOPIC_LABELS` (`web/routes/channels.py`), `hint` — текст после «—» в разделе «Темы» `prompts/extraction_v2.md`. Умолчание в коде — те же шесть, `DEFAULT_TOPICS` в `core/topics.py`. Читает `load_topics(session)`: при битом значении — `DEFAULT_TOPICS`, при битой строке строка пропускается. Пишет `save_topics` на `/settings`: новую тему добавить можно, `title` и `hint` правятся, `code` не меняется и не удаляется (`CODE_RE` как у метрик).
- `recheck_interval_hours` (24) и `recheck_window_days` (3) — без миграции, умолчание в коде; из админки не меняются.

### Версия описания формата извлечения
- `schema_description(topics, version)`. При `version < 3` текст байт в байт прежний: темы — только коды через запятую. При шести стандартных темах хеш совпадает с `test_schema_description_hash_unchanged`; страж остаётся и вызывается с умолчаниями. При `version >= 3` описание дополнено полями `claims[].origin`, `forecast.condition`, `numbers[].indicator`, а темы идут списком «код — название: подсказка».
- `build_prefix(prompt_text, metrics_block, topics, schema_version)`. `extract_posts` берёт `schema_version = getattr(prompt, "version", 1)` у промпта `extraction` и темы из `load_topics(session)`.
- Разбор ответа (`parse_batch`, `clean_post`) принимает новые поля при любой версии: все они необязательны. Негодное значение заменяется на `null` с предупреждением в `data["warnings"]`, элемент не отбрасывается.

### Поля извлечения v3 (все необязательны, старые извлечения валидны)
- `claims[].origin`: `own` | `named_source` | `anonymous_source` | `rumor` | `null` (`CLAIM_ORIGINS` в `core/extraction/schema.py`). `kind` не меняется.
- `claims[].forecast.condition`: строка или `null`.
- `numbers[].indicator`: код из переданного списка индикаторов или `null`. `parse_batch(..., indicators=None)`: код не из списка → `null` и предупреждение. Пока списка нет (P12), любое значение → `null`.
- `reused_from` — у скопированного извлечения: `{"post_id": id оригинала, "extraction_id": id его извлечения}` (пункт 5).

### Новые колонки и таблицы
- `0017`: `gold_items` (`id`, `post_id` FK `posts` UNIQUE `uq_gold_items_post`, `data` JSONB, `note` Text NULL, `created_at`, `updated_at`); `gold_runs` (`id`, `prompt_id` FK `prompts`, `model_id` FK `llm_models` `ON DELETE SET NULL`, `model` String — имя модели из `LLMResult.model`, `items` Integer — число постов прогона, `scores` JSONB, `cost_usd` Float, `created_at`).
- `0018`: `forecasts.condition` Text NULL, `forecasts.hedge` Text NULL; ключ `settings.topics`.
- `0019`: `posts.reply_to_msg_id` Integer, `posts.grouped_id` BigInteger, `posts.media_kind` String, `posts.reactions` Integer, `posts.deleted_at`, `posts.text_changed_at` (оба `DateTime(tz)`), `posts.text_hash` String + индекс `ix_posts_text_hash`. Таблица `post_versions` (`id`, `post_id` FK `posts`, `text` Text, `edit_date` `DateTime(tz)` NULL, `saved_at` `DateTime(tz)` default now; индекс по `post_id`). `channels.last_recheck_at` `DateTime(tz)` NULL. Данными: `text_hash` для всех существующих постов. Нормализация скопирована в миграцию: импортировать код приложения в миграции нельзя. Совпадение с `text_hash()` проверяет тест.
- `0020`: `posts.origin_post_id` FK `posts.id` `ON DELETE SET NULL` + индекс `ix_posts_origin_post_id`. Данными: заполнить по правилам (а) и (б) для существующих постов (SQL в миграции).
- Новые таблицы MCP не читает (`READER_TABLES` не меняется).

### Форматы JSON
- `digests.content`: к `stories`, `model`, `input_posts` добавляется `left_posts` — число выбранных постов, которые не ушли в модель из-за `MAX_POSTS` и ждут следующую сводку. В старых сводках ключа нет, показывается как 0. Каждый сюжет после `clean_stories` получает `first_post_id` (самый ранний по `posts.date` пост сюжета) и `echo` — `[{"channel_id", "post_id"}]`: посты других каналов с `origin_post_id` из постов сюжета, по одному на канал, самый ранний. В старых сводках полей нет, страница их не показывает.
- `settings.worker_status.digest_expired_7d` — число постов, которые за последние `EXPIRED_WINDOW` вышли из окна `MAX_AGE` без сводки. Это посты `done`, не `is_backfill`, не `skip`, собственные, не удалённые, `digest_id IS NULL`, у которых `created_at + MAX_AGE` попадает в `[now - 7 дней, now)`. В старом статусе поля нет — строки нет.
- Вход сводки: у поста, у которого `fwd_from_chat_id IS NOT NULL` и `origin_post_id IS NULL`, есть `"forwarded": true`. У остальных ключа нет.
- `gold_runs.scores` — результат `score_set` (ниже).

### Оценка по эталону (`core/extraction/gold.py`, чистые функции)
- `score_item(expected: dict, actual: dict | None) -> dict`. `actual is None` (модель не вернула пост) — `{"missing": true}`.
  - `skip_ok` — `bool(expected.skip) == bool(actual.skip)`. Если хоть одна сторона `skip`, остальные поля — `None`.
  - Утверждения: пары один к одному, лучшие первыми. Пара — если `fuzz.ratio(normalize(text))` ≥ `GOLD_MATCH_THRESHOLD` или нормализованные непустые `quote` равны. `claims_precision` = пары / утверждения ответа, `claims_recall` = пары / утверждения эталона (знаменатель 0 → `None`), `kind_share` = доля пар с равным `kind` (пар нет → `None`).
  - Прогнозы — утверждения `kind = forecast`: `forecasts_expected`, `forecasts_actual` (числа), `deadline_share` = доля пар-прогнозов с равным `forecast.deadline`.
  - Цифры: пара — равное `value` (`math.isclose`, `rel_tol=1e-9`) и равная `normalize(unit)`; `numbers_precision`, `numbers_recall`.
  - Темы — Жаккар `|E∩A| / |E∪A|` (обе пустые → 1.0).
- `score_set(pairs) -> dict`: `items`, `missing`, `skip_accuracy`, средние каждого показателя по постам, где он не `None`, суммы `forecasts_expected`/`forecasts_actual`.

### Прочее
- Прогон по эталону: `purpose = extraction_trial` (уже есть в `BASE_PURPOSE`, `MAX_TOKENS`, `ROUTE_*`). Метрики не запрашиваются (`metrics_block=""`). Пачки — `BATCH_SIZE` с `split_on_reject`, как `trial_run` в `web/routes/prompts.py`. Пишется только строка `gold_runs` (плюс `llm_usage` от шлюза).
- Копия извлечения (пункт 5) делается в шаге извлечения без LLM: `cost_usd = 0`, `snapshot_hash` и `model` — оригинала (правило 7), `quote_ok` пересчитан по своему тексту. Прогнозов нет; значения метрик копируются только для активных метрик канала копии той же версии.
- Каждая подзадача с кодом — с тестами в той же подзадаче. Документация (`CLAUDE.md` папки, нужный раздел `docs/ARCHITECTURE.md`) правится в той же подзадаче, где меняется контракт.

## Допущения
- 1.1 выполнена при составлении плана: субагент не видит текста команды `/task`.
- «Ровно 0.5 в долю не входит»: прогноз с `probability = 0.5` и исходом `yes`/`no` не входит ни в числитель, ни в знаменатель `hit_share`. Без таких прогнозов `hit_share = None`.
- `B_mean` = Brier по всем прогнозам с исходом `yes`/`no` и вероятностью у всех каналов вместе (не среднее по каналам).
- Пересчёт вероятностей при `save_confidence` охватывает все прогнозы, в том числе неактуальных извлечений и с исходом. Уровня нет в шкале — `NULL`, как в `probability_for`.
- «Число в цитате равно `value`»: из цитаты извлекаются все числа (`-?\d[\d\s ]*(?:[.,]\d+)?`, пробел-разделитель тысяч убирается, запятая → точка), равенство — `math.isclose(rel_tol=1e-9)`. Масштаб («2 млрд» → 2) не пересчитывается: сравнивается число как оно написано.
- Отрицания и числа сравниваются только при нечётком совпадении (точной подстроки после `normalize` нет). Слова-отрицания — по границам слов: `не`, `нет`, `ни`, `без`, `not`, `no`, `never` и окончание `n't`. Сравниваются множества. `rapidfuzz.fuzz.partial_ratio_alignment` в RapidFuzz 3.14.6 (`constraints.txt`) есть — блокера нет.
- Посты сверх `MAX_POSTS` остаются без `digest_id` и уходят в следующую сводку, пока не старше `MAX_AGE`. Пробная сводка (`trial_digest`) по-прежнему берёт посты по `digest_id`.
- Повтор (пост с `origin_post_id`) в сводку не отбирается и `digest_id` не получает. `echo` считается по базе: все посты с `origin_post_id` из постов сюжета. Репост, собранный после сводки оригинала, в `echo` этой сводки не попадёт.
- `origin_post_id` указывает на корень: если у найденного оригинала есть свой `origin_post_id`, берётся он. Связывание идёт в обе стороны. Новый пост ищет оригинал, а ещё не связанные повторы, собранные раньше оригинала (история), привязываются к нему при его сохранении.
- (б) «более ранний» — по `posts.date`. Окно 7 дней — `0 < date - date_оригинала ≤ 7 дней`. Длина ≥ 200 — по `len(text.strip())` повтора.
- Повтор, у оригинала которого статус `new`, шаг извлечения откладывает, пока оригинал не разобран. Иначе свежий репост ушёл бы в LLM раньше оригинала. Оригинал `skipped`, `error` или без текущего извлечения — обычный путь.
- Пост, у которого после правки текст стал пустым, при повторном обходе получает версию и `text_changed_at`, а статус по правилу похожести. Пустой текст — похожесть 0, `done` → `new`; извлечение затем отметит `skip` или предфильтр — `skipped`.
- «Изменённых после разбора» в профиле: есть `text_changed_at` позже `created_at` хотя бы одного извлечения поста. «Только с медиа»: `media_kind IS NOT NULL` и текст пустой.
- Кнопка «В эталон» для поста, который уже в эталоне, ничего не меняет и пишет «Пост уже в эталоне» (ручную правку не затираем).
- Прогон по эталону идёт синхронно в запросе, как пробный прогон. Любая ошибка шлюза (бюджет, пик, `LLMError`) — 400, откат, `gold_runs` не пишется.
- На чистой базе `sync_prompt_files` сам активирует старшие версии (`extraction_v3`, `digest_v3`) — это нынешнее правило для kind без активной версии. На рабочей базе активны v2, новые файлы остаются неактивными.
- Значения `media_kind`: `photo`, `video`, `document`, `audio`, `voice`, `poll`, `webpage`, `other`; без медиа — `NULL`. `reactions` — сумма `count` по `msg.reactions.results`, без реакций — `NULL`.

## Чего не делать
- Сюжеты как таблица, тезисы, вопросы, граф прогнозов, индикаторы (таблицы и блок в промпте), недельные обзоры, гипотезы — это P11 и P12.
- pgvector, эмбеддинги, новые зависимости, Node; разбор картинок и комментариев; склейка постов в цепочки.
- Массовое повторное извлечение истории. Уже сохранённые извлечения и их `quote_ok` не пересчитывать.
- Активировать новые версии промптов, менять лимиты бюджета, удалять старые версии промптов и метрик.
- Новые шаги воркера с вызовом LLM. Повторный обход — часть сбора (`run_tick`), без LLM.
- Авторизация; читать `.env`, `secrets/`, `backups/`.
- Добавлять новые таблицы в `READER_TABLES`.

## Пункт 1. Исправления расчётов и проверок (без вызовов LLM)
Результат: рейтинг считает «долю верных» и общее среднее, шкала пересчитывает вероятности, посты сверх лимита сводки не теряются, цитаты цифр и цитаты с отрицаниями проверяются строже.
Проверка пункта: все тесты и линтер зелёные; `test_schema_description_hash_unchanged` не тронут.

- [x] 1.1 Постановка в `docs/requests/P10.md` — выполнено в коммите плана.

- [x] 1.2 Доля верных и общее среднее в рейтинге
  Файлы: `core/forecasts.py`, `tests/test_forecasts.py`, шаблоны, где выводится `hit_share` (`grep -rn hit_share web`).
  Что сделать: `hit_share` = верные / учтённые (правило — постановка, пункт 1, и «Допущения»). `B_mean` — Brier по всем парам всех каналов. Подпись в интерфейсе — «доля верных». Обновить docstring `ChannelRating`.
  Образец: `channel_ratings`; тесты `test_channel_ratings_brier_and_hit_share`, `test_channel_ratings_smoothing_to_mean_of_channels`.
  Рецепт: нет.
  Читать: `docs/ARCHITECTURE.md`, «Сводки, профиль, прогнозы, черновики» (абзац «Прогнозы»).
  Готово, когда: тесты на «вряд ли» + `no` = верно, 0.5 не учитывается, `NULL` + `yes` = верно, `B_mean` по прогнозам (канал с 1 прогнозом и канал со 100 дают взвешенное среднее) зелёные; `tests/test_forecasts.py` и `tests/test_web_forecasts.py` зелёные.
  Документация: `docs/ARCHITECTURE.md`, абзац «Рейтинг канала».

- [x] 1.3 Пересчёт вероятностей при сохранении шкалы
  Файлы: `core/forecasts.py` (`recompute_probabilities(session, scale) -> int`: один `UPDATE … CASE confidence_level`, только `flush`), `web/routes/settings.py` (`save_confidence`: после `set_setting` в той же транзакции, до `commit`), `tests/test_forecasts.py`, `tests/test_web_settings.py`.
  Что сделать: `apply` сейчас общий — добавить ему необязательный `after(session, updates)` или вызывать пересчёт в `save_confidence` через обёртку `parse`. При ошибке ввода ничего не меняется.
  Образец: `apply` и `save_confidence` (`web/routes/settings.py`); тест `test_save_confidence_keeps_hedges`.
  Рецепт: нет.
  Читать: «Настройки (таблица settings)», строка `confidence_scale`.
  Готово, когда: тест — после сохранения шкалы `forecasts.probability` по новым значениям, уровень вне шкалы → `NULL`, неверный ввод (400) вероятностей не трогает.
  Документация: `docs/ARCHITECTURE.md`: строка `confidence_scale` (пишет `save_confidence`, пересчитывает `forecasts.probability`) и абзац «Прогнозы».

- [x] 1.4 Сводка помечает только отправленные посты
  Файлы: `core/digest/input.py` (`collect_input` возвращает id ушедших в модель постов и число оставшихся), `core/digest/build.py` (`build_digest`: `digest_id` — только отправленным; `content["left_posts"]`), `web/routes/digests.py` и `web/templates/digest.html` («Ждут следующей сводки: N», если > 0), `tests/test_digest_input.py`, `tests/test_digest_build.py`, `tests/test_web_digests.py`.
  Что сделать: см. «Форматы JSON». `trial_digest` и `estimate_input_posts` не ломаются.
  Образец: тест `test_only_the_newest_posts_go_to_the_model_but_all_ids_are_returned` (переписать под новое правило).
  Рецепт: нет.
  Читать: «Сводки, профиль, прогнозы, черновики» (абзац «Сводка»).
  Готово, когда: тест — при `MAX_POSTS` (подменить через `monkeypatch`) + 2 постах два старейших остаются без `digest_id` и попадают в следующую сводку; `left_posts` = 2 и видно на странице.
  Документация: `docs/ARCHITECTURE.md` (абзац «Сводка», пункт про `MAX_POSTS`), `core/digest/CLAUDE.md` (ловушка про `MAX_POSTS`, `input_posts`).

- [x] 1.5 «Состояние системы»: посты, вышедшие из окна без сводки
  Файлы: `core/digest/input.py` (`expired_without_digest(session, now) -> int`, условия — «Форматы JSON»; на этом этапе без условий про `origin_post_id` и `deleted_at` — колонок ещё нет, их добавят 4.5 и 5.4), `core/worker_status.py` (`build_status`: поле `digest_expired_7d`), `web/routes/settings.py` (`system_state`: строка «Посты без сводки за 7 дней», тон `warn` при > 0, в старом статусе без поля строки нет), тесты `tests/test_digest_input.py`, `tests/test_worker_status.py`, `tests/test_web_settings.py`.
  Образец: поля `posts_new`/`posts_error` в `build_status`; `_disk_rows` в `web/routes/settings.py`.
  Рецепт: нет.
  Читать: «Состояние системы».
  Готово, когда: тесты границ окна (пост вышел 6 дней назад — считается, 8 дней — нет, с `digest_id` — нет) зелёные.
  Документация: `docs/ARCHITECTURE.md`, «Состояние системы» (поле и строка).

- [x] 1.6 Цитата цифры содержит её значение
  Файлы: `core/extraction/quotes.py` (`numbers_in(text) -> list[float]`, `annotate_quotes`: у `numbers` `quote_ok` = цитата найдена И (`value is None` или число из цитаты равно `value`)), `tests/test_quotes.py`.
  Что сделать: правило разбора чисел — «Допущения». Доля `quote_ok_share` считается как раньше.
  Образец: `annotate_quotes`; тест `test_annotate_marks_and_share`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты «16,5%» при `value=16.5` → ok; «1 200 000» при `1200000` → ok; найденная цитата без нужного числа → не ok; `value=null` → только поиск.
  Документация: `core/extraction/CLAUDE.md`, «Цитаты» (инвариант).

- [x] 1.7 Нечёткое совпадение: отрицания и числа
  Файлы: `core/extraction/quotes.py` (`quote_found`: если нормализованная цитата — точная подстрока, правило прежнее; иначе фрагмент из `fuzz.partial_ratio_alignment` (`src_start`/`src_end` по тексту поста) и сравнение множеств отрицаний и `numbers_in` цитаты и фрагмента; не совпали — `False`), `tests/test_quotes.py`.
  Что сделать: слова — «Допущения». Применяется ко всем спискам (`claims`, `events`, `numbers`).
  Образец: `quote_found`; тесты `test_found_with_small_typo`, `test_distorted_quote_not_found`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — «ЦБ не снизит ставку» против текста «ЦБ снизит ставку» → `False`; «рост на 5%» против «рост на 6%» → `False`; опечатка без отрицаний → `True`; точная подстрока с «не» → `True`. Все `tests/test_quotes.py` и `tests/test_extraction_run.py` зелёные.
  Документация: `core/extraction/CLAUDE.md`, ловушка про `QUOTE_THRESHOLD`.

## Пункт 2. Эталонный набор
Результат: пост можно добавить в эталон, эталон правится на `/gold`, версию промпта `extraction` можно прогнать по эталону с выбором модели и сравнить прогоны в таблице.
Проверка пункта: все тесты и линтер; дымовой тест `/gold` в `tests/test_web_ui.py`; тест отказа бюджета для прогона.

- [x] 2.1 Таблицы `gold_items`, `gold_runs` и миграция `0017_gold.py`
  Файлы: `core/db/migrations/versions/0017_gold.py`, `core/db/models.py` (`GoldItem`, `GoldRun`), `tests/test_models.py`, `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md` («Миграции»).
  Что сделать: колонки — «Общие решения». `downgrade` удаляет обе таблицы.
  Образец: `0013_metric_run_cursor.py` (шапка), `0016_llm_models.py` (FK `SET NULL`); тест `test_migration_0016_downgrades_to_0015_and_returns`.
  Рецепт: 1 (миграция + модель, тесты умолчаний и уникальности `post_id`, откат, `core/db/CLAUDE.md` — последняя миграция и индекс `uq_gold_items_post`, строка «Миграции»; MCP — не добавлять).
  Читать: «Миграции».
  Готово, когда: `tests/test_models.py` и `tests/test_docs.py` зелёные (после пересборки).
  Документация: `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md` «Миграции».

- [x] 2.2 Проверка извлечения целиком
  Файлы: `core/extraction/schema.py` (`validate_extraction(data, post_id) -> tuple[dict, list[str]]`: `clean_post` + `PostExtraction.model_validate`, `post_id` подставляется; ошибка — `ExtractionSchemaError` с текстом `_format_error`; результат — `model_dump(mode="json")`), `tests/test_extraction_schema.py`.
  Образец: тело цикла `parse_batch`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты на годный JSON, JSON с чужой темой (тема отброшена, предупреждение), неверную структуру (исключение по-русски).
  Документация: `core/extraction/CLAUDE.md`, «Точки входа» (`schema.py`).

- [x] 2.3 Оценка по эталону — чистые функции
  Файлы: `core/extraction/gold.py` (`score_item`, `score_set`), `tests/test_extraction_gold.py`.
  Что сделать: строго по «Оценка по эталону» в «Общих решениях». Без базы.
  Образец: пары один к одному «лучшие первыми» — `carry_outcomes` в `core/forecasts.py`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты на совпадение `skip`, `missing`, точность/полноту (пустые списки → `None`), пару по равной цитате при непохожем тексте, `kind_share`, сроки прогнозов, цифры с единицей, Жаккар и `score_set` зелёные.
  Документация: `core/extraction/CLAUDE.md` (точка входа `gold.py`).

- [x] 2.4 Хранилище эталона и прогон
  Файлы: `core/extraction/gold.py` (`add_from_extraction(session, post_id) -> tuple[GoldItem, bool]` — копия текущего извлечения без `quote_ok`, `warnings`, `reused_from`; нет извлечения → `LookupError`; уже есть → `(item, False)`; `update_item(session, item_id, raw_json, note)` — `json.loads` + `validate_extraction`, ошибка → `ValueError` по-русски; `delete_item`; `run_gold(session, prompt, llm) -> GoldRun` — пачки `BATCH_SIZE` через `extract_posts(..., "daily", "extraction_trial", prompt=prompt, llm=llm, metrics_block="")` и `split_on_reject`, отказ пачки (`ExtractionFailed`, отказ API) — посты `missing`; ошибки шлюза пробрасываются; затем `score_set` и `GoldRun` (flush)), `tests/test_extraction_gold.py`.
  Что сделать: ничего не коммитить. LLM — до записи `GoldRun`. Эталон пуст → `ValueError("Эталон пуст")` без вызова.
  Образец: `trial_run` (`web/routes/prompts.py`, функции `call`/`on_result`/`on_reject`); `FakeLLM` — `tests/test_extraction_step.py::test_batch_has_posts_of_one_channel`.
  Рецепт: нет (платная часть — в 2.6).
  Читать: «Шлюз LLM» (таблица реакций).
  Готово, когда: тесты — добавить, повторно добавить (без изменений), правка с ошибкой схемы, удаление, прогон с `FakeLLM` (оценки и `cost_usd` в `gold_runs`, пропавший пост → `missing`), `BudgetExceeded` → исключение и нет `GoldRun`.
  Документация: `core/extraction/CLAUDE.md`.

- [x] 2.5 Страница `/gold` и кнопка «В эталон»
  Файлы: `web/routes/gold.py` (GET `/gold` — таблица эталона по страницам по 50, таблица прогонов: дата, версия промпта, модель, постов, ключевые показатели из `scores`, цена; GET `/gold/{item_id}` — форма `textarea.wide` с JSON и примечанием; POST `/gold/{item_id}` — сохранить, 400 с текстом и введённым JSON при ошибке; POST `/gold/{item_id}/delete`; POST `/posts/{post_id}/gold` — HTMX-часть `_extraction.html` с сообщением), `web/app.py`, `web/templating.py` (`MENU`, `MENU_GROUPS` — пункт «Эталон» в группе с промптами), `web/routes/pages.py` (`IMPLEMENTED`), `web/templates/gold.html`, `web/templates/gold_item.html`, `web/templates/_extraction.html` (кнопка «В эталон» при текущем извлечении), `web/routes/posts.py` (если нужен контекст), `tests/test_web_gold.py`, `tests/test_web_ui.py` (страница-деталь).
  Образец: `web/routes/digests.py` (список + страница), `post_review` в `web/routes/posts.py` (HTMX-действие в блоке «Извлечено»); клиент — из `tests/test_web_posts.py`.
  Рецепт: 6 (роутер, меню, `IMPLEMENTED`, шаблон с `ui.page_header`, `.table-wrap`, `local_dt`, `usd`, без `style="`, по страницам, дымовой тест, форма работает без `app.js`).
  Читать: нет.
  Готово, когда: тесты страниц, кнопки (повторное нажатие — «Пост уже в эталоне»), правки (валидная и 400), удаления; `tests/test_web_ui.py` зелёный.
  Документация: `web/CLAUDE.md` («Точки входа» — роутер `gold`), `docs/ARCHITECTURE.md` «Поток данных» (строка «Эталон и прогон по эталону»).

- [x] 2.6 «Прогон по эталону» на странице версии промпта
  Файлы: `web/routes/prompts.py` (в контексте страницы версии `extraction`: число постов эталона, `estimate_cost(session, "extraction_trial", n)`, `model_choices(session, "extraction_trial")`; POST `/prompts/{prompt_id}/gold-run` с `model_id` → `trial_llm` → `run_gold` → `commit` → `HX-Redirect`/303 на `/gold`; `BudgetExceeded`, `PeakHoursDeferred`, `LLMError`, `ValueError` → `rollback` и 400 с текстом), `web/templates/prompt.html` (блок с `.paid`-кнопкой и `hx-confirm`; пустой эталон — подсказка вместо кнопки), `tests/test_web_prompts.py`.
  Образец: `trial_run` и `trial_estimate` в `web/routes/prompts.py`; тест отказа бюджета — `tests/test_web_llm.py::test_check_over_budget_is_400_and_saves_nothing`.
  Рецепт: 7 (обычный `def`, `LlmDep`, цена заранее, `.paid` + `hx-confirm`, 400 + откат, тест отказа бюджета). Рецепт 4 не нужен: `extraction_trial` уже зарегистрирован.
  Читать: «Шлюз LLM» (пробные прогоны и выбор модели).
  Готово, когда: тесты — блок виден только у `extraction`; прогон с `FakeLLM` создаёт `gold_runs` с моделью и ценой; `model_id` уходит в шлюз; отказ бюджета → 400, `gold_runs` пуст.
  Документация: `web/CLAUDE.md` (пробные прогоны: прогон по эталону), `docs/ARCHITECTURE.md` «Шлюз LLM» (абзац о пробных прогонах).

## Пункт 3. Схема извлечения v3
Результат: темы — данные в `settings.topics` с правкой на `/settings`. Схема принимает `origin`, `condition`, `indicator`. Описание формата для v3 — расширенное, для v2 — прежнее. Есть `prompts/extraction_v3.md` (неактивный), прогнозы хранят `condition` и `hedge`, блок «Извлечено» их показывает.
Проверка пункта: все тесты и линтер; `test_schema_description_hash_unchanged` зелёный без правки ожидаемого хеша; извлечение v2-формы (без новых полей) открывается в блоке «Извлечено».

- [x] 3.1 Миграция `0018_extraction_v3.py`: колонки прогнозов и темы
  Файлы: `core/db/migrations/versions/0018_extraction_v3.py`, `core/db/models.py` (`Forecast.condition`, `Forecast.hedge`), `tests/test_models.py`, `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md` («Миграции», «Настройки» — строка `topics`).
  Что сделать: `settings.topics` — `ON CONFLICT (key) DO NOTHING`, значение — «Ключи settings». `downgrade` удаляет колонки и ключ `topics`.
  Образец: `0004_llm_usage.py` (сид настроек), тест отката `0016`.
  Рецепт: 1 и 3.
  Читать: «Настройки (таблица settings)», «Миграции».
  Готово, когда: `tests/test_models.py` (ключ после миграции, откат) и `tests/test_docs.py` зелёные.
  Документация: `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md`.

- [x] 3.2 `core/topics.py` и темы в схеме
  Файлы: `core/topics.py` (`DEFAULT_TOPICS`, `load_topics(session) -> list[dict]`, `topic_codes(topics) -> tuple[str, ...]`), `core/extraction/schema.py` (`TOPICS` убрать; `clean_post(raw, topic_codes)`, `parse_batch(data, expected_ids, topic_codes=..., indicators=None)`, `validate_extraction(data, post_id, topic_codes)`; проверка тем в `PostExtraction` — через уже очищенный список, без глобала; `schema_description(topics, version)` — «Версия описания формата», для `version < 3` пока прежний текст), `core/extraction/build.py` (`build_prefix(prompt_text, metrics_block, topics, schema_version)`), `core/extraction/run.py` (`extract_posts` читает темы и версию промпта), `core/extraction/gold.py` (`add`/`update` передают темы), `tests/test_extraction_schema.py`, `tests/test_extraction_build.py`, `tests/test_extraction_run.py`, `tests/test_topics.py`, `tests/CLAUDE.md` (строка в таблице «модуль → тесты» для `core/topics.py`).
  Что сделать: страж хеша вызывает `schema_description(DEFAULT_TOPICS, 2)` с прежним ожидаемым хешем. Битое значение ключа — `DEFAULT_TOPICS`.
  Образец: чтение настроек — `poll_interval` в `core/collector/worker_tasks.py`; тест — `tests/test_settings_store.py`.
  Рецепт: 3 (чтение через `get_setting` с умолчанием в коде).
  Читать: «Промпты и снимки».
  Готово, когда: хеш v2 не изменился; тема, добавленная в `settings.topics`, проходит проверку; удалённой из списка нет в описании; `tests/test_extraction_*.py`, `tests/test_topics.py`, `tests/test_docs.py` зелёные.
  Документация: `core/CLAUDE.md` (строка `topics.py`), `core/extraction/CLAUDE.md` (сигнатуры, хеш зависит от тем и версии), `docs/ARCHITECTURE.md` «Промпты и снимки» (префикс = текст + описание по версии + темы + метрики).

- [x] 3.3 Остальные читатели тем
  Файлы: `core/profile/quick.py` (`clean_suggestion` и `build_user` — коды и названия из `load_topics`), `web/routes/channels.py` (`TOPIC_LABELS` и `TOPICS` заменить на `load_topics`: фильтр по теме, подписи, совет быстрого анализа), `tests/test_profile_quick.py`, `tests/test_web_channels.py`.
  Что сделать: подпись неизвестного кода — сам код.
  Образец: `_roles` / `get_setting(session, "roles")` в `core/profile/quick.py`.
  Рецепт: 3.
  Читать: нет.
  Готово, когда: `grep -rn "TOPICS\b\|TOPIC_LABELS" core web` пусто (кроме `DEFAULT_TOPICS`); тест — новая тема из настроек доступна в фильтре канала и в быстром анализе.
  Документация: `docs/ARCHITECTURE.md` «Настройки» (строка `topics`: кто читает), «Сводки…» (абзац быстрого анализа: темы из `settings.topics`); `core/profile/CLAUDE.md`.

- [x] 3.4 Поля v3 в схеме и расширенное описание формата
  Файлы: `core/extraction/schema.py` (`CLAIM_ORIGINS`; `Claim.origin`, `Forecast.condition`, `NumberItem.indicator`; мягкая очистка в `clean_post`: неизвестный `origin` → `null` + предупреждение; `indicator` не из `indicators` → `null` + предупреждение; текст `schema_description(topics, 3)`), `tests/test_extraction_schema.py`.
  Что сделать: v3-описание = v2-описание + строки про `origin` (что значит каждое значение; «инсайдерский прогноз» — `kind = forecast`, `origin = anonymous_source`), `condition` (условие словами автора или null), `indicator` («код из блока индикаторов, если он есть в запросе, иначе null») и темы списком «код — название: подсказка».
  Образец: `_clean_confidence`, `_clean_claim`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — старое извлечение без полей валидно; `origin: "insider"` → `null` + предупреждение; `indicator: "x"` → `null`; v3-описание содержит `origin`, `condition`, `indicator` и подсказки тем; хеш v2 не изменился.
  Документация: `core/extraction/CLAUDE.md` (поля v3, версия описания).

- [x] 3.5 `condition` и `hedge` в прогнозах
  Файлы: `core/extraction/run.py` (`_forecast_rows`: `condition` из `claim.forecast.condition`, `hedge` из `claim.hedge`), `web/templates/_forecast_row.html` (условие под текстом, если есть), `tests/test_extraction_run.py`, `tests/test_web_forecasts.py`.
  Образец: `_forecast_rows`; тесты прогнозов в `tests/test_extraction_run.py` (`grep -n "forecast"`).
  Рецепт: нет.
  Читать: «Сводки, профиль, прогнозы, черновики» (абзац «Прогнозы»).
  Готово, когда: тест — прогноз с условием и оговоркой сохраняет обе колонки; без них — `NULL`.
  Документация: `docs/ARCHITECTURE.md`, абзац «Прогнозы» (источник колонок).

- [x] 3.6 Файл `prompts/extraction_v3.md`
  Файлы: `prompts/extraction_v3.md`, `tests/test_prompts.py`.
  Что сделать: копия v2 с правками. (1) Раздел «Темы» без списка кодов: «темы — только из списка в описании формата ниже, от одной до трёх, other не комбинировать». (2) Правило «один вопрос — один прогноз»: дополнение или отрицание того же прогноза отдельным прогнозом не записывать, альтернатива — в `hedge`. (3) Раздел «Происхождение (origin)» с четырьмя значениями. (4) `condition` в «Прогнозы и сроки». (5) «Если в запросе есть блок индикаторов — `indicator` = код из него, иначе null». (6) Пример переписан: ставка ЦБ — один прогноз (c2) с `hedge` про возможное откладывание; c1 остаётся `kind: "insider"` и получает `origin: "anonymous_source"`; у всех утверждений есть `origin`, у прогноза — `condition: null`, у цифры — `indicator: null`. Слово «JSON» есть.
  Образец: `prompts/extraction_v2.md`; правила — `prompts/CLAUDE.md`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тест — файл грузится `sync_prompt_files`, на базе с активной v2 v3 неактивна; пример в файле разбирается `parse_batch` без предупреждений (вырезать JSON из раздела «Пример»).
  Документация: `prompts/CLAUDE.md` (есть `extraction_v3` — для схемы v3).

- [x] 3.7 Блок «Извлечено»: `origin` и `condition`
  Файлы: `web/templates/_extraction.html` (подпись происхождения у утверждения, условие у прогноза; нет поля — ничего), `web/routes/posts.py` (словарь подписей `ORIGIN_LABELS`), `tests/test_web_posts.py`.
  Образец: `KIND_LABELS` в `web/routes/posts.py`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — блок с v3-данными показывает «анонимный источник» и условие; блок со старыми данными (без полей) — 200 без ошибок.
  Документация: нет.

- [x] 3.8 Темы на `/settings`
  Файлы: `web/routes/settings.py` (раздел `topics` в `SECTIONS`, `parse_topics(raw, current)`: существующие коды — правка `title`/`hint`; строка новой темы — `code` по `CODE_RE` из `core/metrics/store.py` (или своё `^[a-z][a-z0-9_]{1,39}$`), не занят; `title` обязателен, длины ≤ `MAX_ITEM_LENGTH`; удалить нельзя; `save_topics`), `web/templates/_settings_forms.html` (форма: таблица существующих — код только текстом, поля названия и подсказки; пустая строка для новой), `tests/test_web_settings.py`.
  Образец: `save_roles` и `parse_lines`; раздел `confidence` (форма с полями на строку).
  Рецепт: 3 (запись `set_setting`, коммит в роуте), 6 (раздел страницы, без `style="`).
  Читать: «Настройки (таблица settings)».
  Готово, когда: тесты — правка названия, добавление темы, отказ на занятый код и пустое название (400, ничего не сохранено), попытка удалить (тема остаётся).
  Документация: `docs/ARCHITECTURE.md` «Настройки» (строка `topics`: пишет `save_topics`).

- [x] 3.9 **СТОП**: эталон и выбор версии — выполнено: автор ответил «оставляю v2» без прогона по эталону (v3 остаётся неактивной)
  Что сделать автору: (1) открыть 20–40 постов разных каналов, проверить и при нужде исправить блок «Извлечено», нажать «В эталон»; поправить JSON на `/gold`, где извлечение неверно. (2) На странице версии `extraction` v2 и v3 нажать «Прогон по эталону» (одна и та же модель). (3) Сравнить строки на `/gold`. Если v3 не хуже — активировать v3 на `/prompts`. Ответить в чат: «v3 активирован» или «оставляю v2».
  Готово, когда: автор ответил.

## Пункт 4. Сбор: повторный обход, правки, удаления
Результат: новые поля постов заполняются при сборе. Раз в сутки `active` каналы перечитывают посты последних 3 дней: обновляются счётчики, удалённые помечаются, правки сохраняются версиями, сильно изменённые разобранные посты возвращаются в `new`. Удалённые не идут в сводку и помечены в ленте; профиль показывает новые доли.
Проверка пункта: все тесты и линтер; `tests/test_worker_tasks.py` — повторный обход и FloodWait.

- [ ] 4.1 Миграция `0019_post_recheck.py`
  Файлы: `core/db/migrations/versions/0019_post_recheck.py`, `core/db/models.py` (`Post` — 7 колонок, `PostVersion`, `Channel.last_recheck_at`), `core/collector/store.py` (`text_hash(text)` — «Определения»), `tests/test_models.py`, `tests/test_store.py`, `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md` («Миграции»).
  Что сделать: колонки — «Общие решения». Заполнить `text_hash` существующих постов пачками в Python внутри миграции копией `normalize` (комментарий: «копия `core/extraction/quotes.normalize`, держать одинаковой»). Тест: строки с ё, кавычками, тире, пробелами — хеш миграции = `text_hash()`. Тест миграции на данных: пост до `0019` получает хеш, `downgrade` удаляет всё.
  Образец: `0016_llm_models.py` (данные в миграции); тест `test_migration_0016_downgrades_to_0015_and_returns`.
  Рецепт: 1.
  Читать: «Миграции».
  Готово, когда: `tests/test_models.py`, `tests/test_store.py`, `tests/test_docs.py` зелёные.
  Документация: `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md`.

- [ ] 4.2 Telethon: новые поля сообщения и чтение по id
  Файлы: `core/collector/telegram.py` (`normalize_message` + `reply_to_msg_id`, `grouped_id`, `media_kind`, `reactions` — «Допущения»; `TelegramCollector.fetch_by_ids(username, ids) -> dict[int, dict | None]`: части по `RECHECK_CHUNK`, каждая — `_request(self._client.get_messages, entity, ids=part)`, `None` и служебные → `None`), `tests/test_telegram.py`.
  Что сделать: только чтение, все запросы через `_request` (правило 5).
  Образец: `iter_new`; тесты `tests/test_telegram.py::test_get_channel_info` (фейковый клиент), тесты нормализации (`grep -n normalize tests/test_telegram.py`).
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — 250 id → 3 запроса с паузами; пропавшее сообщение → `None`; FloodWait внутри части ведёт себя как в `_request`; нормализация фото/опроса/реакций/ответа.
  Документация: `core/collector/CLAUDE.md` (точка входа `fetch_by_ids`).

- [ ] 4.3 `save_posts`: новые поля, версии текста, возврат в `new`
  Файлы: `core/collector/store.py` (`save_posts` пишет новые поля и `text_hash`; при конфликте также обновляет `reply_to_msg_id`, `grouped_id`, `media_kind`, `reactions`, `text_hash`; перед upsert читает прежние `text`/`text_hash`/`status` по `tg_msg_id` и для каждого изменившегося хеша: `PostVersion(text=старый, edit_date=старый)`, `text_changed_at = now`, у `done` при похожести < `TEXT_CHANGE_THRESHOLD` — `status = 'new'`. Общая часть — `apply_text_change(session, post, new_text, edit_date, now)` для 4.4), `tests/test_store.py`.
  Что сделать: идемпотентность — повтор с тем же текстом версий не множит. `error` и `skipped` — как раньше (`skipped` с текстом → `new`).
  Образец: `save_posts`; тесты `tests/test_store.py` (`grep -n "def test_"`).
  Рецепт: 2 не нужен (статус не новый), но переход `done` → `new` — новая строка таблицы переходов.
  Читать: «Статусы каналов и постов».
  Готово, когда: тесты — правка с похожестью 98 → версия, `done` остаётся; похожесть 50 → версия и `new`; повтор того же текста — без новой версии; `error` не сбрасывается.
  Документация: `docs/ARCHITECTURE.md` «Статусы каналов и постов» (строка `done` → `new`, правка «`done` и `error` при upsert не сбрасываются»); `core/collector/CLAUDE.md` (инвариант идемпотентности и ловушка «Правка текста уже извлечённого поста…»).

- [ ] 4.4 Повторный обход в `run_tick`
  Файлы: `core/collector/worker_tasks.py` (`recheck_interval(session)`, `recheck_window(session)` — как `poll_interval`; `recheck_step(session, collector, channel, now) -> int`: посты канала с `date >= now - window`, `deleted_at IS NULL` → `fetch_by_ids`; есть — `views`, `forwards`, `reactions`, `edit_date` и `apply_text_change`; `None` → `deleted_at = now`; `channel.last_recheck_at = now`. В `run_tick` — отдельный цикл после опроса по `active` каналам с `last_recheck_at IS NULL OR <= now - interval` (входит в проверку «есть работа»); ошибки канала и `FloodWaitTooLong` — как у `poll_step`; `TickResult` + `rechecked`), `worker/main.py` (лог/учёт `rechecked`, если `TickResult` распаковывается), `tests/test_worker_tasks.py`.
  Образец: `poll_step` и цикл опроса в `run_tick`; тесты `test_poll_adds_new_posts_and_repeat_does_not_duplicate`, `test_long_flood_wait_while_polling`.
  Рецепт: 3 (ключи `recheck_*`: чтение `get_setting` с умолчанием, строки в «Настройки»).
  Читать: «Тик воркера», «Статусы каналов и постов».
  Готово, когда: тесты — обход раз в интервал (второй тик в тот же день — без запросов); удалённое → `deleted_at`; правка → версия; счётчики обновлены; посты старше окна не запрашиваются; долгий FloodWait → `flood_wait`, курсор не сдвинут; все `tests/test_worker_tasks.py` зелёные.
  Документация: `docs/ARCHITECTURE.md` «Тик воркера» (шаг сбора: повторный обход), «Настройки» (`recheck_interval_hours`, `recheck_window_days`); `core/collector/CLAUDE.md`.

- [ ] 4.5 Удалённые посты: сводка и лента
  Файлы: `core/digest/input.py` (`collect_input` и `expired_without_digest`: `deleted_at IS NULL`), `web/templates/_posts.html` (бейдж «удалён» и «изменён» по `deleted_at`/`text_changed_at`; разметку `article.post` не трогать), `web/routes/channels.py` (если ленте нужны поля), `tests/test_digest_input.py`, `tests/test_web_channels.py`.
  Образец: `test_backfill_post_is_not_waiting`.
  Рецепт: нет.
  Читать: «Сводки, профиль, прогнозы, черновики» (абзац «Сводка»).
  Готово, когда: тесты — удалённый пост не ждёт сводку; в ленте видна пометка.
  Документация: `docs/ARCHITECTURE.md` (условия отбора сводки), `core/digest/CLAUDE.md`.

- [ ] 4.6 Профиль: медиа, правки, удаления
  Файлы: `core/profile/stats.py` (`channel_stats`: `media_only_posts`/`media_only_share`, `edited_after_extraction_posts`/`_share`, `deleted_posts`/`deleted_share` — определения в «Допущениях»), `web/templates/_profile.html` (три строки), `tests/test_profile_stats.py`.
  Образец: `repost_share` в `channel_stats`; тест `test_posts_per_day_and_shares`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты долей зелёные; старый профиль без ключей рендерится.
  Документация: `core/profile/CLAUDE.md` (состав статистики).

- [ ] 4.7 **СТОП**: проверка на настоящем канале
  Что сделать автору: (1) `docker compose up -d --build`, подождать тик сбора (или `docker compose exec -T worker python -m worker.main --once`). (2) В базе (команда «Запрос к базе» из `CLAUDE.md`) проверить у постов активного канала за последние дни: `reactions`, `media_kind`, `text_hash` заполнены; у каналов — `last_recheck_at`. (3) Если в одном из каналов за 3 дня был отредактированный или удалённый пост — убедиться, что у него `text_changed_at` и строка в `post_versions` или `deleted_at`. (4) В логах воркера нет FloodWait-ошибок обхода. Ответить в чат: «обход проверен» или что не так.
  Готово, когда: автор ответил.

## Пункт 5. Повторы без вызова LLM и независимость источников
Результат: у повторов есть `origin_post_id`. Их извлечение копируется без LLM и без прогнозов, в сводку они не идут, а сюжеты показывают, кто написал первым и кто переслал. Есть `prompts/digest_v3.md` (неактивный). Документация и шаги автора обновлены.
Проверка пункта: «Готово, когда (весь план)».

- [ ] 5.1 Миграция `0020_post_origin.py`
  Файлы: `core/db/migrations/versions/0020_post_origin.py`, `core/db/models.py` (`Post.origin_post_id`), `tests/test_models.py`, `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md` («Миграции»).
  Что сделать: колонка + индекс. Данными, в SQL: (а) `UPDATE` по `fwd_from_chat_id = channels.tg_id` и `fwd_from_msg_id = posts.tg_msg_id`; (б) для постов без (а) с `length(btrim(text)) >= 200` — самый ранний пост другого канала с тем же `text_hash` и `date` в пределах 7 дней раньше. Затем сжать цепочки до корня (`origin.origin_post_id` → он). `downgrade` — удалить колонку.
  Образец: тест `test_migration_0016_downgrades_to_0015_and_returns`.
  Рецепт: 1.
  Читать: «Миграции».
  Готово, когда: тест на данных — пересылка из канала в базе, повтор по хешу (≥ 200 символов, 3 дня), короткий повтор (< 200 — без связи), повтор старше 7 дней (без связи), повтор того же канала (без связи); откат; `tests/test_docs.py` зелёный.
  Документация: `core/db/CLAUDE.md`, `docs/ARCHITECTURE.md`.

- [ ] 5.2 Связывание при сборе
  Файлы: `core/collector/origins.py` (`link_origins(session, post_ids) -> int`: для каждого поста без `origin_post_id` правило (а), иначе (б); корень цепочки; обратное направление — ещё не связанные посты, для которых этот пост оригинал (а: их `fwd_from_*` указывают на него; б: тот же хеш, позже, в окне, ≥ 200)), `core/collector/store.py` (`save_posts` возвращает число новых как раньше и зовёт `link_origins` для вставленных и изменивших текст строк), `tests/test_origins.py`, `tests/CLAUDE.md` (строка таблицы для `core/collector/`).
  Что сделать: только `flush`. Пост не может быть оригиналом сам себе и посту своего канала.
  Образец: запросы в `core/collector/store.py`; тесты `tests/test_store.py`.
  Рецепт: нет.
  Читать: «Поток данных».
  Готово, когда: тесты — пересылка, хеш-повтор, повтор раньше оригинала (обратная связь), цепочка A→B→C даёт корень A, свой канал не связывается; `tests/test_store.py`, `tests/test_worker_tasks.py` зелёные.
  Документация: `core/collector/CLAUDE.md` (точка входа `origins.py`, определение собственного поста), `docs/ARCHITECTURE.md` «Поток данных» (строка «Связывание повторов»).

- [ ] 5.3 Копия извлечения без LLM
  Файлы: `core/extraction/reuse.py` (`reuse_extraction(session, post) -> Extraction | None`: текущее извлечение корня есть → новое `Extraction` поста (`is_current`, прежнее текущее сбрасывается как в `save_results`), `data` = копия + `reused_from`, `annotate_quotes` по своему тексту, `quote_ok_share`, `cost_usd = 0`, `snapshot_hash`/`model` оригинала; без прогнозов; `metric_values` оригинала → копии для метрик из `active_metrics_for(channel)` с `metric_version == metric.version`, `extraction_id` копии; статус `done`/`skipped` по `skip`; нет извлечения → `None`), `core/extraction/step.py` (`_take_batch`: до предфильтра пробует `reuse_extraction`; посты, чей корень в `new`, в пачку не берутся — `_live_posts` исключает их условием `NOT EXISTS`), `tests/test_extraction_reuse.py`, `tests/test_extraction_step.py`.
  Что сделать: тест «LLM не вызывался» — `FakeLLM` без ответов, после шага `calls == []`, у копии `cost_usd == 0`, `reused_from` есть, прогнозов нет, `llm_usage` пуст.
  Образец: `_prefilter` и `_take_batch` (`core/extraction/step.py`), `save_results` (`core/extraction/run.py`); `metric_store.save_values` для правил применимости; `FakeLLM` — `tests/test_extraction_step.py::test_batch_has_posts_of_one_channel`.
  Рецепт: нет.
  Читать: «Статусы каналов и постов» (переход `new` → `done`/`skipped` копией), «Метрики и версии».
  Готово, когда: тесты — копия; цитата, которой нет в тексте репоста, → `quote_ok = false`; метрика, не применимая к каналу репоста, не копируется; старая версия метрики не копируется; корень `new` → репост ждёт; корень без извлечения → обычный путь; `tests/test_extraction_*.py` зелёные.
  Документация: `core/extraction/CLAUDE.md` (конвейер: шаг копии), `docs/ARCHITECTURE.md` «Статусы каналов и постов» (кто ставит `done` копией), «Поток данных».

- [ ] 5.4 Вход сводки: без повторов, с признаком пересылки
  Файлы: `core/digest/input.py` (`collect_input`: `origin_post_id IS NULL`; `forwarded: true` — «Форматы JSON»; `expired_without_digest` — только собственные), `tests/test_digest_input.py`.
  Образец: `test_post_format_and_channel_roles`, `test_backfill_post_is_not_waiting`.
  Рецепт: нет.
  Читать: «Сводки, профиль, прогнозы, черновики».
  Готово, когда: тесты — повтор не во входе и без `digest_id`; пересылка из канала вне базы — во входе с `forwarded: true`; обычный пост без ключа.
  Документация: `docs/ARCHITECTURE.md` (отбор сводки), `core/digest/CLAUDE.md`.

- [ ] 5.5 `echo` и `first_post_id` у сюжетов
  Файлы: `core/digest/build.py` (`add_sources(session, stories) -> stories` после `clean_stories` в `build_digest`; `trial_digest` — тоже, ничего не сохраняя), `tests/test_digest_build.py`.
  Что сделать: формат — «Форматы JSON». Сортировку сюжетов не менять.
  Образец: `clean_stories` и его тесты.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — сюжет с постом, у которого два репоста в двух каналах, получает `echo` из двух элементов; `first_post_id` — самый ранний пост; сюжет без повторов — `echo: []`.
  Документация: `core/digest/CLAUDE.md`, `docs/ARCHITECTURE.md` (абзац «Сводка»: состав сюжета).

- [ ] 5.6 Страница сводки: «первым написал» и «переслали»
  Файлы: `web/routes/digests.py` (`story_views`: канал и ссылка `first_post_id`, список каналов `echo` со ссылками на посты), `web/templates/digest.html`, `tests/test_web_digests.py`.
  Что сделать: ссылки — на `posts.url` (t.me), не на `/digests/` (ловушка `web/CLAUDE.md`). Старые сводки без полей — без строк.
  Образец: `story_views`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тесты — строки видны при данных, отсутствуют у старой сводки; ловушка про `href="/digests/` не нарушена.
  Документация: нет.

- [ ] 5.7 Файл `prompts/digest_v3.md`
  Файлы: `prompts/digest_v3.md`, `tests/test_prompts.py`.
  Что сделать: копия `digest_v2.md` + описание ключа `forwarded` в «Что в запросе» + правило «пост с `forwarded: true` — пересылка чужого материала: не выдавай его за собственную позицию канала, в позиции пиши, что канал переслал». Слово «JSON» есть.
  Образец: `prompts/digest_v2.md`; `prompts/CLAUDE.md`.
  Рецепт: нет.
  Читать: нет.
  Готово, когда: тест — файл грузится, на базе с активной v2 неактивен.
  Документация: `prompts/CLAUDE.md` (есть `digest_v3`).

- [ ] 5.8 Миграции на данных P9 и старые извлечения
  Файлы: `tests/test_models.py` (тест: `temp_database()`, `upgrade 0016`, данные P9 — канал, посты (в том числе пересылка и дубль текста), извлечение v2-формы с прогнозом, сводка; `upgrade head`; проверка `text_hash`, `origin_post_id`, `settings.topics`; затем `downgrade 0016` и снова `head`), `tests/test_web_posts.py` (если 3.7 не покрыла: блок «Извлечено» v2-формы — 200).
  Образец: `test_migration_0016_downgrades_to_0015_and_returns`.
  Рецепт: нет.
  Читать: «Миграции».
  Готово, когда: тест зелёный; все тесты и линтер зелёные.
  Документация: нет.

- [ ] 5.9 Документация и шаги автора
  Файлы: `docs/ARCHITECTURE.md` (сверить все разделы, которые правили подзадачи 1.2–5.7: «Поток данных», «Статусы…», «Тик воркера», «Настройки», «Сводки…», «Состояние системы», «Миграции»), вложенные `CLAUDE.md` (`core/`, `core/collector/`, `core/extraction/`, `core/digest/`, `core/profile/`, `core/db/`, `web/`, `prompts/`, `tests/`), `docs/CHECKLIST.md` — раздел «Шаги автора после P10».
  Что сделать: вычитать по правилам `docs/CLAUDE.md` (текущее состояние, не история; имена из кода). В CHECKLIST: прогон эталона и активация `extraction_v3` (если 3.9 не закрыта); проверка обхода (если 4.7 не закрыта); активация `digest_v3` после пробной сводки на `/prompts`; где смотреть «Посты без сводки за 7 дней»; что повторы копируются без LLM и как это увидеть (`reused_from` в блоке «Извлечено» / `cost_usd = 0`).
  Образец: разделы «Шаги автора после …» в `docs/CHECKLIST.md`.
  Рецепт: нет.
  Читать: заголовки `docs/ARCHITECTURE.md`.
  Готово, когда: `tests/test_docs.py` зелёный после пересборки; все тесты и линтер зелёные.
  Документация: это она.

## Готово, когда (весь план)
- Тесты и линтер зелёные. Миграции применяются на чистой базе (`migrated_db_url`) и на базе с данными P9 (тест 5.8).
- Пока v3 не активирован, расход LLM не растёт. Описание формата для v2 не изменилось (страж хеша зелёный). Копирование извлечений для повторов покрыто тестом «LLM не вызывался» (5.3).
- Старые извлечения открываются без ошибок (3.7, 5.8).
- Новые версии промптов (`extraction_v3`, `digest_v3`) на рабочей базе не активны.

## Отчёт
В конце каждого пункта `/auto` пишет: подзадачи → коммиты; что проверено и какой командой (последняя строка вывода); что упрощено; расхождения постановки с кодом и как решены; сомнения и отступления субагентов.
В конце плана — список шагов, оставшихся за автором (3.9, 4.7, активация `digest_v3`, всё из CHECKLIST «Шаги автора после P10»).
