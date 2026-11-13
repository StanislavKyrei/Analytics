import pytest

from core.extraction.quotes import MIN_QUOTE_LENGTH, annotate_quotes, normalize, quote_found

TEXT = (
    "Минфин США ввёл новые санкции против трёх банков — решение вступит в силу 1 ноября. "
    "«Мы ожидаем, что рубль ослабнет до 100 за доллар», — заявил аналитик."
)


def test_normalize_case_yo_spaces():
    assert normalize("  Ввёл   НОВЫЕ\n\tсанкции ") == "ввел новые санкции"


def test_normalize_quotes_unified():
    for variant in ["«а»", '"а"', "„а“", "”а”", "'а'", "‘а’"]:
        assert normalize(variant) == '"а"'


def test_normalize_dashes_unified():
    for dash in ["-", "–", "—", "−", "‑"]:
        assert normalize(f"а {dash} б") == "а - б"


def test_normalize_empty():
    assert normalize("") == ""
    assert normalize(None) == ""


def test_found_exact_and_case():
    assert quote_found("новые санкции против трёх банков", TEXT)
    assert quote_found("НОВЫЕ САНКЦИИ ПРОТИВ ТРЁХ БАНКОВ", TEXT)


def test_found_yo_vs_ye():
    assert quote_found("ввел новые санкции против трех банков", TEXT)


def test_found_quotes_dashes_spaces():
    assert quote_found('"Мы ожидаем,   что рубль ослабнет до 100 за доллар"', TEXT)
    assert quote_found("„Мы ожидаем, что рубль ослабнет до 100 за доллар“", TEXT)
    assert quote_found("трёх банков - решение вступит в силу 1 ноября", TEXT)
    assert quote_found("трёх банков — решение вступит в силу 1 ноября", TEXT)


def test_found_with_small_typo():
    assert quote_found("решение вступит в силу 1 ноября", TEXT.replace("вступит", "вступет"))


def test_distorted_quote_not_found():
    assert not quote_found("Минфин России отменил все санкции против Китая", TEXT)
    assert not quote_found("рубль укрепится до 50 за доллар по мнению экспертов", TEXT)


def test_empty_quote_or_text_not_found():
    assert not quote_found("", TEXT)
    assert not quote_found("   ", TEXT)
    assert not quote_found(None, TEXT)
    assert not quote_found("санкции", "")


def _item():
    return {
        "post_id": 1,
        "claims": [
            {"id": "c1", "kind": "fact", "quote": "ввёл новые санкции против трёх банков"},
            {"id": "c2", "kind": "forecast", "quote": "рубль укрепится до 50 за доллар"},
            {"id": "c3", "kind": "forecast", "quote": ""},
        ],
        "events": [{"who": "Минфин США", "quote": "решение вступит в силу 1 ноября"}],
        "numbers": [{"metric": "курс", "value": 100.0, "quote": "ослабнет до 100 за доллар"}],
    }


def test_annotate_marks_and_share():
    item = _item()
    share = annotate_quotes(item, TEXT)
    assert [c["quote_ok"] for c in item["claims"]] == [True, False, False]
    assert item["events"][0]["quote_ok"] is True
    assert item["numbers"][0]["quote_ok"] is True
    # 3 of 4 quotes found; the claim without a quote is not counted
    assert share == pytest.approx(0.75)


def test_annotate_short_claim_quote_not_ok():
    item = {"claims": [{"id": "c1", "kind": "fact", "quote": "в"}]}
    assert annotate_quotes(item, TEXT) == 0.0
    assert item["claims"][0]["quote_ok"] is False


def test_annotate_short_event_quote_not_ok():
    item = {"events": [{"who": "Минфин", "quote": "санкции"}]}
    assert annotate_quotes(item, TEXT) == 0.0
    assert item["events"][0]["quote_ok"] is False


def test_annotate_quote_of_min_length_ok():
    quote = "новые санкции"[:MIN_QUOTE_LENGTH]
    assert len(normalize(quote)) == MIN_QUOTE_LENGTH
    item = {
        "claims": [{"id": "c1", "kind": "fact", "quote": quote}],
        "events": [{"who": "x", "quote": quote}],
    }
    assert annotate_quotes(item, TEXT) == 1.0
    assert item["claims"][0]["quote_ok"] is True
    assert item["events"][0]["quote_ok"] is True


def test_annotate_quote_just_below_min_length_not_ok():
    quote = "новые санкции"[: MIN_QUOTE_LENGTH - 1]
    item = {"claims": [{"id": "c1", "kind": "fact", "quote": quote}]}
    annotate_quotes(item, TEXT)
    assert item["claims"][0]["quote_ok"] is False


def test_annotate_length_counted_after_normalize():
    # spaces collapse: 13 raw chars, 11 normalized
    item = {"claims": [{"id": "c1", "kind": "fact", "quote": "новые   санкц"}]}
    annotate_quotes(item, TEXT)
    assert len(normalize("новые   санкц")) == 11
    assert item["claims"][0]["quote_ok"] is False


def test_annotate_short_number_quote_ok():
    item = {"numbers": [{"metric": "ставка", "value": 2.0, "quote": "2%"}]}
    assert annotate_quotes(item, "Инфляция составила 2% в годовом выражении.") == 1.0
    assert item["numbers"][0]["quote_ok"] is True


def test_annotate_all_found():
    item = _item()
    item["claims"] = item["claims"][:1]
    assert annotate_quotes(item, TEXT) == 1.0


def test_annotate_none_found():
    item = {"claims": [{"id": "c1", "kind": "fact", "quote": "совсем другой текст про погоду"}]}
    assert annotate_quotes(item, TEXT) == 0.0
    assert item["claims"][0]["quote_ok"] is False


def test_annotate_no_quotes_returns_none():
    item = {"claims": [{"id": "c1", "kind": "fact", "quote": ""}], "events": [], "numbers": []}
    assert annotate_quotes(item, TEXT) is None
    assert item["claims"][0]["quote_ok"] is False


def test_annotate_empty_and_missing_lists():
    assert annotate_quotes({"post_id": 1}, TEXT) is None
    assert annotate_quotes({"claims": None}, TEXT) is None


def test_annotate_works_with_schema_dump():
    from core.extraction.schema import PostExtraction

    parsed = PostExtraction.model_validate(
        {
            "post_id": 1,
            "claims": [
                {
                    "id": "c1",
                    "kind": "forecast",
                    "text": "t",
                    "quote": "рубль ослабнет до 100 за доллар",
                    "confidence": 4,
                }
            ],
        }
    )
    dumped = parsed.model_dump(mode="json")
    assert annotate_quotes(dumped, TEXT) == 1.0
    assert dumped["claims"][0]["quote_ok"] is True
