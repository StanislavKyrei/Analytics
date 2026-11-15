# core/profile — разбор канала: быстрый анализ при подключении и профиль активного канала

Когда шаги выбирают канал и что делают при ошибках шлюза — `docs/ARCHITECTURE.md`, «Сводки, профиль, прогнозы, черновики» и «Шлюз LLM». Здесь только то, что нужно знать при правке кода.

## Точки входа
- `core/profile/quick.py`: `quick_analysis_step` — шаг воркера `channel_quick` (первый в `LLM_STEPS`, `worker/main.py`, до 5 каналов за тик). `analyze_quick` — один канал; `clean_suggestion` — очистка ответа.
- `core/profile/profile.py`: `profile_step` — шаг воркера `profile` (последний в `LLM_STEPS`). `build_profile` зовут ещё `profile_rebuild` (`web/routes/channels.py`) и пробный прогон промпта (`web/routes/prompts.py`, `store=False`, `purpose="profile_trial"`). `sample_posts`, `clean_answer`, `store_profile`.
- `core/profile/stats.py`: `channel_stats` — SQL-статистика канала для профиля; не вызывает LLM.

## Инварианты
- Выборка для быстрого анализа лежит в `channels.quick["sample"]` (пишет сборщик, `core/collector/worker_tasks.py`); сами посты не хранятся. Шаг берёт канал, у которого `quick["suggestion"]` пуст (SQL NULL или JSON `null`) — так работает и «Повторить анализ» (`channel_quick_retry`): он просто обнуляет `suggestion`.
- Ответ модели — подсказка, а не данные: роль только из `settings.roles` (без учёта регистра, пишется в канонической форме), темы только из `settings.topics` (`load_topics`, список передаётся в `clean_suggestion` и `build_user` параметром; не больше 5), примеры профиля только из `post_id` выборки. Всё остальное отбрасывается, длинные строки режутся.
- Без данных вызова LLM нет, но результат записывается (`{"no_sample": True}` у быстрого анализа, профиль только со статистикой у профиля): иначе шаг брал бы канал каждый тик.
- Неверный ответ после повтора (`MAX_ATTEMPTS` = 2) и `LLMRejected` шаг превращает в запись с `error` и идёт дальше; без повтора по тику, только по кнопке. Остальные ошибки шлюза пробрасываются и кончают шаг; уже сохранённые каналы остаются (коммит после каждого канала).
- Вызов LLM идёт до любых изменений в базе; новый `dict` присваивается в `channel.quick` / `channel.profile` целиком — иначе JSONB «на месте» SQLAlchemy не замечает.
- Профиль: при заданной `role_main` нужен и вердикт из `CHANNEL_VERDICTS`, и текст; иначе ответ считается негодным и вызов повторяется. Без заданной роли вердикт может быть пуст.
- `channel_stats` читает только текущие извлечения (`is_current`) и возвращает JSON-совместимый словарь (без `Decimal` и `datetime`): он кладётся в `channels.profile` и в промпт. Агрегаты метрик — через `aggregate_rows` из `core/metrics/aggregate.py`, только активные метрики и текущая версия.

## Ловушки
- Профиль считается один раз: у канала с непустым `profile` шаг ничего не делает, пересчёт только вручную (`profile_rebuild`). Канал `active` с постами в статусе `new` пропускается, пока извлечение не кончится.
- Канал без проанализированных постов получает профиль только со статистикой, `answer = None`, и сам больше не пересчитывается.
- `profile_step` при ошибке модели пишет статистику заново (`channel_stats`) и `sample_ids = []`; затраты неудачных попыток видны только в `llm_usage`, в `profile["cost_usd"]` их нет.
- `posts_per_day` считается по промежутку между первым и последним постом, не меньше суток; доли реклам, репостов, пропусков, постов «только с медиа», изменённых после разбора (`text_changed_at` позже `created_at` хотя бы одного извлечения) и удалённых (`deleted_at`) — от всех постов канала, включая `skipped`; у профилей, сохранённых до этих ключей, их нет, шаблон `_profile.html` показывает «—».
- Реклама в `_ad_posts` определяется по правилу префильтра (`skip_reason` из `core/extraction/prefilter.py`) или по подстроке «реклам» в `skip_reason` модели.
- `_clip` дублируется в `quick.py` и `profile.py`; правя одно, смотри другое.

## Как проверить
- `tests/test_profile_quick.py` (быстрый анализ, шаг, порядок в воркере), `tests/test_profile.py` (очистка, выборка, `build_profile`, `profile_step`), `tests/test_profile_stats.py` (статистика). Команды — в корневом `CLAUDE.md`, «Команды».
- LLM в тестах — подставной `llm`.

## Связи
- `core/llm_gateway/CLAUDE.md`: `call_llm`, `LLMBadResponse`, `LLMRejected`; `core/db/CLAUDE.md`: `Channel.quick`, `Channel.profile`, `CHANNEL_VERDICTS`; `core/collector/CLAUDE.md`: запись `quick["sample"]`; `core/metrics/CLAUDE.md`: `aggregate_rows`.
- `core/prompts.py`: `active_prompt` для `channel_quick` и `profile`; `web/routes/channels.py`: решение по каналу (`review` → `backfill`), «Повторить анализ», «Пересчитать».
- `docs/ARCHITECTURE.md`: «Статусы каналов и постов», «Сводки, профиль, прогнозы, черновики».
