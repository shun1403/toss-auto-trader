"""설정 파일의 옛 기본값을 새 기본값으로 바꾼다. update.bat이 매번 부른다.

    uv run python scripts/migrate_config.py [--config-dir config] [--dry-run]

- 사용자가 직접 바꾼 값은 건드리지 않는다: 값이 '그 시절 기본값'과 정확히 같을 때만 바꾼다.
- 주석·줄 순서는 그대로 두고 해당 줄만 바꾼다(바꾼 이유를 줄 끝 주석으로 남김).
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

# (파일, 키, 옛 기본값, 새 기본값, 이유)
MIGRATIONS: list[tuple[str, str, str, str, str]] = [
    ("risk.toml", "max_orders_per_day", "6", "20", "장중 15분마다 판단하면서 기본값 6→20"),
]


def migrate(config_dir: Path, *, dry_run: bool = False) -> list[str]:
    changed: list[str] = []
    for fname, key, old, new, why in MIGRATIONS:
        path = config_dir / fname
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        pattern = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*){re.escape(old)}(\s*(#.*)?)$", re.MULTILINE)
        new_text, n = pattern.subn(lambda m: f"{m.group(1)}{new}  # 업데이트: {why}", text, count=1)
        if n:
            changed.append(f"{fname}: {key} = {old} → {new} ({why})")
            if not dry_run:
                path.write_text(new_text, encoding="utf-8")
    return changed


def upgrade_profile(config_dir: Path, *, dry_run: bool = False) -> list[str]:
    """옛 버전의 성향(예: 보유형 1.2.0h)을 쓰고 있으면 같은 성향의 새 정의로 다시 적용한다."""
    from toss_trader.profiles import UPGRADES, current_version, resolve

    old = current_version(config_dir)
    if old not in UPGRADES:
        return []
    prof = resolve(UPGRADES[old])
    if not dry_run:
        from toss_trader.profiles import apply_profile

        apply_profile(config_dir, prof.key)
    return [f"전략 성향 {prof.label} v{old} → v{prof.version}"]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    changed = migrate(Path(args.config_dir), dry_run=args.dry_run)
    changed += upgrade_profile(Path(args.config_dir), dry_run=args.dry_run)
    for line in changed:
        print(f"  바꿈: {line}")
    if not changed:
        print("  바꿀 설정 없음")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
