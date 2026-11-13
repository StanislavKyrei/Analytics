import pytest

from core.extraction.prefilter import skip_reason

LONG = "Центробанк сохранил ключевую ставку на прежнем уровне и пообещал не спешить со смягчением."


def test_normal_post_not_skipped():
    assert skip_reason(LONG) is None


@pytest.mark.parametrize("text", ["", "   ", None, "Всем привет!", "Доброе утро, друзья"])
def test_short_post_without_digits_and_links(text):
    assert skip_reason(text) == "короткий пост без цифр и ссылок"


def test_short_post_with_digit_not_skipped():
    assert skip_reason("Нефть 85") is None


@pytest.mark.parametrize("text", ["Читайте: https://example.com", "Смотри t.me/chan", "www.ya.ru"])
def test_short_post_with_link_not_skipped(text):
    assert skip_reason(text) is None


def test_length_boundary():
    assert skip_reason("а" * 39) is not None
    assert skip_reason("а" * 40) is None


@pytest.mark.parametrize(
    "text",
    [
        LONG + " erid: 2VtzqwP",
        LONG + " ERID=2Vtzqw",
        LONG + "\nРеклама.\nООО Ромашка",
        LONG + " #реклама",
        LONG + " #РЕКЛАМА",
        "Партнёрский пост: " + LONG,
        "партнерский   пост " + LONG,
        LONG + " На правах рекламы",
        LONG + "\nРеклама\nООО Ромашка",
        "Реклама\n" + LONG,
        LONG + "\n#Реклама:\r\nООО Ромашка",
        LONG + "\n  реклама.  \n",
    ],
)
def test_ads_skipped_regardless_of_length_and_case(text):
    assert skip_reason(text) == "реклама"


@pytest.mark.parametrize(
    "text",
    [
        "Рынок рекламы упал на 5% по итогам квартала",
        "Реклама на ТВ запрещена с первого января: " + LONG,
        LONG + " Реклама в соцсетях выросла на 12% за год.",
        "Закон о рекламе принят. Реклама алкоголя под запретом.",
    ],
)
def test_word_advertising_inside_phrase_is_not_an_ad(text):
    assert skip_reason(text) is None


def test_erid_inside_word_is_not_an_ad():
    assert skip_reason(LONG + " Встреча с Sheridan прошла вчера.") is None
