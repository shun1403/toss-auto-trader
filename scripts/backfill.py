"""백테스트용 과거 데이터 수집 (Task 10-1). 운영 PC(관리자)에서 실행: `.venv\\Scripts\\python.exe scripts\\backfill.py`

토스 API에서 일봉(ETF·KODEX 200·KOSPI·SPY·QQQ, 해외 비교용 TIGER 미국S&P500·TIGER 미국나스닥100)과
KOSPI 투자자별 매매대금을 페이징 수집해 data/*.csv로 저장한다.

    --only 360750,133690   해당 종목만 받아 기존 폴더에 추가(지수·수급은 건너뜀)
    --minutes 496080       1분봉을 받을 수 있는 만큼 받아 data/496080_1m.csv로 저장(단타 백테스트용)
    --minutes SPY,QQQ,NVDA,TSLA   미국 종목은 달러 소수점·거래량 그대로 data/<티커>_1m.csv로 저장(미장 단타 백테스트용)
    --minutes us-universe         거래 몰린 종목 백테스트용 미국 주식 약 30개를 한 번에
    --minutes kr-etf-universe     토스 섹터별 ETF 중 국내 주식형 거래대금 상위 40개를 골라(data/kr_etf_universe.csv) 한 번에
"""

from __future__ import annotations

import argparse
import asyncio
import csv
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from toss_trader.backtest import Bar, save_bars_csv
from toss_trader.config import load_config, load_secrets
from toss_trader.insights.market_job import FLOW_PAGE, fetch_flows
from toss_trader.intraday import KST, MinuteBar, save_minutes_csv
from toss_trader.us_intraday import save_us_minutes
from toss_trader.logsetup import configure_logging, get_logger
from toss_trader.runtime import open_runtime

log = get_logger("backfill")
STOCKS = ["496080", "495050", "069500", "SPY", "QQQ", "360750", "133690"]
MAX_PAGES = 60  # 200개 × 60 = 약 12,000 거래일 상한


async def fetch_all_bars(fetch_page) -> list[Bar]:
    out: dict[date, Bar] = {}
    before = None
    for _ in range(MAX_PAGES):
        page = await fetch_page(before)
        for c in page.candles:
            d = c.time.date() if isinstance(c.time, datetime) else c.time
            out[d] = Bar(d, Decimal(c.open), Decimal(c.high), Decimal(c.low), Decimal(c.close))
        if not page.next_before or not page.candles or page.next_before == before:
            break
        before = page.next_before
    return sorted(out.values(), key=lambda b: b.date)


MAX_MINUTE_PAGES = 3000  # 200개 × 3000 = 60만 봉(약 4년). 서버가 더 주지 않으면 그 전에 멈춘다


async def fetch_minute_bars(fetch_page) -> list[MinuteBar]:
    out: dict[datetime, MinuteBar] = {}
    before = None
    for _ in range(MAX_MINUTE_PAGES):
        page = await fetch_page(before)
        for c in page.candles:
            if not isinstance(c.time, datetime):
                continue
            at = c.time.astimezone(KST)
            out[at] = MinuteBar(at, int(c.open), int(c.high), int(c.low), int(c.close), int(c.volume or 0))
        if not page.next_before or not page.candles or page.next_before == before:
            break
        before = page.next_before
    return sorted(out.values(), key=lambda b: b.at)


async def fetch_us_minutes(fetch_page) -> list[tuple]:
    """미국 종목 1분봉: 달러 소수점을 그대로 두고 거래량도 저장한다(원화 정수로 자르지 않음)."""
    out: dict[datetime, tuple] = {}
    before = None
    for _ in range(MAX_MINUTE_PAGES):
        page = await fetch_page(before)
        for c in page.candles:
            if isinstance(c.time, datetime):
                out[c.time] = (c.time, Decimal(c.open), Decimal(c.high), Decimal(c.low), Decimal(c.close),
                               Decimal(c.volume) if c.volume is not None else Decimal(0))
        if not page.next_before or not page.candles or page.next_before == before:
            break
        before = page.next_before
    return [out[k] for k in sorted(out)]


async def fetch_all_flows(client: Any, symbol: str = "KOSPI") -> list[tuple[date, int]]:
    flows = await fetch_flows(
        lambda u: client.get_market_investor_trading(symbol, interval="1d", count=FLOW_PAGE, until=u),
        MAX_PAGES * FLOW_PAGE)
    return [(f.date, f.net_krw) for f in flows]


async def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    p.add_argument("--out", default="data")
    p.add_argument("--only", default=None, help="쉼표로 구분한 종목만 받기(지수·수급 생략)")
    p.add_argument("--minutes", default=None, help="1분봉을 받을 종목(쉼표 구분). 이것만 받고 끝낸다")
    args = p.parse_args()
    configure_logging(json_output=False)
    config = load_config(args.config_dir)
    secrets = load_secrets()
    out = Path(args.out)
    async with open_runtime(config, secrets) as rt:
        c = rt.client
        if args.minutes:
            syms = [s.strip() for s in args.minutes.split(",") if s.strip()]
            if syms == ["us-universe"]:  # 거래 몰린 종목 백테스트용 미국 주식 목록
                from toss_trader.stocks_in_play import US_UNIVERSE

                syms = list(US_UNIVERSE)
            elif syms == ["kr-etf-universe"]:  # 국내 ETF 여러 개 오가는 단타 백테스트용
                from toss_trader.kr_etf_rotation import build_universe, save_universe

                uni = await build_universe(c)
                save_universe(out / "kr_etf_universe.csv", uni)
                print(f"국내 ETF 후보 {len(uni)}개: " + ", ".join(f"{n}({s})" for s, n in uni))
                syms = [s for s, _ in uni]
            for sym in syms:
                if not sym.isdigit():  # 미국 종목
                    try:
                        rows = await fetch_us_minutes(lambda b, s=sym: c.get_candles(s, "1m", before=b, adjusted=True))
                    except Exception as e:
                        print(f"{sym} 1분봉: 실패 ({type(e).__name__}: {e})")
                        continue
                    if not rows:
                        print(f"{sym} 1분봉: 데이터 없음")
                        continue
                    save_us_minutes(out / f"{sym}_1m.csv", rows)
                    print(f"{sym} 1분봉: {len(rows):,}개 ({rows[0][0]:%Y-%m-%d} ~ {rows[-1][0]:%Y-%m-%d})")
                    continue
                bars = await fetch_minute_bars(lambda b, s=sym: c.get_candles(s, "1m", before=b, adjusted=True))
                if not bars:
                    print(f"{sym} 1분봉: 데이터 없음")
                    continue
                save_minutes_csv(out / f"{sym}_1m.csv", bars)
                days = len({b.at.date() for b in bars})
                print(f"{sym} 1분봉: {len(bars):,}개, {days}거래일 ({bars[0].at:%Y-%m-%d} ~ {bars[-1].at:%Y-%m-%d})")
            return 0
        only = [s.strip() for s in args.only.split(",") if s.strip()] if args.only else None
        for sym in only or STOCKS:
            try:
                bars = await fetch_all_bars(lambda b, s=sym: c.get_candles(s, "1d", before=b, adjusted=True))
            except Exception as e:  # 한 종목 실패로 나머지를 버리지 않는다
                print(f"{sym}: 실패 ({type(e).__name__}: {e})")
                continue
            if not bars:
                print(f"{sym}: 데이터 없음")
                continue
            save_bars_csv(out / f"{sym}.csv", bars)
            print(f"{sym}: {len(bars)}일 ({bars[0].date} ~ {bars[-1].date})")
        if only:
            return 0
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
