"""SQLite 일일 백업 (계획서 11.3). 평일 16:00 작업 스케줄러에서 실행. 14일치 보관.

    uv run python scripts/backup.py [--extra-dir D:\\backup\\toss-trader]
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from toss_trader.config import load_config

KEEP = 14


def backup(db: Path, out_dir: Path, now: datetime, keep: int = KEEP) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"trader-{now:%Y%m%d-%H%M}.sqlite3"
    src = sqlite3.connect(db)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)  # WAL 중에도 일관된 사본
    finally:
        dst.close()
        src.close()
    for old in sorted(out_dir.glob("trader-*.sqlite3"))[:-keep]:
        old.unlink()
    return target


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    p.add_argument("--extra-dir", default=None, help="외장 디스크·클라우드 드라이브 사본 위치")
    args = p.parse_args()
    paths = load_config(args.config_dir).app.paths
    path = backup(paths.db_path, paths.state_dir / "backup", datetime.now())
    if args.extra_dir:
        extra = Path(args.extra_dir)
        extra.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, extra / path.name)
        for old in sorted(extra.glob("trader-*.sqlite3"))[:-KEEP]:
            old.unlink()
    print(f"백업: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
