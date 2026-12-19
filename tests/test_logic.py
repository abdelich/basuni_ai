import pytest

from src.roles.elder.logic import (
    check_returned_decision,
    guess_case_type,
    is_emoji_only,
    looks_like_petition,
    rejection_reason_problem,
)


@pytest.mark.parametrize("reason", [
    "Инициатива нарушает принципы равенства участников",
    "Это дискриминация, по ст. 3 отклоняю",
    "Предложение неконструктивно",
    "нет",
    "Просто не нравится эта идея",  # без статьи
])
def test_rejection_refused(reason):
    assert rejection_reason_problem(reason) is not None


@pytest.mark.parametrize("reason", [
    "Дубликат дела №4 с той же сутью",
    "У заявителя нет ПМЖ, ст. 19 требует ПМЖ",
    "Нарушение процедуры: по ст. 12 ч. 2 законопроект подаётся с пунктами",
])
def test_rejection_allowed(reason):
    assert rejection_reason_problem(reason) is None


def test_returned_decision_rules():
    assert check_returned_decision("send_to_council", 0) is None
    assert check_returned_decision("return_to_court", 0) is None
    assert check_returned_decision("return_to_court", 1) is not None  # только один раз
    assert check_returned_decision("confirm_process", 1) is None
    assert check_returned_decision("referendum_approved", 0) is not None


def test_petition_hints():
    assert looks_like_petition("Предлагаю законопроект о создании роли Наблюдатель")
    assert not looks_like_petition("Какие законопроекты сейчас в суде?")
    assert guess_case_type("хочу референдум о смене герба") == "referendum_request"
    assert guess_case_type("законопроект о налогах") == "bill"
    assert guess_case_type("прошу снять роль у участника") == "civil_initiative"


def test_emoji_only():
    assert is_emoji_only(":pepe:")
    assert is_emoji_only("<:kek:123456>")
    assert is_emoji_only("👍")
    assert not is_emoji_only("ок 👍")
