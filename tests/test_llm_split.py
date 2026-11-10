import pytest

from core.llm_gateway import BudgetExceeded, LLMError, LLMRejected, split_on_reject


def run_split(items, call):
    results: list[tuple[list, object]] = []
    rejected: list[tuple[object, str]] = []
    split_on_reject(
        items,
        call,
        lambda part, res: results.append((part, res)),
        lambda item, message: rejected.append((item, message)),
    )
    return results, rejected


def make_call(bad, calls):
    def call(items):
        calls.append(list(items))
        if bad in items:
            raise LLMRejected(f"отказ {bad}")
        return f"ok{len(items)}"

    return call


def test_success_without_split():
    calls: list = []
    results, rejected = run_split([1, 2, 3], make_call(None, calls))
    assert calls == [[1, 2, 3]]
    assert results == [([1, 2, 3], "ok3")]
    assert rejected == []


def test_empty_list_makes_no_call():
    calls: list = []
    results, rejected = run_split([], make_call(None, calls))
    assert calls == [] and results == [] and rejected == []


def test_single_item_rejected():
    calls: list = []
    results, rejected = run_split([7], make_call(7, calls))
    assert results == []
    assert rejected == [(7, "отказ 7")]


def test_one_bad_item_of_eight():
    calls: list = []
    results, rejected = run_split(list(range(1, 9)), make_call(5, calls))
    assert rejected == [(5, "отказ 5")]
    assert sorted(i for part, _ in results for i in part) == [1, 2, 3, 4, 6, 7, 8]
    assert len(calls) <= 7


def test_other_error_propagates_after_first_half_is_saved():
    def call(items):
        if len(items) == 8:
            raise LLMRejected("слишком длинно")
        if 7 in items:
            raise BudgetExceeded("budget")
        return "ok"

    results: list = []
    with pytest.raises(BudgetExceeded):
        split_on_reject(
            list(range(1, 9)),
            call,
            lambda part, res: results.append(part),
            lambda item, message: pytest.fail("nothing must be rejected"),
        )
    assert results == [[1, 2, 3, 4]]


def test_non_rejected_llm_error_is_not_split():
    calls: list = []

    def call(items):
        calls.append(items)
        raise LLMError("network")

    with pytest.raises(LLMError):
        split_on_reject([1, 2, 3, 4], call, lambda *a: None, lambda *a: None)
    assert len(calls) == 1
