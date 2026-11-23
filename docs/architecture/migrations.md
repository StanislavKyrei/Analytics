# Migrations

Files: `core/db/migrations/versions/`, a linear chain `0001` → `0028`; each has a `downgrade`. `web` runs `alembic upgrade head` on start (`make migrate` — by hand). How to write a new one: `core/db/migrations/CLAUDE.md`.

| No. | File | What it changes |
|---|---|---|
| 0026 | `0026_channel_subscription.py` | `channels`: `subscription` (NOT NULL, default `none`, CHECK `ck_channels_subscription`), `subscription_error`, `subscription_at`, |
| | | `subscribed_account_id` (FK `tg_accounts.id` SET NULL), `access_hash`; table `channel_invites` (`channel_id` FK CASCADE, unique; `invite_enc`; closed to MCP); |
| | | global unique `channels_tg_id_key` → partial `uq_channels_tg_id_live`; `backfill`/`active`/`paused` get `want_join`. |
| | | `downgrade` drops the table and columns, clears `tg_id` of rejected duplicates, restores `channels_tg_id_key` |
| 0027 | `0027_collect_settings.py` | `settings` only: `poll_interval_hours` → `poll_interval_minutes` (missing, 3 or not a positive number → 20; else `round(hours*60)`, at least 5), |
| | | `collect_concurrency` = 3 (`ON CONFLICT DO NOTHING`). `downgrade` writes `poll_interval_hours` = minutes / 60 and deletes both new keys |
| 0028 | `0028_channel_views.py` | table `channel_views` (`channel_id` FK `channels`, `snapshot_hash` FK `prompt_snapshots.hash`, no cascade; `content` JSONB; `cost_usd` default 0; |
| | | index `ix_channel_views_channel_created`; closed to MCP); `ck_prompts_kind` + `channel_view`. `downgrade` drops the table and the `channel_view` prompts (snapshots lose the link) |

Older migrations: `ls core/db/migrations/versions` and the file itself.

Tests build the schema with `alembic upgrade head` (`tests/conftest.py`, `tests/dbutil.py`), not `create_all`: partial indexes and `search` exist only in migrations.

## Idempotency indexes
Repeated writes create no duplicates because writers upsert or `ON CONFLICT DO NOTHING` on these keys.

| Key | Guarantees |
|---|---|
| `uq_posts_channel_msg` | one post per (`channel_id`, `tg_msg_id`); the collector upserts |
| `uq_channels_tg_id_live` | partial: `tg_id` unique where `status <> 'rejected'`; NULL never conflicts, rejected duplicates allowed |
| `channel_invites.channel_id` unique | one invite per channel; a new link replaces the old one |
| `uq_channels_username_live` | partial: `lower(username)` unique where `status <> 'rejected'`; a rejected channel can be added again |
| `uq_prompts_kind_version`, `uq_prompts_active_kind` | a version number per `kind` once; one active version per `kind` (partial, `is_active`) |
| `uq_extractions_current` | one current extraction per post (partial, `is_current`) |
| `uq_forecasts_extraction_claim` | one forecast per (`extraction_id`, `claim_local_id`) |
| `uq_metric_values_post_metric_version` | one value per (`post_id`, `metric_id`, `metric_version`) |
| `metrics.code` unique; `settings.key` primary key | `set_setting` upserts on `key` |
| `uq_tg_accounts_active`, `uq_tg_accounts_phone` | one active collector account (partial, `is_active`); phone unique, NULL never conflicts |
| `uq_tg_targets_kind_chat`, `uq_tg_targets_default_publish` | one chat per target kind; one default publish channel (partial `WHERE is_default`); `ck_tg_targets_default_publish`: `is_default` only for `publish` |
| `uq_llm_providers_name`, `uq_llm_models_provider_model` | provider name once; model name once per provider; `ck_llm_providers_kind`: `kind` in `LLM_PROVIDER_KINDS` |
| `uq_gold_items_post` | one gold item per post |
| `uq_stories_key`, `uq_story_posts_story_post` | one story per key; a post in a story once (`ON CONFLICT DO NOTHING`) |
| `uq_thesis_claims_thesis_claim` | one claim (`post_id`, `claim_local_id`) per thesis; a repeat updates `stance` and `digest_id` |
| `uq_question_edges_author`, `uq_question_edges_logic` | partial: (`from_id`, `to_id`, `kind`, `post_id`) `WHERE post_id IS NOT NULL`; (`from_id`, `to_id`, `kind`) `WHERE post_id IS NULL`; `ON CONFLICT DO NOTHING`, so a rejected edge never comes back |

## Foreign keys and checks
- No cascade (history never vanishes silently): children of `posts` (`post_versions` too), `gold_items.post_id`, `gold_runs.prompt_id`, `forecasts.question_id`;
  `story_posts` / `theses` / `thesis_claims` → `stories`, `posts`, `digests`, `channels`; all `question_edges` FKs (questions are merged, never deleted);
  `channel_views` → `channels`, `prompt_snapshots` (rows are only added).
- `RESTRICT`: `tg_targets.bot_id` (a bot with targets), `llm_models.provider_id` (a provider with models).
- `CASCADE`: `channel_invites.channel_id` (an invite is no history).
- `SET NULL`: `channels.subscribed_account_id`, `drafts.target_id`, `llm_usage.model_id`, `gold_runs.model_id` (the name stays in `gold_runs.model`), `posts.origin_post_id`, `questions.merged_into_id`.
- Value checks beside status lists: `ck_channels_subscription` (`CHANNEL_SUBSCRIPTIONS`), `ck_thesis_claims_stance` (`THESIS_STANCES`), `ck_questions_outcome` (`FORECAST_OUTCOMES`),
  `ck_forecasts_polarity` (`FORECAST_POLARITIES`), `ck_question_edges_kind` (`QUESTION_EDGE_KINDS`), `ck_question_edges_status` (`QUESTION_EDGE_STATUSES`).
  Edge statuses: `docs/architecture/questions-forecasts.md`.
- Step bookkeeping, so a paid call is not repeated every tick: `digests.theses_at`, `theses_attempts`, `theses_error`; `forecasts.link_attempts`.
- MCP reads only `READER_TABLES` (`mcp_server/db_role.py`); not `gold_items`, `gold_runs`, `post_versions`, `channel_invites`.
