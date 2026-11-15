# core/extraction — извлечение из постов: пре-фильтр, сборка промпта, вызов LLM, проверка ответа и цитат, запись

## Точки входа
- `core/extraction/step.py`: `extraction_step(session, max_batches, llm)` — шаг воркера (`worker/main.py`, `EXTRACTION_BATCHES_PER_TICK`). Сначала поток `daily` (`is_backfill = false`), потом история (`backfill`), в обоих случаях новые посты первыми. `retry_errors` возвращает `error` в `new` (кнопка в `web/routes/channels.py`).
- `core/extraction/run.py`: `extract_posts` — вызов LLM и разбор, в базу ничего не пишет; `save_results` — запись снимка, извлечений, прогнозов, значений метрик, статусов постов. Их же зовут `web/routes/posts.py` (повторное извлечение одного поста) и `web/routes/prompts.py` (пробный прогон).
- `core/extraction/prefilter.py` (`skip_reason`), `build.py` (префикс, хеш, `build_user`), `schema.py` (`parse_batch`, `clean_post`, `schema_description`), `quotes.py` (`annotate_quotes`, `numbers_in`).

## Инварианты
- Конвейер: `skip_reason` → `build_prefix` + `build_user` → `extract_posts` → `parse_batch` → `annotate_quotes` → `save_results`. Пачка — до `BATCH_SIZE` постов одного канала и одного приоритета; метрики берутся по каналу первого поста (`metrics_for_posts`).
- Правило рекламы в пре-фильтре узкое (`_AD_RE`, `IGNORECASE | MULTILINE`): отдельное слово `erid`, `#реклама`, «на правах рекламы», «партнёрский пост» и строка, состоящая только из слова «реклама» (можно с точкой или двоеточием). Слово «реклама» внутри фразы («реклама на ТВ запрещена», «рынок рекламы упал») пост не отбрасывает: такие посты идут в модель.
- Пре-фильтр работает лениво при сборе пачки (`_take_batch`): отсеянный пост сразу `skipped`, LLM не вызывается; пачка добирается следующими постами.
- Формат `user` (`build_user`): `USER_INSTRUCTION` + `\n\n` + `json.dumps({"posts": [{"id", "date", "text"}]}, ensure_ascii=False)`; текст поста — только значение JSON-строки, а не часть разметки запроса (защита от подделки структуры). Те же правила у `core/metrics/only.py`. Тестовые `FakeLLM` достают id постов из `user` регулярным выражением `\{"id": (\d+), "date"`.
- Префикс (`build_prefix`) идёт как `system`, посты — как `user`, и для одинаковых аргументов префикс побайтово тот же: провайдер (DeepSeek) кэширует по префиксу. Любое переменное содержимое в префиксе ломает кэш и меняет хеш. Описание схемы входит в хеш: `test_schema_description_hash_unchanged` падает при его правке — это намеренный сигнал, что хеши всех будущих извлечений сменятся.
- Снимок (`save_snapshot`, хеш sha256) и модель пишутся у каждого извлечения (правило 7). Снимок сохраняется в `save_results`, не в `extract_posts`: шлюз коммитит сессию после `llm_usage`, поэтому данные извлечения нельзя менять до вызова LLM.
- `is_current`: новое извлечение поста становится текущим, прежнее остаётся с `is_current = false` вместе со своими прогнозами; старое сначала сбрасывается (`uq_extractions_current` — не больше одного текущего на пост).
- Проверка ответа мягкая: `clean_post` чинит и пишет предупреждения (в `data["warnings"]`), негодный элемент отбрасывается, а не валит пачку. `ExtractionSchemaError` — только при неверной общей структуре. Пост без годного элемента (`ParsedBatch.missing`) спрашивается ещё раз отдельной пачкой, не вернулся снова — `failed` → `posts.error` = `POST_NOT_RETURNED`.
- Цитаты: `annotate_quotes` ставит `quote_ok` на каждый claim/event/number (нет цитаты → `False`). У claims и events цитата короче `MIN_QUOTE_LENGTH = 12` символов после `normalize` тоже даёт `False` (короткая цитата совпадает почти с любым текстом); у numbers порога нет («2,5%»). У numbers `quote_ok` = цитата найдена И (`value` пуст или в цитате есть число, равное `value`): `numbers_in(text)` берёт числа как написано (запятая = точка, пробелы-разделители тысяч убираются, масштаб «млрд» не пересчитывается, сравнение `math.isclose(rel_tol=1e-9)`); `quote_ok_share` считается как раньше: доля элементов с цитатой и `quote_ok = True` (цифра с цитатой без своего числа в долю не входит). Прогнозы (`_forecast_rows` в `run.py`) создаются только для claim `kind = forecast` с `quote_ok`. Числа и события цитату проверяют, но в прогнозы не идут.
- Значения метрик сохраняются только для кодов, которые были в префиксе (`batch.metrics`); при явном `metrics_block` (пробный прогон) значений нет.
- Статусы постов и реакции на исключения шлюза — `docs/ARCHITECTURE.md`, «Статусы каналов и постов» и «Шлюз LLM». Здесь только деталь шага: при `LLMRejected` пачка делится `split_on_reject` пополам до одного поста, тот становится `error`, текст ответа API — в `posts.error` (до `ERROR_MAX_LEN`), остальные сохраняются по частям.

## Ловушки
- `ExtractionFailed` не делит пачку: `call` в `extraction_step` превращает его в результат, и все посты части получают `error` «Модель ответила неверно дважды». Делится только `LLMRejected`.
- Пачка вместе со всеми половинами считается одной в лимите `max_batches`.
- `error` посты сами не повторяются, только через `retry_errors` (и она чистит `posts.error`); `save_results` у `done` и `skipped` тоже обнуляет `posts.error`.
- `quote_ok` — ключ внутри `extractions.data`, не колонка. Его читают `core/digest/input.py` и `core/drafts.py`: утверждение без `quote_ok is True` в сводку и черновик не попадает. Порог `QUOTE_THRESHOLD = 90` (`rapidfuzz.partial_ratio` по нормализованному тексту: регистр, ё/е, кавычки, тире, пробелы). Нормализованная цитата — точная подстрока: найдена, как раньше. Иначе (нечёткое совпадение) берётся фрагмент текста из `partial_ratio_alignment`, расширенный до целых слов, и у цитаты и фрагмента сравниваются множества отрицаний (`не`, `нет`, `ни`, `без`, `not`, `no`, `never`, окончание `n't`; по границам слов) и множества `numbers_in`: не совпали — `False`. Опечатка прощается, пропавшее или добавленное «не» и «5» вместо «6» — нет. Относится ко всем спискам (`claims`, `events`, `numbers`). Число, разрезанное окном фрагмента посередине группы тысяч («1 200 000»), даёт ложный отказ: это принятая цена.
- Прогноз без уверенности получает `FORECAST_DEFAULT_CONFIDENCE`; вероятность — `probability_for` по `confidence_scale` из настроек (`core/forecasts.py`); итоги прогнозов переносит `carry_outcomes` при повторном извлечении.
- Стоимость пачки делится между постами поровну (`ExtractionItem.cost_usd`), платный неудачный вызов в стоимость не входит, но записан в `llm_usage`.
- `core/profile/stats.py` повторно зовёт `skip_reason` для подсчёта рекламы: смена правил рекламы меняет и профиль.

## Как проверить
- `tests/test_prefilter.py`, `tests/test_extraction_build.py`, `tests/test_extraction_schema.py`, `tests/test_quotes.py`, `tests/test_extraction_step.py` (шаг, приоритеты, деление пачки, остановки), `tests/test_extraction_run.py` (запись, метрики, прогнозы; искать по `grep -n "def test_"`, целиком не читать). Команды — в корневом `CLAUDE.md`, «Команды».
- LLM в тестах — только подставной `llm`, реальных вызовов нет.

## Связи
- `core/llm_gateway/CLAUDE.md`: `call_llm`, исключения, `split_on_reject`; `core/db/CLAUDE.md`: `Extraction`, `Post`, индексы.
- `core/prompts.py`: `active_prompt`, `save_snapshot`; `core/metrics/store.py`: `active_metrics_for`, `metrics_block`, `save_values`; `core/forecasts.py`: `probability_for`, `carry_outcomes`.
- `docs/ARCHITECTURE.md`: «Промпты и снимки», «Метрики и версии», «Сводки, профиль, прогнозы, черновики».
