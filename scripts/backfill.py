"""백테스트용 과거 데이터 수집 (Task 10-1). 운영 PC에서 실행: `uv run python scripts/backfill.py`

토스 API에서 일봉(ETF·KODEX 200·KOSPI·SPY·QQQ)과 KOSPI 투자자별 매매대금을 페이징 수집해 data/*.csv로 저장한다.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from toss_trader.backtest import Bar, save_bars_csv
from toss_trader.config import load_config, load_secrets
from toss_trader.insights.market_job import parse_flow_rows
from toss_trader.logsetup import configure_logging, get_logger
from toss_trader.runtime import open_runtime

log = get_logger("backfill")
STOCKS = ["496080", "495050", "069500", "SPY", "QQQ"]
MAX_PAGES = 60  # 200개 × 60 = 약 12,000 거래일 상한


async def fetch_all_bars(fetch_page) -> list[Bar]:
    out: dict[date, Bar] = {}
    before = None
    for _ in range(MAX_PAGES):
        page = await fetch_page(before)
        for c in page.candles:
            d = c.time.date() if isinstance(c.time, datetime) else c.time
            out[d] = Bar(d, Decimal(c.open), Decimal(c.high), Decimal(c.low), Decimal(c.close))
        if not page.next_before or not page.candles:
            break
        before = page.next_before
    return sorted(out.values(), key=lambda b: b.date)


async def fetch_all_flows(client: Any, symbol: str = "KOSPI") -> list[tuple[date, int]]:
    rows: dict[date, int] = {}
    until: str | None = None
    for _ in range(MAX_PAGES):
        raw = await client.get_market_investor_trading(symbol, interval="1d", count=200, until=until)
        items = raw if isinstance(raw, list) else (raw or {}).get("items") or (raw or {}).get("data") or []
        parsed = parse_flow_rows(items)
        new = [f for f in parsed if f.date not in rows]
        if not new:
            break
        for f in new:
            rows[f.date] = f.net_krw
        until = (min(rows) - timedelta(days=1)).isoformat()
    return sorted(rows.items())


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    p.add_argument("--out", default="data")
    args = p.parse_args()
    configure_logging(json_output=False)
    config = load_config(args.config_dir)
    secrets = load_secrets()
    out = Path(args.out)
    async with open_runtime(config, secrets) as rt:
        c = rt.client
        for sym in STOCKS:
            bars = await fetch_all_bars(lambda b, s=sym: c.get_candles(s, "1d", before=b, adjusted=True))
            save_bars_csv(out / f"{sym}.csv", bars)
            print(f"{sym}: {len(bars)}일 ({bars[0].date if bars else '-'} ~ {bars[-1].date if bars else '-'})")
        kospi = await fetch_all_bars(lambda b: c.get_market_indicator_candles("KOSPI", "1d", before=b))
        save_bars_csv(out / "KOSPI.csv", kospi)
        print(f"KOSPI: {len(kospi)}일")
        flows = await fetch_all_flows(c)
        with (out / "flows_KOSPI.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["date", "net_krw"])
            w.writerows((d.isoformat(), v) for d, v in flows)
        print(f"KOSPI 수급: {len(flows)}일")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
