"""Monthly aggregation of metric values for the charts on the channel page.

Only the current version of a metric is used (P2.md: charts show the current version by
default). Months are calendar months of the post date in UTC, keys look like "2026-11".
Volumes are small, so the grouping is done in Python over one query.
"""

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Channel, Metric, MetricValue, Post

LIST_TOP = 10  # items of a "list" metric drawn on a chart (the most frequent over the period)

# Chart kind by metric type: a line for averages and shares, stacked bars for distributions.
LINE_TYPES = ("number", "scale", "boolean")
BAR_TYPES = ("choice", "list")
CHARTABLE_TYPES = LINE_TYPES + BAR_TYPES


def chartable(metric_type: str) -> bool:
    """Free text has no meaningful aggregate, so it is never charted."""
    return metric_type in CHARTABLE_TYPES


def month_key(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m")


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _list_items(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _valid(metric_type: str, options: list, value: Any) -> bool:
    if metric_type in ("number", "scale"):
        return _is_number(value)
    if metric_type == "boolean":
        return isinstance(value, bool)
    if metric_type == "choice":
        return isinstance(value, str) and value in options
    return bool(_list_items(value))


def _top_items(values: Iterable[Any]) -> set[str]:
    """The LIST_TOP most mentioned items of "list" values; ties by name for determinism."""
    total = Counter(item for v in values for item in _list_items(v))
    return {item for item, _ in sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))[:LIST_TOP]}


def _summarize(metric_type: str, options: list, values: list[Any], top: set[str]) -> dict:
    """Aggregate of already validated values (at least one)."""
    n = len(values)
    row: dict[str, Any] = {"n": n}
    if metric_type in ("number", "scale"):
        row["avg"] = sum(values) / n
    elif metric_type == "boolean":
        row["share"] = sum(1 for v in values if v) / n
    elif metric_type == "choice":
        counts = Counter(values)
        row["shares"] = {option: counts.get(option, 0) / n for option in options}
    else:
        counts = Counter(item for v in values for item in _list_items(v) if item in top)
        row["counts"] = dict(counts)
    return row


def aggregate_rows(metric_type: str, params: dict | None, values: Iterable[Any]) -> dict | None:
    """One aggregate over all values; None if there is no valid value or the type is text.

    Keys by type (`n` is the number of valid values):
    number/scale -> avg; boolean -> share of true; choice -> shares {option: share};
    list -> counts {item: mentions} limited to the LIST_TOP most frequent items.
    Values of a wrong shape are skipped.
    """
    if not chartable(metric_type):
        return None
    options = list((params or {}).get("options") or [])
    valid = [v for v in values if _valid(metric_type, options, v)]
    if not valid:
        return None
    top = _top_items(valid) if metric_type == "list" else set()
    return _summarize(metric_type, options, valid, top)


def aggregate_months(
    metric_type: str, params: dict | None, rows: Iterable[tuple[datetime, Any]]
) -> list[dict]:
    """(post date, value) pairs -> one dict per month, sorted by month.

    The keys are those of `aggregate_rows` plus `month`; for a "list" metric the top items
    are chosen over the whole period, not per month.
    """
    if not chartable(metric_type):
        return []
    options = list((params or {}).get("options") or [])
    by_month: dict[str, list[Any]] = defaultdict(list)
    for moment, value in rows:
        if _valid(metric_type, options, value):
            by_month[month_key(moment)].append(value)

    top: set[str] = set()
    if metric_type == "list":
        top = _top_items(v for values in by_month.values() for v in values)
    return [
        {"month": month, **_summarize(metric_type, options, by_month[month], top)}
        for month in sorted(by_month)
    ]


def monthly(
    session: Session, channel_id: int, metric: Metric, *, since: datetime | None = None
) -> list[dict]:
    """Monthly aggregate of the current version of `metric` over the posts of a channel."""
    if not chartable(metric.type):
        return []
    query = (
        select(Post.date, MetricValue.value)
        .join(Post, Post.id == MetricValue.post_id)
        .where(
            MetricValue.metric_id == metric.id,
            MetricValue.metric_version == metric.version,
            Post.channel_id == channel_id,
        )
    )
    if since is not None:
        query = query.where(Post.date >= since)
    return aggregate_months(metric.type, metric.params, session.execute(query).all())


def chart_spec(metric: Metric, months: list[dict]) -> dict:
    """Monthly rows -> a ready-to-draw description: x axis labels and named series."""
    labels = [m["month"] for m in months]
    if metric.type in ("number", "scale"):
        series = [{"name": "Среднее", "data": [round(m["avg"], 2) for m in months]}]
    elif metric.type == "boolean":
        series = [{"name": "Доля «да», %", "data": [round(m["share"] * 100, 1) for m in months]}]
    elif metric.type == "choice":
        series = [
            {
                "name": option,
                "data": [round(m["shares"].get(option, 0) * 100, 1) for m in months],
            }
            for option in (metric.params or {}).get("options") or []
        ]
    else:
        items = Counter()
        for m in months:
            items.update(m["counts"])
        names = [item for item, _ in sorted(items.items(), key=lambda kv: (-kv[1], kv[0]))]
        series = [
            {"name": item, "data": [m["counts"].get(item, 0) for m in months]} for item in names
        ]
    unit = {"choice": "%", "boolean": "%", "list": "упоминаний"}.get(metric.type, "")
    return {
        "metric_id": metric.id,
        "name": metric.name,
        "type": metric.type,
        "kind": "line" if metric.type in LINE_TYPES else "bar",
        "unit": unit,
        "params": metric.params or {},
        "months": labels,
        "n": [m["n"] for m in months],
        "series": series,
    }


def channel_charts(session: Session, channel_id: int) -> list[dict]:
    """Charts of a channel page: one per chartable metric that has values of its current version.

    A single query reads the values of all metrics; metrics of any status are included.
    """
    rows = session.execute(
        select(Metric, Post.date, MetricValue.value)
        .join(
            MetricValue,
            (MetricValue.metric_id == Metric.id) & (MetricValue.metric_version == Metric.version),
        )
        .join(Post, Post.id == MetricValue.post_id)
        .where(Post.channel_id == channel_id, Metric.type.in_(CHARTABLE_TYPES))
        .order_by(Metric.name, Metric.id)
    ).all()
    metrics: dict[int, Metric] = {}
    values: dict[int, list[tuple[datetime, Any]]] = defaultdict(list)
    for metric, moment, value in rows:
        metrics[metric.id] = metric
        values[metric.id].append((moment, value))
    charts = []
    for metric_id, metric in metrics.items():
        months = aggregate_months(metric.type, metric.params, values[metric_id])
        if months:
            charts.append(chart_spec(metric, months))
    return charts


def compare_channels(
    session: Session, metric: Metric, date_from: date | None, date_to: date | None
) -> list[dict]:
    """Compare channels by the current version of `metric` over [date_from, date_to].

    The bounds are UTC dates of the post, both inclusive; None means no bound. Only channels
    that have valid values in the period are returned, each with `posts` (posts with a value,
    same as `n`) and the aggregate of `aggregate_rows`. Sorted by posts descending, then by name.
    Free-text metrics are not compared: the result is empty.
    """
    if not chartable(metric.type):
        return []
    query = (
        select(Channel, MetricValue.value)
        .join(Post, Post.id == MetricValue.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(MetricValue.metric_id == metric.id, MetricValue.metric_version == metric.version)
    )
    if date_from is not None:
        query = query.where(Post.date >= datetime.combine(date_from, time.min, tzinfo=UTC))
    if date_to is not None:
        end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=UTC)
        query = query.where(Post.date < end)
    channels: dict[int, Channel] = {}
    values: dict[int, list[Any]] = defaultdict(list)
    for channel, value in session.execute(query).all():
        channels[channel.id] = channel
        values[channel.id].append(value)

    result = []
    for channel_id, channel in channels.items():
        aggregate = aggregate_rows(metric.type, metric.params, values[channel_id])
        if aggregate is None:
            continue
        result.append(
            {
                "channel_id": channel_id,
                "title": channel.title,
                "username": channel.username,
                "name": channel.title or channel.username or f"канал {channel_id}",
                "posts": aggregate["n"],
                **aggregate,
            }
        )
    result.sort(key=lambda r: (-r["posts"], r["name"].lower(), r["channel_id"]))
    return result


def compare_chart(metric: Metric, rows: list[dict]) -> dict | None:
    """`compare_channels` rows -> a bar chart description (one category per channel).

    number/scale: the average; boolean: share of "yes" in %; choice: stacked shares of the
    options in %; list: stacked mentions of the LIST_TOP most mentioned items over all channels.
    """
    if not rows:
        return None
    if metric.type in ("number", "scale"):
        series = [{"name": "Среднее", "data": [round(r["avg"], 2) for r in rows]}]
        unit = ""
    elif metric.type == "boolean":
        series = [{"name": "Доля «да», %", "data": [round(r["share"] * 100, 1) for r in rows]}]
        unit = "%"
    elif metric.type == "choice":
        series = [
            {"name": option, "data": [round(r["shares"].get(option, 0) * 100, 1) for r in rows]}
            for option in (metric.params or {}).get("options") or []
        ]
        unit = "%"
    else:
        total = Counter()
        for r in rows:
            total.update(r["counts"])
        names = [i for i, _ in sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))[:LIST_TOP]]
        series = [{"name": i, "data": [r["counts"].get(i, 0) for r in rows]} for i in names]
        unit = "упоминаний"
    return {
        "type": metric.type,
        "unit": unit,
        "params": metric.params or {},
        "channels": [r["name"] for r in rows],
        "n": [r["posts"] for r in rows],
        "stacked": metric.type in BAR_TYPES,
        "series": series,
    }
