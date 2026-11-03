import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.migrate_config import migrate  # noqa: E402

from toss_trader.config import load_config  # noqa: E402


def test_old_default_is_bumped_but_user_value_kept(tmp_path):
    (tmp_path / "risk.toml").write_text("initial_capital_krw = 90000\nmax_orders_per_day = 6\nwhitelist = [\"496080\"]\n",
                                        encoding="utf-8")
    assert migrate(tmp_path, dry_run=True) and "= 6" in (tmp_path / "risk.toml").read_text(encoding="utf-8")
    changed = migrate(tmp_path)
    assert changed == ["risk.toml: max_orders_per_day = 6 → 20 (장중 15분마다 판단하면서 기본값 6→20)"]
    assert load_config(tmp_path).risk.max_orders_per_day == 20
    assert load_config(tmp_path).risk.initial_capital_krw == 90000
    assert migrate(tmp_path) == []  # 두 번 돌려도 그대로

    (tmp_path / "risk.toml").write_text("max_orders_per_day = 8  # 내가 정함\n", encoding="utf-8")
    assert migrate(tmp_path) == []
    assert "8  # 내가 정함" in (tmp_path / "risk.toml").read_text(encoding="utf-8")


def test_missing_files_are_fine(tmp_path):
    assert migrate(tmp_path) == []
