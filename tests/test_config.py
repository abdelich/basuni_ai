from src.core.config import Config

from tests.fakes import make_config


def test_court_defaults_and_backcompat():
    cfg = Config({"roles": {"elder": {"court_deadline_hours": 3}}})
    s = cfg.court_settings()
    assert s.deadline_hours == 3  # старый ключ roles.elder.court_deadline_hours
    assert s.judges_required == 2
    assert s.deadline_minutes == 180

    cfg = Config({"court": {"deadline_hours": 16}, "roles": {"elder": {"court_deadline_hours": 3}}})
    assert cfg.court_settings().deadline_hours == 16  # новый ключ важнее

    assert Config({"court": {"deadline_hours": 0}}).court_settings().deadline_hours == 16  # 0 — некорректно


def test_role_config_falls_back_to_base_role():
    cfg = make_config()
    assert cfg.role_config("judge_2") == cfg.role_config("judge")
    assert cfg.channel_for_role("judge_3", "notify_court") == cfg.channels()["court_inbox"]


def test_model_override_per_role():
    cfg = make_config(roles={"judge": {"model": "big-model"}})
    assert cfg.model_for_role("judge_2") == "big-model"
    assert cfg.model_for_role("elder") == "test-model"


def test_channels_skip_zero_ids():
    cfg = Config({"channels": {"a": 5, "b": 0, "c": None}})
    assert cfg.channels() == {"a": 5}


def test_law_channel_ids_order():
    cfg = make_config()
    ch = cfg.channels()
    assert cfg.law_channel_ids() == [ch["law_base_precedents"], ch["law_judicial_precedents"]]


def test_council_settings():
    s = Config({"council": {"max_destructive_actions": 2, "protected_channel_ids": [7, "8", 0]}}).council_settings()
    assert s.max_destructive_actions == 2
    assert s.extra_protected_channel_ids == (7, 8)
    assert "administrator" in s.forbidden_role_permissions


def test_temperature_for_role():
    cfg = Config({"roles": {"elder": {"temperature": 0.5}, "judge": {"temperature": "bad"}, "council": {}}})
    assert cfg.temperature_for_role("elder") == 0.5
    assert cfg.temperature_for_role("judge") is None  # нечисловое значение игнорируется
    assert cfg.temperature_for_role("judge_2") is None
    assert cfg.temperature_for_role("council_1") is None  # не задано — модель берёт своё значение по умолчанию
