import shutil
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.set_profile import apply_profile, set_keys  # noqa: E402

from toss_trader.config import load_config  # noqa: E402

OLD_STRATEGY = """# 옛 예시에서 복사한 파일 ([entry] 없음)
version = "1.0.0"

[trend]
ma_short = 20
ma_long = 60

[sizing]
max_position_pct = "70"
"""


@pytest.fixture
def cfg_dir(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    for f in ("risk", "strategy", "app", "news"):
        shutil.copy(ROOT / "config" / f"{f}.example.toml", d / f"{f}.example.toml")
    shutil.copy(ROOT / "config" / "risk.example.toml", d / "risk.toml")
    (d / "strategy.toml").write_text(OLD_STRATEGY, encoding="utf-8")
    return d


def test_aggressive_profile_and_back(cfg_dir):
    lines = apply_profile(cfg_dir, "aggressive")
    assert "공격형" in lines[0]
    c = load_config(cfg_dir)
    assert (c.strategy.version, c.strategy.entry.rule, c.strategy.entry.market_filter) == ("1.1.0a", "breakout", False)
    assert c.strategy.sizing.max_position_pct == Decimal("100")
    assert c.risk.max_drawdown_pct == Decimal("25") and c.risk.daily_realized_loss_limit_pct == Decimal("5")
    assert c.risk.drawdown_limit_krw(100_000) == 25_000
    text = (cfg_dir / "strategy.toml").read_text(encoding="utf-8")
    assert "# 옛 예시에서 복사한 파일" in text and "ma_long = 60" in text  # 나머지는 그대로

    apply_profile(cfg_dir, "default")
    c = load_config(cfg_dir)
    assert (c.strategy.version, c.strategy.entry.rule, c.strategy.entry.market_filter) == ("1.0.0", "trend", True)
    assert c.risk.max_drawdown_pct is None and c.risk.drawdown_limit_krw(100_000) == 5_000


def test_set_keys_replaces_inserts_and_comments():
    text = 'a = 1\n\n[s]\nx = 1\n\n[t]\ny = 2\n'
    out = set_keys(text, "s", {"x": "5", "z": "6"}, "tag")
    assert "x = 5  # tag" in out and out.index("z = 6") < out.index("[t]")
    out = set_keys(out, None, {"a": None, "b": '"q"'}, "tag")
    assert "# a = 1" in out and out.index('b = "q"') < out.index("[s]")
    out = set_keys(out, "new", {"k": "true"}, "tag")
    assert out.rstrip().endswith("k = true  # tag")


def test_invalid_result_is_rolled_back(cfg_dir):
    before = (cfg_dir / "risk.toml").read_text(encoding="utf-8")
    bad = {"risk.toml": {None: {"max_drawdown_pct": '"99"'}}}  # 50% 초과 → 설정 검증 실패
    with pytest.raises(ValueError):
        apply_profile(cfg_dir, "bad", changes=bad)
    assert (cfg_dir / "risk.toml").read_text(encoding="utf-8") == before


def test_hold_profile_and_current_detection(cfg_dir):
    from toss_trader.profiles import current_profile

    assert current_profile(cfg_dir) == "stable"
    apply_profile(cfg_dir, "hold")
    c = load_config(cfg_dir)
    assert (c.strategy.version, c.strategy.entry.rule) == ("1.2.0h", "hold")
    assert c.risk.drawdown_limit_krw(100_000) == 40_000
    assert current_profile(cfg_dir) == "hold"
    apply_profile(cfg_dir, "default")  # 별칭
    assert current_profile(cfg_dir) == "stable"
    with pytest.raises(KeyError):
        apply_profile(cfg_dir, "yolo")
