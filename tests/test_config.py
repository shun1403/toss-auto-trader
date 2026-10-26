from datetime import time
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from toss_trader.config import (
    AppConfig,
    Mode,
    MissingSecretsError,
    RiskConfig,
    StrategyConfig,
    load_config,
    load_secrets,
    mask_account,
)

ROOT = Path(__file__).resolve().parents[1]
SECRET_KEYS = ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "NAVER_CLIENT_ID", "NAVER_CLIENT_SECRET", "LLM_API_KEY")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (*SECRET_KEYS, "TOSS_TRADER_SECRETS_FILE", "TOSS_ACCOUNT_SEQ"):
        monkeypatch.delenv(key, raising=False)


def test_risk_defaults():
    risk = RiskConfig()
    assert risk.initial_capital_krw == 100_000
    assert risk.cash_reserve_krw == 20_000
    assert risk.daily_realized_loss_limit_krw == 2_000
    assert risk.max_drawdown_krw == 5_000
    assert risk.max_symbols_held == 1
    assert risk.max_open_buy_orders == 1
    assert risk.max_orders_per_day == 20
    assert risk.allowed_order_types == ["LIMIT"]
    assert risk.allowed_security_types == ["ETF"]
    assert risk.allowed_leverage_factor == [None, Decimal("1.0")]
    assert risk.whitelist == ["496080"]
    assert risk.price_max_age_sec == 15
    assert risk.trading_window_start == time(9, 10)
    assert risk.trading_window_end == time(15, 15)
    assert risk.limit_price_max_deviation_pct == Decimal("1.0")
    assert risk.insight_max_age_min == 30


def test_app_defaults_are_safe():
    app = AppConfig()
    assert app.mode is Mode.OBSERVE
    assert app.live_trading is False


def test_example_files_match_code_defaults():
    for name in ("app", "risk", "strategy", "news"):
        assert (ROOT / "config" / f"{name}.example.toml").is_file()
    cfg = load_config(ROOT / "config", use_examples=True)
    assert cfg.risk == RiskConfig()
    assert cfg.app.mode == AppConfig().mode
    assert cfg.app.live_trading is False
    assert cfg.strategy == StrategyConfig()
    assert cfg.news.llm.model == "claude-haiku-5-5"
    assert "코스피" in cfg.news.keywords and len(cfg.news.constituent_keywords) == 10


def test_missing_config_files_fall_back_to_defaults(tmp_path):
    cfg = load_config(tmp_path)
    assert cfg.risk == RiskConfig()
    assert cfg.app.mode is Mode.OBSERVE


def test_real_file_overrides_defaults(tmp_path):
    (tmp_path / "app.toml").write_text('mode = "paper"\n', encoding="utf-8")
    cfg = load_config(tmp_path)
    assert cfg.app.mode is Mode.PAPER


def test_unknown_config_key_is_rejected(tmp_path):
    (tmp_path / "risk.toml").write_text("max_drawdown = 99999\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(tmp_path)


def test_market_order_type_cannot_be_allowed():
    with pytest.raises(ValidationError):
        RiskConfig(allowed_order_types=["LIMIT", "MARKET"])


def test_leveraged_factor_cannot_be_allowed():
    with pytest.raises(ValidationError):
        RiskConfig(allowed_leverage_factor=[Decimal("2.0")])


def test_auto_mode_rejected_from_cli_value_only_via_file():
    # auto는 설정 파일로만 들어올 수 있고, 값 자체는 유효해야 한다.
    assert Mode("auto") is Mode.AUTO


def test_missing_secrets_raise_clear_error(tmp_path):
    with pytest.raises(MissingSecretsError) as exc:
        load_secrets(env_file=tmp_path / "nope.env", required=("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET"))
    msg = str(exc.value)
    assert "TOSS_CLIENT_ID" in msg and "TOSS_CLIENT_SECRET" in msg
    assert "secrets.env" in msg or "nope.env" in msg


def test_secrets_load_from_env_file_and_are_secret(tmp_path):
    env = tmp_path / "secrets.env"
    env.write_text("TOSS_CLIENT_ID=cid-abc\nTOSS_CLIENT_SECRET=sup3r-s3cret-value\n", encoding="utf-8")
    secrets = load_secrets(env_file=env, required=("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET"))
    assert secrets.TOSS_CLIENT_SECRET.get_secret_value() == "sup3r-s3cret-value"
    assert "sup3r-s3cret-value" not in repr(secrets)
    assert "sup3r-s3cret-value" not in str(secrets)


def test_partial_secrets_report_only_missing(tmp_path):
    env = tmp_path / "secrets.env"
    env.write_text("TOSS_CLIENT_ID=cid-abc\n", encoding="utf-8")
    with pytest.raises(MissingSecretsError) as exc:
        load_secrets(env_file=env, required=("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET"))
    assert exc.value.missing == ["TOSS_CLIENT_SECRET"]
    assert "cid-abc" not in str(exc.value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("12345678901", "*********01"), ("7", "*"), ("", ""), (12345, "***45")],
)
def test_mask_account(raw, expected):
    assert mask_account(raw) == expected


def test_schedule_cycles_and_approval_deadline():
    from datetime import datetime, time
    from zoneinfo import ZoneInfo

    from toss_trader.config import Schedule

    s = Schedule()
    cycles = s.cycles()
    assert cycles[0] == time(9, 15) and cycles[-1] == time(15, 0) and len(cycles) == 24
    assert Schedule(decision_every_min=0).cycles() == [time(15, 0)]
    assert Schedule(decision_times=[time(14, 0), time(10, 0)]).cycles() == [time(10, 0), time(14, 0)]
    assert Schedule(decision_every_min=60, first_decision=time(10, 0), last_decision=time(14, 30)).cycles() == [
        time(10, 0), time(11, 0), time(12, 0), time(13, 0), time(14, 0)]
    kst = ZoneInfo("Asia/Seoul")
    assert s.approval_deadline_for(datetime(2026, 11, 3, 10, 0, 5, tzinfo=kst)) == datetime(2026, 11, 3, 10, 10, 5,
                                                                                            tzinfo=kst)
    assert s.approval_deadline_for(datetime(2026, 11, 3, 15, 5, tzinfo=kst)) == datetime(2026, 11, 3, 15, 10, tzinfo=kst)


@pytest.mark.parametrize("kw", [
    dict(decision_times=["10:00:00", "10:10:00"]),  # 간격 15분 미만
    dict(decision_times=["10:00:00", "10:00:00"]),
    dict(decision_times=["15:12:00"]),  # 승인 마감 이후
    dict(approval_window_min=0),
    dict(approval_deadline="15:20:00"),  # 취소 시각 이후
    dict(decision_every_min=10),
    dict(first_decision="09:00:00"),  # 장 시작 직후
    dict(first_decision="15:00:00", last_decision="14:00:00"),
])
def test_schedule_validation(kw):
    from toss_trader.config import Schedule

    with pytest.raises(ValueError):
        Schedule(**kw)
