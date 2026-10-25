"""CLI 진입점: `uv run toss-trader <명령>` (계획서 10.1).

Task 2에서는 `check`만 제공한다. 나머지 명령은 Task 14에서 추가한다.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from toss_trader.config import MissingSecretsError, load_config, load_secrets

KST = ZoneInfo("Asia/Seoul")


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="toss-trader")
    p.add_argument("--config-dir", default="config")
    sub = p.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="API 연결과 화이트리스트 후보 점검")
    check.add_argument("--symbols", default=None, help="쉼표 구분 종목코드 (기본: 화이트리스트 + 예비 후보)")
    return p


async def _cmd_check(args: argparse.Namespace) -> int:
    from toss_trader.checks import DEFAULT_CANDIDATES, render_check, run_check
    from toss_trader.runtime import open_runtime

    config = load_config(args.config_dir)
    secrets = load_secrets(env_file=os.environ.get("TOSS_TRADER_SECRETS_FILE") or config.app.paths.secrets_file)
    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    else:
        symbols = list(dict.fromkeys([*config.risk.whitelist, *DEFAULT_CANDIDATES]))
    async with open_runtime(config, secrets) as rt:
        report = await run_check(
            rt.client,
            symbols,
            config.risk,
            today=datetime.now(KST).date(),
            preferred_account_seq=rt.client.account_seq,
        )
    print(render_check(report))
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    from toss_trader.logsetup import configure_logging

    args = _parser().parse_args(argv)
    configure_logging(json_output=False, level=logging.WARNING)
    try:
        if args.command == "check":
            return asyncio.run(_cmd_check(args))
    except MissingSecretsError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
