import pytest

from core.extraction.quotes import (
    MIN_QUOTE_LENGTH,
    annotate_quotes,
    normalize,
    numbers_in,
    quote_found,
)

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


def test_fuzzy_quote_with_added_negation_not_found():
    assert not quote_found("ЦБ не снизит ставку", "ЦБ снизит ставку")
    assert not quote_found(
        "ЦБ не снизит ставку на следующей неделе", "ЦБ снизит ставку на следующей неделе"
    )


def test_fuzzy_quote_with_dropped_negation_not_found():
    assert not quote_found("ЦБ снизит ставку", "ЦБ не снизит ставку")
    assert not quote_found(
        "ЦБ снизит ставку на следующей неделе", "ЦБ не снизит ставку на следующей неделе"
    )


def test_fuzzy_quote_with_english_negation_not_found():
    text = "The bank is cutting the rate next week"
    assert not quote_found("The bank isn't cutting the rate next week", text)
    assert not quote_found(
        "The bank won't cut the rate next week", "The bank will cut the rate next week"
    )
    assert not quote_found("The bank is not cutting the rate next week", text)
    assert not quote_found("The bank isn’t cutting the rate next week", text)
    assert not quote_found(text, "The bank isn't cutting the rate next week")


def test_fuzzy_quote_with_changed_number_not_found():
    assert not quote_found("рост на 5% за год", "рост на 6% за год")
    assert not quote_found("рост на 5% за год", "рост на 56% за год")
    assert not quote_found("рост ВВП составил 2,5% за год", "рост ВВП составил 3,5% за год")


def test_fuzzy_quote_with_typo_and_same_negation_and_number_found():
    text = "ЦБ не снизит ставку выше 16,5% в этом квартале"
    assert quote_found("ЦБ не снизет ставку выше 16,5% в этом квартале", text)
    assert quote_found("The bank isn't cutting the ratte", "The bank isn't cutting the rate")


def test_fuzzy_quote_with_typo_without_negations_found():
    assert quote_found(
        "ЦБ снизит ставку на слудующей неделе", "ЦБ снизит ставку на следующей неделе"
    )


def test_exact_substring_with_negation_found():
    assert quote_found("ЦБ не снизит ставку", "Сегодня ЦБ не снизит ставку, заявил глава")
    assert quote_found("рост на 5%", "Сегодня рост на 5% за год")


def test_negation_as_part_of_word_is_not_negation():
    # "небо", "нитка", "бездна" contain "не", "ни", "без" but are not negations
    assert quote_found(
        "над городом большое небо с нитками облаков", "над городом большое небо с нитками облако"
    )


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


def test_numbers_in_formats():
    assert numbers_in("инфляция 16,5%") == [16.5]
    assert numbers_in("курс 16.5") == [16.5]
    assert numbers_in("1 200 000 рублей") == [1200000.0]
    assert numbers_in("1 200 000") == [1200000.0]
    assert numbers_in("1 200") == [1200.0]
    assert numbers_in("падение на -3,5% и −2") == [-3.5, -2.0]
    assert numbers_in("2 млрд долларов") == [2.0]
    assert numbers_in("") == []
    assert numbers_in(None) == []
    assert numbers_in("без чисел") == []


def test_numbers_in_no_trailing_spaces_glue():
    assert numbers_in("в 2024 году 16,5% роста") == [2024.0, 16.5]
    assert numbers_in("с 5 по 10 марта") == [5.0, 10.0]
    assert numbers_in("2020-2024") == [2020.0, 2024.0]
    assert numbers_in("цена 100 \n 200") == [100.0, 200.0]
    assert numbers_in("5 10") == [510.0]  # accepted behaviour


def _number_item(quote, value):
    return {"numbers": [{"metric": "m", "value": value, "quote": quote}]}


def test_annotate_number_decimal_comma_ok():
    item = _number_item("инфляция составила 16,5%", 16.5)
    assert annotate_quotes(item, "Годовая инфляция составила 16,5% в сентябре.") == 1.0
    assert item["numbers"][0]["quote_ok"] is True


def test_annotate_number_thousands_ok():
    item = _number_item("1 200 000 человек", 1200000)
    annotate_quotes(item, "Пострадали 1 200 000 человек по оценке ООН.")
    assert item["numbers"][0]["quote_ok"] is True


def test_annotate_number_found_quote_without_value_not_ok():
    item = _number_item("ослабнет до 100 за доллар", 95.0)
    # the quote is found, but the stated value is not in it: not ok, not in the share numerator
    assert annotate_quotes(item, TEXT) == 0.0
    assert item["numbers"][0]["quote_ok"] is False


def test_annotate_number_value_null_search_only():
    item = _number_item("ослабнет до 100 за доллар", None)
    annotate_quotes(item, TEXT)
    assert item["numbers"][0]["quote_ok"] is True
    item = _number_item("рубль укрепится до 50 за доллар по мнению экспертов", None)
    assert annotate_quotes(item, TEXT) == 0.0
    assert item["numbers"][0]["quote_ok"] is False


def test_annotate_number_quote_not_found_not_ok_even_with_value():
    item = _number_item("совсем другая фраза про 100 штук", 100.0)
    assert annotate_quotes(item, TEXT) == 0.0
    assert item["numbers"][0]["quote_ok"] is False


def test_annotate_number_claims_unaffected_by_value():
    item = {"claims": [{"id": "c1", "kind": "fact", "value": 1, "quote": "ввёл новые санкции"}]}
    annotate_quotes(item, TEXT)
    assert item["claims"][0]["quote_ok"] is True


def test_annotate_number_bad_value_type_not_ok():
    item = _number_item("ослабнет до 100 за доллар", "сто")
    annotate_quotes(item, TEXT)
    assert item["numbers"][0]["quote_ok"] is False
