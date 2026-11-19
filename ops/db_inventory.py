"""Read-only database inventory: tables, row counts, sizes, date ranges.

Run `docker compose exec -T dev python -m ops.db_inventory` (in `web` after
`docker compose up -d --build`). The session starts with `SET TRANSACTION READ ONLY`, runs only
`SELECT` and ends with `rollback`. Only counts, sizes and dates are read: never text or secret
columns, never channel names.
"""

import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from core.config import get_settings
from core.db.models import DRAFT_STATUSES, METRIC_RUN_STATUSES
from core.db.session import SessionLocal

PREFIX = "db_inventory:"
# The first existing column of a table gives its date range.
DATE_COLUMNS = ("date", "created_at", "ts", "saved_at")
TABLE_HEADERS = ("Таблица", "Строк", "Размер", "Самая старая", "Самая новая")
NO_VALUE = "—"
_SIZE_UNITS = ("Б", "КБ", "МБ", "ГБ", "ТБ")

# Channel statuses whose data is a cleanup candidate.
CLEANUP_CHANNEL_STATUSES = ("rejected", "paused")
# `llm_usage` purposes shown separately: history metric runs and trial calls.
CLEANUP_PURPOSES = ("metric_run", "metric_trial", "extraction_trial")
EXTRACTION_LABELS = {
    "total": "Извлечений всего",
    "not_current": "Нетекущих",
    "not_current_with_forecasts": "Нетекущих с прогнозами",
    "forecasts": "Прогнозов на нетекущих",
    "forecasts_with_outcome": "Из них с исходом",
    "not_current_with_metric_values": "Нетекущих со значениями метрик",
    "metric_values": "Значений метрик на нетекущих",
    "not_current_unreferenced": "Нетекущих без ссылок",
    "gold_items": "Эталонов на постах с нетекущими",
}
CHANNEL_HEADERS = ("Статус", "Каналов", "Постов", "Извлечений", "Текущих", "Прогнозов", "С исходом")
RUN_HEADERS = ("Что", "Число", "Самая старая", "Самая новая", "Расход, $")
PROMPT_HEADERS = ("Вид", "Версий", "Активных", "Без извлечений", "Из них со ссылками")
HISTORY_HEADERS = ("Таблица", "Строк", "Самая старая", "Самая новая")
DIGEST_REF_LABELS = {
    "by_drafts": "drafts",
    "by_story_posts": "story_posts",
    "by_thesis_claims": "thesis_claims",
    "by_posts": "posts.digest_id",
    "unreferenced": "без ссылок",
}


def _date_column(session: Session, table: str) -> str | None:
    columns = set(
        session.scalars(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = :table"
            ),
            {"table": table},
        )
    )
    return next((name for name in DATE_COLUMNS if name in columns), None)


def table_stats(session: Session) -> list[dict]:
    """Every table of schema `public`, largest first (then by name).

    Fields: `table`, `rows`, `size_bytes` (with indexes and TOAST), `oldest`, `newest` (min/max of
    the first column of `DATE_COLUMNS` the table has, else None).
    """
    quote = session.get_bind().dialect.identifier_preparer.quote
    tables = session.scalars(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    ).all()
    result = []
    for table in tables:
        quoted = quote(table)
        size = session.scalar(
            text("SELECT pg_total_relation_size(CAST(:name AS regclass))"),
            {"name": f"public.{quoted}"},
        )
        column = _date_column(session, table)
        if column is None:
            rows = session.scalar(text(f"SELECT count(*) FROM public.{quoted}"))
            oldest = newest = None
        else:
            q_column = quote(column)
            rows, oldest, newest = session.execute(
                text(f"SELECT count(*), min({q_column}), max({q_column}) FROM public.{quoted}")
            ).one()
        result.append(
            {
                "table": table,
                "rows": rows,
                "size_bytes": size,
                "oldest": oldest,
                "newest": newest,
            }
        )
    result.sort(key=lambda item: (-item["size_bytes"], item["table"]))
    return result


def _one(session: Session, sql: str, **params) -> dict:
    return dict(session.execute(text(sql), params).mappings().one())


def _span(session: Session, table: str, column: str) -> dict:
    """`count`, `oldest`, `newest` of a fixed table and date column."""
    return _one(
        session,
        f"SELECT count(*) AS count, min({column}) AS oldest, max({column}) AS newest FROM {table}",
    )


def _by_status(session: Session, table: str, statuses: Sequence[str]) -> dict[str, int]:
    counts = dict.fromkeys(statuses, 0)
    rows = session.execute(text(f"SELECT status, count(*) FROM {table} GROUP BY status"))
    counts.update((status, n) for status, n in rows)
    return counts


def _extraction_candidates(session: Session) -> dict:
    refs = _one(
        session,
        """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE NOT is_current) AS not_current,
               count(*) FILTER (WHERE NOT is_current AND has_forecasts)
                   AS not_current_with_forecasts,
               count(*) FILTER (WHERE NOT is_current AND has_values)
                   AS not_current_with_metric_values,
               count(*) FILTER (WHERE NOT is_current AND NOT has_forecasts AND NOT has_values)
                   AS not_current_unreferenced
        FROM (
            SELECT e.is_current,
                   EXISTS (SELECT 1 FROM forecasts f WHERE f.extraction_id = e.id) AS has_forecasts,
                   EXISTS (SELECT 1 FROM metric_values m WHERE m.extraction_id = e.id)
                       AS has_values
            FROM extractions e
        ) AS t
        """,
    )
    forecasts = _one(
        session,
        """
        SELECT count(*) AS forecasts,
               count(*) FILTER (WHERE f.outcome IS NOT NULL) AS forecasts_with_outcome
        FROM forecasts f JOIN extractions e ON e.id = f.extraction_id
        WHERE NOT e.is_current
        """,
    )
    values = session.scalar(
        text(
            "SELECT count(*) FROM metric_values m JOIN extractions e ON e.id = m.extraction_id "
            "WHERE NOT e.is_current"
        )
    )
    gold = session.scalar(
        text(
            "SELECT count(*) FROM gold_items g WHERE EXISTS (SELECT 1 FROM extractions e "
            "WHERE e.post_id = g.post_id AND NOT e.is_current)"
        )
    )
    merged = {**refs, **forecasts, "metric_values": values, "gold_items": gold}
    return {key: merged[key] for key in EXTRACTION_LABELS}


def _channel_candidates(session: Session) -> dict:
    result = {}
    for status in CLEANUP_CHANNEL_STATUSES:
        params = {"status": status}
        counts = _one(
            session,
            """
            SELECT (SELECT count(*) FROM channels c WHERE c.status = :status) AS channels,
                   (SELECT count(*) FROM posts p JOIN channels c ON c.id = p.channel_id
                    WHERE c.status = :status) AS posts
            """,
            **params,
        )
        counts |= _one(
            session,
            """
            SELECT count(*) AS extractions,
                   count(*) FILTER (WHERE e.is_current) AS current_extractions
            FROM extractions e JOIN posts p ON p.id = e.post_id
            JOIN channels c ON c.id = p.channel_id
            WHERE c.status = :status
            """,
            **params,
        )
        counts |= _one(
            session,
            """
            SELECT count(*) AS forecasts,
                   count(*) FILTER (WHERE f.outcome IS NOT NULL) AS forecasts_with_outcome
            FROM forecasts f JOIN posts p ON p.id = f.post_id
            JOIN channels c ON c.id = p.channel_id
            WHERE c.status = :status
            """,
            **params,
        )
        result[status] = counts
    return result


def _run_candidates(session: Session, now: datetime) -> dict:
    metric_runs = _one(
        session,
        "SELECT count(*) AS count, min(created_at) AS oldest, max(created_at) AS newest, "
        "coalesce(sum(cost_usd), 0) AS cost_usd FROM metric_runs",
    )
    metric_runs["by_status"] = _by_status(session, "metric_runs", METRIC_RUN_STATUSES)
    gold_runs = _one(
        session,
        "SELECT count(*) AS count, min(created_at) AS oldest, max(created_at) AS newest, "
        "coalesce(sum(cost_usd), 0) AS cost_usd FROM gold_runs",
    )
    by_purpose = {purpose: {"calls": 0, "cost_usd": 0.0} for purpose in CLEANUP_PURPOSES}
    rows = session.execute(
        text(
            "SELECT purpose, count(*), coalesce(sum(cost_usd), 0) FROM llm_usage "
            "WHERE purpose IN :purposes GROUP BY purpose"
        ).bindparams(bindparam("purposes", expanding=True)),
        {"purposes": list(CLEANUP_PURPOSES)},
    )
    for purpose, calls, cost in rows:
        by_purpose[purpose] = {"calls": calls, "cost_usd": cost}
    start = now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=32)).replace(day=1)
    usage = _one(
        session,
        """
        SELECT count(*) AS count, min(ts) AS oldest, max(ts) AS newest,
               coalesce(sum(cost_usd) FILTER (WHERE ts >= :start AND ts < :end), 0)
                   AS month_cost_usd
        FROM llm_usage
        """,
        start=start,
        end=end,
    )
    return {
        "metric_runs": metric_runs,
        "gold_runs": gold_runs,
        "llm_usage_by_purpose": by_purpose,
        "llm_usage": usage,
    }


def _prompt_candidates(session: Session) -> dict:
    rows = session.execute(
        text(
            """
            SELECT kind,
                   count(*) AS versions,
                   count(*) FILTER (WHERE is_active) AS active,
                   count(*) FILTER (WHERE NOT used) AS without_extractions,
                   count(*) FILTER (WHERE NOT used AND referenced) AS with_other_refs
            FROM (
                SELECT p.kind, p.is_active,
                       EXISTS (SELECT 1 FROM prompt_snapshots s
                               JOIN extractions e ON e.snapshot_hash = s.hash
                               WHERE s.prompt_id = p.id) AS used,
                       EXISTS (SELECT 1 FROM prompt_snapshots s WHERE s.prompt_id = p.id)
                       OR EXISTS (SELECT 1 FROM gold_runs g WHERE g.prompt_id = p.id)
                           AS referenced
                FROM prompts p
            ) AS t
            GROUP BY kind ORDER BY kind
            """
        )
    ).mappings()
    by_kind = {row["kind"]: {k: v for k, v in row.items() if k != "kind"} for row in rows}
    snapshots = session.scalar(
        text(
            "SELECT count(*) FROM prompt_snapshots s WHERE NOT EXISTS "
            "(SELECT 1 FROM extractions e WHERE e.snapshot_hash = s.hash)"
        )
    )
    return {"by_kind": by_kind, "snapshots_without_extractions": snapshots}


def _history_candidates(session: Session) -> dict:
    digests = _span(session, "digests", "created_at")
    digests |= _one(
        session,
        """
        SELECT (SELECT count(DISTINCT digest_id) FROM drafts) AS by_drafts,
               (SELECT count(DISTINCT digest_id) FROM story_posts) AS by_story_posts,
               (SELECT count(DISTINCT digest_id) FROM thesis_claims) AS by_thesis_claims,
               (SELECT count(DISTINCT digest_id) FROM posts) AS by_posts,
               (SELECT count(*) FROM digests d
                WHERE NOT EXISTS (SELECT 1 FROM drafts x WHERE x.digest_id = d.id)
                  AND NOT EXISTS (SELECT 1 FROM story_posts x WHERE x.digest_id = d.id)
                  AND NOT EXISTS (SELECT 1 FROM thesis_claims x WHERE x.digest_id = d.id)
                  AND NOT EXISTS (SELECT 1 FROM posts x WHERE x.digest_id = d.id))
                   AS unreferenced
        """,
    )
    drafts = _span(session, "drafts", "created_at")
    drafts["by_status"] = _by_status(session, "drafts", DRAFT_STATUSES)
    return {
        "post_versions": _span(session, "post_versions", "saved_at"),
        "digests": digests,
        "drafts": drafts,
    }


def cleanup_candidates(session: Session, now: datetime | None = None) -> dict[str, dict]:
    """Counts, sums and dates of data that may be cleaned up; groups:

    `extractions` (non-current and what refers to them), `channels` (by `CLEANUP_CHANNEL_STATUSES`),
    `runs` (metric and gold runs, `llm_usage`; the month is the UTC month of `now`), `prompts`
    (by kind, unused versions; snapshots without extractions), `history` (post versions, digests
    and what refers to them, drafts).
    """
    return {
        "extractions": _extraction_candidates(session),
        "channels": _channel_candidates(session),
        "runs": _run_candidates(session, now or datetime.now(UTC)),
        "prompts": _prompt_candidates(session),
        "history": _history_candidates(session),
    }


def format_size(size: int) -> str:
    """Bytes in 1024 steps: `512 Б`, `1.5 КБ`, `3.2 МБ`."""
    if size < 1024:
        return f"{size} {_SIZE_UNITS[0]}"
    value = size / 1024
    unit = 1
    while value >= 1024 and unit < len(_SIZE_UNITS) - 1:
        value /= 1024
        unit += 1
    return f"{value:.1f} {_SIZE_UNITS[unit]}"


def format_moment(value: datetime | None, tz: ZoneInfo) -> str:
    """A stored UTC moment in the display time zone, to the minute; None -> `NO_VALUE`."""
    if value is None:
        return NO_VALUE
    return value.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def format_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """A plain text table: first column left-aligned, the rest right-aligned."""
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(width, len(cell)) for width, cell in zip(widths, row, strict=True)]

    def line(cells: Sequence[str]) -> str:
        parts = [
            cell.ljust(width) if i == 0 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(cells, widths, strict=True))
        ]
        return "  ".join(parts).rstrip()

    rule = "  ".join("-" * width for width in widths)
    return "\n".join([line(headers), rule, *(line(row) for row in rows)])


def format_table_stats(stats: list[dict], tz: ZoneInfo) -> str:
    rows = [
        (
            item["table"],
            str(item["rows"]),
            format_size(item["size_bytes"]),
            format_moment(item["oldest"], tz),
            format_moment(item["newest"], tz),
        )
        for item in stats
    ]
    total = sum(item["size_bytes"] for item in stats)
    return (
        f"{PREFIX} таблиц {len(stats)}, всего {format_size(total)}, время {tz.key}\n"
        + format_table(TABLE_HEADERS, rows)
    )


def format_cost(value: float) -> str:
    return f"{value:.4f}"


def _counts_table(first_header: str, counts: dict[str, int]) -> str:
    return format_table((first_header, "Число"), [(key, str(n)) for key, n in counts.items()])


def format_cleanup(candidates: dict[str, dict], tz: ZoneInfo) -> str:
    """`cleanup_candidates` as titled plain text tables, dates in `tz`."""
    extractions = candidates["extractions"]
    channels = candidates["channels"]
    runs = candidates["runs"]
    prompts = candidates["prompts"]
    history = candidates["history"]

    def span_row(label: str, item: dict, *extra: str) -> tuple[str, ...]:
        return (
            label,
            str(item["count"]),
            format_moment(item["oldest"], tz),
            format_moment(item["newest"], tz),
            *extra,
        )

    run_rows = [
        span_row(name, runs[name], format_cost(runs[name]["cost_usd"]))
        for name in ("metric_runs", "gold_runs")
    ]
    run_rows.append(span_row("llm_usage", runs["llm_usage"], NO_VALUE))
    purpose_rows = [
        (purpose, str(item["calls"]), format_cost(item["cost_usd"]))
        for purpose, item in runs["llm_usage_by_purpose"].items()
    ]
    prompt_rows = [
        (
            kind,
            str(item["versions"]),
            str(item["active"]),
            str(item["without_extractions"]),
            str(item["with_other_refs"]),
        )
        for kind, item in prompts["by_kind"].items()
    ]
    digests = history["digests"]
    sections = [
        f"{PREFIX} кандидаты на чистку: извлечения\n"
        + format_table(
            ("Показатель", "Число"),
            [(label, str(extractions[key])) for key, label in EXTRACTION_LABELS.items()],
        ),
        f"{PREFIX} кандидаты на чистку: каналы\n"
        + format_table(
            CHANNEL_HEADERS,
            [
                (
                    status,
                    *(
                        str(item[key])
                        for key in (
                            "channels",
                            "posts",
                            "extractions",
                            "current_extractions",
                            "forecasts",
                            "forecasts_with_outcome",
                        )
                    ),
                )
                for status, item in channels.items()
            ],
        ),
        f"{PREFIX} кандидаты на чистку: прогоны и вызовы LLM\n"
        + format_table(RUN_HEADERS, run_rows)
        + "\n\n"
        + _counts_table("Статус metric_runs", runs["metric_runs"]["by_status"])
        + "\n\n"
        + format_table(("Назначение llm_usage", "Вызовов", "Расход, $"), purpose_rows)
        + "\n\nрасход llm_usage за текущий месяц (UTC), $: "
        + format_cost(runs["llm_usage"]["month_cost_usd"]),
        f"{PREFIX} кандидаты на чистку: промпты\n"
        + format_table(PROMPT_HEADERS, prompt_rows)
        + f"\nснимков промпта без извлечений: {prompts['snapshots_without_extractions']}",
        f"{PREFIX} кандидаты на чистку: история\n"
        + format_table(
            HISTORY_HEADERS,
            [span_row(name, history[name]) for name in ("post_versions", "digests", "drafts")],
        )
        + "\n\n"
        + _counts_table("Статус drafts", history["drafts"]["by_status"])
        + "\n\n"
        + format_table(
            ("Ссылка на сводку", "Сводок"),
            [(label, str(digests[key])) for key, label in DIGEST_REF_LABELS.items()],
        ),
    ]
    return "\n\n".join(sections)


def main(session_factory: Callable[[], Session] = SessionLocal) -> int:
    tz = ZoneInfo(get_settings().app_tz)
    try:
        with session_factory() as session:
            try:
                session.execute(text("SET TRANSACTION READ ONLY"))
                stats = table_stats(session)
                candidates = cleanup_candidates(session)
            finally:
                session.rollback()
    except Exception as exc:  # foreign error text may hold connection details
        print(f"{PREFIX} ошибка чтения базы: {type(exc).__name__}")
        return 1
    print(format_table_stats(stats, tz))
    print()
    print(format_cleanup(candidates, tz))
    return 0


if __name__ == "__main__":
    sys.exit(main())
