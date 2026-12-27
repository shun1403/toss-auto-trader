"""백테스트 실행 (Task 10). `uv run python scripts/backtest.py`

- data/*.csv(backfill.py 결과)를 읽고, 496080 상장 이전 구간은 KODEX 200(069500)을 가격 수준 환산해 이어 붙인다.
- 과거 이벤트 일정: config/events_history.toml(선택). 없으면 계산되는 동시 만기일만 반영.
- Timestral 롤링 예측: data/forecasts_rolling.csv(선택, forecast/rolling.py 결과).
- `--emit-forecast-inputs DIR`: 롤링 예측용 입력 JSON을 5거래일 간격으로 만든다(그 시점까지 데이터만).
- `--start auto|YYYY-MM-DD`: 평가 시작일. auto는 KOSPI·수급·SPY가 모두 갖춰지고 지표 기간이 지난 첫날.
- `--kr-momentum`: 국장 장중 모멘텀(첫 30분 → 마지막 30분). data/<코드>_1m.csv 필요, --kr-symbols
- `--kr-etf-rotation`: 국내 ETF 여러 개 오가는 단타(backfill.py --minutes kr-etf-universe 필요)
- `--stocks-in-play`: 거래 몰린 미국 주식 5분 시가 범위 돌파(backfill.py --minutes us-universe 필요)
- `--us-intraday`: 미장 단타 백테스트(SPY·QQQ·NVDA·TSLA 등, data/<티커>_1m.csv 필요). --us-symbols, --us-commission
- `--short-term`: 단기 매매 후보 비교(장중 5가지 + 하루씩 2가지, 숫자 고정). 1분봉과 일봉 둘 다 사용
- `--intraday`: 단타(시가 범위 돌파) 백테스트. data/496080_1m.csv(backfill.py --minutes 496080) 필요
- `--compare`: 매매 방식 비교(지금 전략 vs 평균 회귀 vs 돌파 매매 vs 그냥 보유). 잠금 파일은 건드리지 않음
- `--sweep`: 개발 구간에서만 설정 조합을 비교한다(검증 구간·잠금 파일은 건드리지 않음). `--grid FILE.json`으로 조합 지정
  예: {"exit.stop_loss_pct": ["3", "5"], "sizing.max_position_pct": ["50", "100"]}
- `--kelly-compare`: 기존 성향 3종과 하프 켈리 성향을 나란히 비교(개발 구간만, 잠금 파일은 건드리지 않음).
  `--kelly-multipliers 0.25,0.5,1.0`(켈리 배수), `--kelly-bands 10,20,30`(허용 폭 %). docs/KELLY_REBALANCE.md
"""

from __future__ import annotations

import argparse
import csv
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from toss_trader.backtest import (
    BacktestData,
    auto_start,
    build_us_proxy,
    load_bars_csv,
    splice_proxy,
    write_kelly_report,
    write_report,
    write_sweep_report,
)
from toss_trader.config import load_config
from toss_trader.insights.events import load_events
from toss_trader.insights.forecast_input import build_forecast_input
from toss_trader.insights.market_job import DailyBar, FlowDay

KST = ZoneInfo("Asia/Seoul")
US_ETF = "360750"  # TIGER 미국S&P500
US_FX_CARRIER = "133690"  # TIGER 미국나스닥100 (2010년 상장, 원화 가격에 환율이 들어 있음)


def _daily(bars):
    return [DailyBar(b.date, b.close) for b in bars]


def load_data(data_dir: Path, config_dir: Path) -> tuple[BacktestData, list[str]]:
    notes = []
    etf = load_bars_csv(data_dir / "496080.csv")
    proxy = load_bars_csv(data_dir / "069500.csv")
    bars, factor = splice_proxy(proxy, etf)
    notes.append(f"{etf[0].date} 이전은 KODEX 200(069500)을 ×{factor:.5f} 환산해 사용(대리 지표 구간)")
    with (data_dir / "flows_KOSPI.csv").open(encoding="utf-8") as f:
        flows = [FlowDay(date.fromisoformat(r["date"]), int(r["net_krw"])) for r in csv.DictReader(f)]
    events = None
    hist = config_dir / "events_history.toml"
    if hist.exists():
        events = load_events(hist)
        notes.append(f"과거 이벤트 일정: {len(events.events)}건")
    else:
        notes.append("과거 이벤트 일정 파일 없음: 동시 만기일만 반영")
    forecasts: dict[date, list[float]] = {}
    fc = data_dir / "forecasts_rolling.csv"
    if fc.exists():
        with fc.open(encoding="utf-8") as f:
            for r in csv.reader(f):
                if r and r[0] != "date":
                    forecasts[date.fromisoformat(r[0])] = [float(x) for x in r[1:]]
        notes.append(f"Timestral 롤링 예측: {len(forecasts)}개 시점")
    spy_bars = load_bars_csv(data_dir / "SPY.csv")
    data = BacktestData(
        bars=bars, kospi=_daily(load_bars_csv(data_dir / "KOSPI.csv")), flows=flows,
        spy=_daily(spy_bars), events=events, forecasts=forecasts,
    )
    us, us_notes = load_us_etf(data_dir, spy_bars, [b.date for b in bars])
    if us:
        data.others["us"] = us
    notes += us_notes
    return data, notes


def load_us_etf(data_dir: Path, spy: list, kr_dates: list[date]) -> tuple[list, list[str]]:
    """국내 상장 미국 S&P500 ETF(360750). 상장 전은 SPY × 환율(133690 ÷ QQQ로 추정)로 이어 붙인다."""
    path = data_dir / f"{US_ETF}.csv"
    if not path.exists():
        return [], [f"미국 ETF({US_ETF}) 데이터 없음 → 해외 비교 생략 (backfill.py --only {US_ETF},{US_FX_CARRIER})"]
    etf = load_bars_csv(path)
    qqq = load_bars_csv(data_dir / "QQQ.csv") if (data_dir / "QQQ.csv").exists() else None
    ndx = load_bars_csv(data_dir / f"{US_FX_CARRIER}.csv") if (data_dir / f"{US_FX_CARRIER}.csv").exists() else None
    proxy, with_fx = build_us_proxy(spy, qqq, ndx, [d for d in kr_dates if d < etf[0].date])
    if not proxy:
        return etf, [f"미국 ETF {etf[0].date}부터(대리 지표 없음)"]
    bars, factor = splice_proxy(proxy, etf)
    fx = (f"환율은 {US_FX_CARRIER}(미국나스닥100, 원화) ÷ QQQ로 추정" if with_fx
          else f"환율 데이터({US_FX_CARRIER}) 없음 → 환율 변화 미반영")
    return bars, [f"미국 ETF: {etf[0].date} 이전은 SPY(직전 미국 거래일) 환산, {fx}. 대리 지표 시작 {proxy[0].date}"]


def emit_forecast_inputs(data: BacktestData, out_dir: Path, step: int, warmup: int) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    for i in range(warmup, len(data.bars), step):
        t = data.bars[i].date
        payload = build_forecast_input(
            today=t, symbol=data.symbol, etf=_daily(data.bars[:i]), proxy=_daily(data.bars[:i]),
            kospi=[k for k in data.kospi if k.date < t], flows=[f for f in data.flows if f.date < t],
            event_dates=set(), holidays=set(), horizon=5,
            generated_at=datetime(t.year, t.month, t.day, 14, 40, tzinfo=KST),
        )
        (out_dir / f"forecast-input-{t.strftime('%Y%m%d')}.json").write_text(json.dumps(payload), encoding="utf-8")
        n += 1
    return n


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    p.add_argument("--data-dir", default="data")
    p.add_argument("--reports-dir", default="reports")
    p.add_argument("--commission", default="0.00015", help="주문 전 GET /commissions로 확인한 값")
    p.add_argument("--warmup", type=int, default=260)
    p.add_argument("--force", action="store_true", help="검증 구간 재평가(보고서에 기록됨)")
    p.add_argument("--emit-forecast-inputs", default=None)
    p.add_argument("--step", type=int, default=5)
    p.add_argument("--start", default=None, help="auto 또는 YYYY-MM-DD (기본: 데이터 처음부터)")
    p.add_argument("--sweep", action="store_true", help="개발 구간 파라미터 탐색(검증 구간 미사용)")
    p.add_argument("--compare", action="store_true", help="매매 방식 비교(추세·평균 회귀·돌파·보유)")
    p.add_argument("--intraday", action="store_true", help="단타(시가 범위 돌파) 백테스트 — 1분봉 필요")
    p.add_argument("--short-term", action="store_true", help="단기 매매 후보 비교 — 1분봉·일봉 필요")
    p.add_argument("--us-intraday", action="store_true", help="미장 단타 백테스트 — 미국 종목 1분봉 필요")
    p.add_argument("--kr-momentum", action="store_true", help="국장 장중 모멘텀 백테스트 — 1분봉 필요")
    p.add_argument("--stocks-in-play", action="store_true", help="거래 몰린 미국 주식 5분 돌파 — 거래량 포함 1분봉 필요")
    p.add_argument("--kr-etf-rotation", action="store_true", help="국내 ETF 여러 개 오가는 단타 — 거래량 포함 1분봉 필요")
    p.add_argument("--kr-symbols", default="496080,069500,229200,091160")
    p.add_argument("--us-symbols", default="SPY,QQQ,NVDA,TSLA")
    p.add_argument("--us-commission", default="0.001", help="미국 주식 수수료율(한 번에). GET /commissions로 확인한 값")
    p.add_argument("--us-slippage-bps", default="3", help="시장가 체결 불리분(bp, 사고팔 때마다)")
    p.add_argument("--grid", default=None, help="탐색 조합 JSON 파일")
    p.add_argument("--kelly-compare", action="store_true", help="기존 성향 3종 vs 하프 켈리(배수 × 허용 폭), 개발 구간만")
    p.add_argument("--kelly-multipliers", default="0.25,0.5,1.0", help="켈리 배수 목록(0 초과 1 이하)")
    p.add_argument("--kelly-bands", default="10,20,30", help="리밸런싱 허용 폭 목록(%%)")
    args = p.parse_args()
    config = load_config(args.config_dir)
    if args.kr_etf_rotation:
        from toss_trader.intraday import load_minutes_csv
        from toss_trader.kr_etf_rotation import load_universe, write_rotation_report

        upath = Path(args.data_dir) / "kr_etf_universe.csv"
        if not upath.exists():
            print(f"후보 목록 없음: {upath} → 먼저 backfill.py --out {args.data_dir} --minutes kr-etf-universe")
            return 1
        uni = load_universe(upath)
        bars = {s: load_minutes_csv(Path(args.data_dir) / f"{s}_1m.csv") for s, _ in uni
                if (Path(args.data_dir) / f"{s}_1m.csv").exists()}
        print(f"1분봉 있는 ETF {len(bars)}/{len(uni)}개")
        path = write_rotation_report(bars, dict(uni), config.risk, Path(args.reports_dir),
                                     commission_rate=Decimal(args.commission))
        print(f"국내 ETF 단타 보고서: {path}")
        return 0
    if args.stocks_in_play:
        from toss_trader.stocks_in_play import US_UNIVERSE, write_sip_report
        from toss_trader.us_intraday import load_us_minutes

        sip = {s: load_us_minutes(Path(args.data_dir) / f"{s}_1m.csv") for s in US_UNIVERSE
               if (Path(args.data_dir) / f"{s}_1m.csv").exists()}
        print(f"1분봉 있는 종목 {len(sip)}/{len(US_UNIVERSE)}개")
        slip = args.us_slippage_bps if args.us_slippage_bps != "3" else "5"  # 장 시작 직후라 기본 5bp
        path = write_sip_report(sip, Path(args.reports_dir), commission=float(args.us_commission),
                                slippage_bps=float(slip))
        print(f"거래 몰린 종목 보고서: {path}")
        return 0
    if args.kr_momentum:
        from toss_trader.intraday import load_minutes_csv
        from toss_trader.kr_momentum import write_kr_momentum_report

        data_kr = {}
        for sym in [s.strip() for s in args.kr_symbols.split(",") if s.strip()]:
            mp = Path(args.data_dir) / f"{sym}_1m.csv"
            if mp.exists():
                data_kr[sym] = load_minutes_csv(mp)
            else:
                print(f"{sym}: 1분봉 파일 없음 → backfill.py --out {args.data_dir} --minutes {sym}")
        if not data_kr:
            return 1
        path = write_kr_momentum_report(data_kr, config.risk, Path(args.reports_dir),
                                        commission_rate=Decimal(args.commission))
        print(f"장중 모멘텀 보고서: {path}")
        return 0
    if args.us_intraday:
        from toss_trader.us_intraday import load_us_minutes, write_us_intraday_report

        data_us = {}
        for sym in [s.strip() for s in args.us_symbols.split(",") if s.strip()]:
            mp = Path(args.data_dir) / f"{sym}_1m.csv"
            if mp.exists():
                data_us[sym] = load_us_minutes(mp)
            else:
                print(f"{sym}: 1분봉 파일 없음 → backfill.py --out {args.data_dir} --minutes {sym}")
        if not data_us:
            return 1
        path = write_us_intraday_report(data_us, Path(args.reports_dir), commission=float(args.us_commission),
                                        slippage_bps=float(args.us_slippage_bps))
        print(f"미장 단타 보고서: {path}")
        return 0
    if args.intraday:
        from toss_trader.intraday import load_minutes_csv, write_intraday_report

        symbol = config.risk.whitelist[0]
        mpath = Path(args.data_dir) / f"{symbol}_1m.csv"
        if not mpath.exists():
            print(f"1분봉 파일 없음: {mpath} → 먼저 backfill.py --out {args.data_dir} --minutes {symbol}")
            return 1
        path = write_intraday_report(load_minutes_csv(mpath), config.risk, Path(args.reports_dir),
                                     commission_rate=Decimal(args.commission), symbol=symbol)
        print(f"단타 보고서: {path}")
        return 0
    data, notes = load_data(Path(args.data_dir), Path(args.config_dir))
    if args.short_term:
        from toss_trader.intraday import load_minutes_csv
        from toss_trader.short_term import write_short_term_report

        mpath = Path(args.data_dir) / f"{data.symbol}_1m.csv"
        if not mpath.exists():
            print(f"1분봉 파일 없음: {mpath} → 먼저 backfill.py --out {args.data_dir} --minutes {data.symbol}")
            return 1
        start = auto_start(data, args.warmup) if args.start == "auto" else (
            date.fromisoformat(args.start) if args.start else None)
        path = write_short_term_report(load_minutes_csv(mpath), data.bars, config.risk, Path(args.reports_dir),
                                       commission_rate=Decimal(args.commission), symbol=data.symbol, daily_start=start)
        print(f"단기 매매 비교 보고서: {path}")
        return 0
    if args.emit_forecast_inputs:
        n = emit_forecast_inputs(data, Path(args.emit_forecast_inputs), args.step, args.warmup)
        print(f"롤링 예측 입력 {n}개 생성 → forecast/rolling.py로 예측")
        return 0
    start = None
    if args.start == "auto":
        start = auto_start(data, args.warmup)
        notes.append(f"평가 시작일 자동 선택: {start} (KOSPI·수급·SPY가 모두 있고 지표 기간 {args.warmup}거래일이 지난 첫날)")
    elif args.start:
        start = date.fromisoformat(args.start)
        notes.append(f"평가 시작일 지정: {start}")
    if args.compare:
        from toss_trader.strategy_compare import write_compare_report

        path = write_compare_report(data, config.strategy, config.risk, Path(args.reports_dir),
                                    commission_rate=Decimal(args.commission), warmup=args.warmup, start=start,
                                    notes=notes)
        print(f"비교 보고서: {path}")
        return 0
    if args.kelly_compare:
        path = write_kelly_report(
            data, config.strategy, config.risk, Path(args.reports_dir), commission_rate=Decimal(args.commission),
            warmup=args.warmup, start=start, notes=notes,
            multipliers=tuple(x.strip() for x in args.kelly_multipliers.split(",") if x.strip()),
            bands=tuple(x.strip() for x in args.kelly_bands.split(",") if x.strip()),
        )
        print(f"하프 켈리 비교 보고서: {path}")
        return 0
    if args.sweep:
        grid = json.loads(Path(args.grid).read_text(encoding="utf-8")) if args.grid else None
        path = write_sweep_report(data, config.strategy, config.risk, Path(args.reports_dir),
                                  commission_rate=Decimal(args.commission), warmup=args.warmup, start=start, grid=grid)
        print(f"탐색 보고서: {path}")
        return 0
    path = write_report(data, config.strategy, config.risk, Path(args.reports_dir),
                        commission_rate=Decimal(args.commission), warmup=args.warmup, notes=notes, force=args.force,
                        start=start)
    print(f"보고서: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
