import pytest

from src.core.votes import extract_case_number, parse_vote


@pytest.mark.parametrize("text, expected", [
    ("за", "yes"),
    ("За.", "yes"),
    ("+", "yes"),
    ("против", "no"),
    ("-", "no"),
    ("Нет", "no"),
    ("одобряю", "yes"),
    ("не одобряю", "no"),
    ("не против", "yes"),
    ("голосую за", "yes"),
    ("я за", "yes"),
    ("дело №3 за", "yes"),
    ("Отклоняю, противоречит ст. 5", "no"),
    # не голос
    ("За последние дни суд ничего не решил", None),
    ("по-моему, всё сложно", None),
    ("за, но против пункта 2", None),
    ("статья 19 говорит о другом", None),
    ("", None),
])
def test_parse_vote(text, expected):
    assert parse_vote(text) == expected


def test_extract_case_number():
    assert extract_case_number("По делу №12: за") == 12
    assert extract_case_number("дело № 7") == 7
    assert extract_case_number("без номера") is None
