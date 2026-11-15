"""Gold standard: scoring of an extraction against it (pure functions) and the storage and run
(`add_from_extraction`, `update_item`, `delete_item`, `run_gold`; flush only, the caller commits).
"""

import copy
import json
import math
from collections.abc import Callable, Sequence
from typing import Any

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Extraction, GoldItem, GoldRun, Post
from core.extraction.quotes import normalize
from core.extraction.run import ExtractionBatch, ExtractionFailed, extract_posts
from core.extraction.schema import validate_extraction
from core.extraction.step import BATCH_SIZE
from core.llm_gateway import LLMResult, resolve_model, split_on_reject
from core.topics import load_topics, topic_codes

GOLD_MATCH_THRESHOLD = 80  # min fuzz.ratio of normalized claim texts to count as a pair

FORECAST_KIND = "forecast"
_ITEM_KEYS = (
    "skip_ok",
    "claims_precision",
    "claims_recall",
    "kind_share",
    "forecasts_expected",
    "forecasts_actual",
    "deadline_share",
    "numbers_precision",
    "numbers_recall",
    "topics_jaccard",
)
_AVERAGED_KEYS = tuple(k for k in _ITEM_KEYS if k not in ("forecasts_expected", "forecasts_actual"))
_SUMMED_KEYS = ("forecasts_expected", "forecasts_actual")


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _claim_pair_score(expected: dict, actual: dict) -> float | None:
    """Similarity of two claims (equal non-empty quote counts as 100) or None if not a pair."""
    quote = normalize(expected.get("quote"))
    if quote and quote == normalize(actual.get("quote")):
        return 100.0
    score = fuzz.ratio(normalize(expected.get("text")), normalize(actual.get("text")))
    return score if score >= GOLD_MATCH_THRESHOLD else None


def _match_claims(expected: list[dict], actual: list[dict]) -> list[tuple[dict, dict]]:
    """Pairs one to one, the most similar first."""
    candidates = []
    for e_index, e_claim in enumerate(expected):
        for a_index, a_claim in enumerate(actual):
            score = _claim_pair_score(e_claim, a_claim)
            if score is not None:
                candidates.append((-score, e_index, a_index))
    candidates.sort()
    used_e: set[int] = set()
    used_a: set[int] = set()
    pairs = []
    for _, e_index, a_index in candidates:
        if e_index in used_e or a_index in used_a:
            continue
        used_e.add(e_index)
        used_a.add(a_index)
        pairs.append((expected[e_index], actual[a_index]))
    return pairs


def _deadline(claim: dict) -> Any:
    forecast = claim.get("forecast")
    return forecast.get("deadline") if isinstance(forecast, dict) else None


def _numbers_equal(expected: dict, actual: dict) -> bool:
    e_value, a_value = expected.get("value"), actual.get("value")
    if e_value is None or a_value is None:
        if e_value is not None or a_value is not None:
            return False
    elif not math.isclose(e_value, a_value, rel_tol=1e-9):
        return False
    return normalize(expected.get("unit")) == normalize(actual.get("unit"))


def _count_number_pairs(expected: list[dict], actual: list[dict]) -> int:
    used: set[int] = set()
    count = 0
    for e_number in expected:
        for index, a_number in enumerate(actual):
            if index not in used and _numbers_equal(e_number, a_number):
                used.add(index)
                count += 1
                break
    return count


def _topics_jaccard(expected: list, actual: list) -> float:
    e_set = {normalize(t) for t in expected if isinstance(t, str)} - {""}
    a_set = {normalize(t) for t in actual if isinstance(t, str)} - {""}
    union = e_set | a_set
    return len(e_set & a_set) / len(union) if union else 1.0


def score_item(expected: dict, actual: dict | None) -> dict:
    """Compare the model's extraction of one post (`actual`) with the gold one (`expected`).

    `actual is None` (the model did not return the post) gives `{"missing": True}`. If either
    side is `skip`, only `skip_ok` is set, the rest is None. A metric with an empty
    denominator is None.
    """
    if actual is None:
        return {"missing": True}
    skip_ok = bool(expected.get("skip")) == bool(actual.get("skip"))
    result: dict[str, Any] = dict.fromkeys(_ITEM_KEYS)
    result["skip_ok"] = skip_ok
    if expected.get("skip") or actual.get("skip"):
        return result

    e_claims = [c for c in expected.get("claims") or [] if isinstance(c, dict)]
    a_claims = [c for c in actual.get("claims") or [] if isinstance(c, dict)]
    pairs = _match_claims(e_claims, a_claims)
    result["claims_precision"] = _ratio(len(pairs), len(a_claims))
    result["claims_recall"] = _ratio(len(pairs), len(e_claims))
    result["kind_share"] = _ratio(sum(e.get("kind") == a.get("kind") for e, a in pairs), len(pairs))

    result["forecasts_expected"] = sum(c.get("kind") == FORECAST_KIND for c in e_claims)
    result["forecasts_actual"] = sum(c.get("kind") == FORECAST_KIND for c in a_claims)
    forecast_pairs = [
        (e, a)
        for e, a in pairs
        if e.get("kind") == FORECAST_KIND and a.get("kind") == FORECAST_KIND
    ]
    result["deadline_share"] = _ratio(
        sum(_deadline(e) == _deadline(a) for e, a in forecast_pairs), len(forecast_pairs)
    )

    e_numbers = [n for n in expected.get("numbers") or [] if isinstance(n, dict)]
    a_numbers = [n for n in actual.get("numbers") or [] if isinstance(n, dict)]
    number_pairs = _count_number_pairs(e_numbers, a_numbers)
    result["numbers_precision"] = _ratio(number_pairs, len(a_numbers))
    result["numbers_recall"] = _ratio(number_pairs, len(e_numbers))

    result["topics_jaccard"] = _topics_jaccard(
        expected.get("topics") or [], actual.get("topics") or []
    )
    return result


def score_set(pairs: Sequence[dict]) -> dict:
    """Aggregate `score_item` results of a gold set.

    `items` — all results, `missing` — posts the model did not return, `skip_accuracy` and the
    averages — over the posts where the metric is not None (None if there are none),
    `forecasts_expected`/`forecasts_actual` — sums.
    """
    present = [p for p in pairs if not p.get("missing")]
    result: dict[str, Any] = {"items": len(pairs), "missing": len(pairs) - len(present)}
    for key in _AVERAGED_KEYS:
        values = [p[key] for p in present if p.get(key) is not None]
        name = "skip_accuracy" if key == "skip_ok" else key
        result[name] = sum(values) / len(values) if values else None
    for key in _SUMMED_KEYS:
        result[key] = sum(p[key] for p in present if p.get(key) is not None)
    return result


# --- storage and run ---

GOLD_PURPOSE = "extraction_trial"
_SERVICE_KEYS = ("quote_ok", "warnings", "reused_from")
_LIST_KEYS = ("claims", "events", "numbers")


def _clean_copy(data: dict, post_id: int) -> dict:
    """Copy of an extraction without the service keys (`quote_ok`, `warnings`, `reused_from`)."""
    result = copy.deepcopy(data)
    for key in _SERVICE_KEYS:
        result.pop(key, None)
    for key in _LIST_KEYS:
        for element in result.get(key) or []:
            if isinstance(element, dict):
                for service_key in _SERVICE_KEYS:
                    element.pop(service_key, None)
    result["post_id"] = post_id
    return result


def add_from_extraction(session: Session, post_id: int) -> tuple[GoldItem, bool]:
    """Gold item of a post as a copy of its current extraction: `(item, created)`.

    Already there: `(item, False)`, nothing changes. No current extraction: `LookupError`.
    """
    item = session.scalar(select(GoldItem).where(GoldItem.post_id == post_id))
    if item is not None:
        return item, False
    extraction = session.scalar(
        select(Extraction).where(Extraction.post_id == post_id, Extraction.is_current)
    )
    if extraction is None:
        raise LookupError("У поста нет текущего извлечения.")
    item = GoldItem(post_id=post_id, data=_clean_copy(extraction.data, post_id))
    session.add(item)
    session.flush()
    return item, True


def update_item(session: Session, item_id: int, raw_json: str, note: str | None) -> GoldItem:
    """Replace the gold extraction by hand-edited JSON; `ValueError` (Russian) if it is bad.

    Nothing is changed on an error. A missing item is a `LookupError`.
    """
    item = session.get(GoldItem, item_id)
    if item is None:
        raise LookupError("Эталон не найден.")
    try:
        raw = json.loads(raw_json)
    except ValueError as exc:
        raise ValueError(f"Неверный JSON: {exc}") from exc
    # ExtractionSchemaError is a ValueError
    data, _warnings = validate_extraction(raw, item.post_id, topic_codes(load_topics(session)))
    item.data = _clean_copy(data, item.post_id)
    item.note = (note or "").strip() or None
    session.flush()
    return item


def delete_item(session: Session, item_id: int) -> None:
    """Remove a gold item (the post and its extractions stay). A missing item is a `LookupError`."""
    item = session.get(GoldItem, item_id)
    if item is None:
        raise LookupError("Эталон не найден.")
    session.delete(item)
    session.flush()


def _batches(posts: Sequence[Post]) -> list[list[Post]]:
    """Batches of up to `BATCH_SIZE` posts of one channel."""
    by_channel: dict[int, list[Post]] = {}
    for post in posts:
        by_channel.setdefault(post.channel_id, []).append(post)
    return [
        group[start : start + BATCH_SIZE]
        for group in by_channel.values()
        for start in range(0, len(group), BATCH_SIZE)
    ]


def run_gold(session: Session, prompt: Any, llm: Callable[..., LLMResult]) -> GoldRun:
    """Extract all gold posts with `prompt` (batches, no metrics), score them, save a `GoldRun`.

    The LLM is called before anything is added to the session (the gateway commits it). A batch
    the model answered unusably twice (`ExtractionFailed`) or the API rejected down to one post,
    and posts the model did not return, count as `missing`. Gateway errors (budget, peak hours,
    ...) propagate and no `GoldRun` is written. Empty gold set: `ValueError("Эталон пуст")`,
    no call.
    """
    gold = list(session.scalars(select(GoldItem).order_by(GoldItem.id)))
    if not gold:
        raise ValueError("Эталон пуст")
    posts = list(
        session.scalars(
            select(Post)
            .where(Post.id.in_([g.post_id for g in gold]))
            .order_by(Post.channel_id, Post.date, Post.id)
        )
    )

    seen: list[LLMResult] = []  # gateway results: the model name and id of the run

    def tracked(call_session: Session, **kwargs: Any) -> LLMResult:
        result = llm(call_session, **kwargs)
        seen.append(result)
        return result

    actual: dict[int, dict] = {}
    cost = 0.0

    def call(part: list[Post]) -> ExtractionBatch | ExtractionFailed:
        try:
            return extract_posts(
                session, part, "daily", GOLD_PURPOSE, prompt=prompt, llm=tracked, metrics_block=""
            )
        except ExtractionFailed as exc:
            return exc

    def on_result(part: list[Post], result: ExtractionBatch | ExtractionFailed) -> None:
        nonlocal cost
        if isinstance(result, ExtractionFailed):
            return  # the posts of the part stay missing
        cost += result.cost_usd
        actual.update({item.post_id: item.data for item in result.items})

    def on_reject(post: Post, reason: str) -> None:
        return  # the API refused this post alone: it stays missing

    for part in _batches(posts):
        split_on_reject(part, call, on_result, on_reject)

    if seen:
        model, model_id = seen[-1].model, seen[-1].model_id
    else:  # no answer at all: take the model the caller asked for
        model_id = getattr(llm, "keywords", {}).get("model_id")  # `trial_llm` gives a partial
        model = resolve_model(session, GOLD_PURPOSE, model_id).model_name
    scores = score_set([score_item(g.data, actual.get(g.post_id)) for g in gold])
    run = GoldRun(
        prompt_id=prompt.id,
        model_id=model_id,
        model=model,
        items=len(gold),
        scores=scores,
        cost_usd=cost,
    )
    session.add(run)
    session.flush()
    return run
