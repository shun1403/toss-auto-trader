import json
import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from toss_trader.config import StrategyConfig
from toss_trader.insights.market_job import (
    DailyBar,
    FlowDay,
    MarketInputs,
    compute_snapshot,
    moving_average,
    percentile,
    realized_vol,
    save_snapshot,
)
from toss_trader.insights.reader import InsightStatus, read_insight
from toss_trader.ledger import Ledger

KST = ZoneInfo("Asia/Seoul")
TODAY = date(2026, 11, 3)
NOW = datetime(2026, 11, 3, 14, 30, tzinfo=KST)
CFG = StrategyConfig()


def bars(closes, end=TODAY - timedelta(days=1)):
    n = len(closes)
    return [DailyBar(end - timedelta(days=n - 1 - i), Decimal(str(c))) for i, c in enumerate(closes)]


def flows(values, end=TODAY - timedelta(days=1)):
    n = len(values)
    return [FlowDay(end - timedelta(days=n - 1 - i), v) for i, v in enumerate(values)]


def base_inputs(**kw):
    rising = [100 + i * 0.1 for i in range(260)]
    calming = [100 * math.exp(0.02 * (1 - i / 300) * math.sin(i)) for i in range(260)]  # 변동성 감소
    d = dict(
        today=TODAY,
        etf=bars(calming),
        kospi=bars(rising),
        flows=flows(list(range(260))),  # 순매수 증가 → 최근 5일 합이 최대
        spy=bars([500, 502]),
        usdkrw_history=[(TODAY - timedelta(days=6 - i), Decimal("1380")) for i in range(6)],
        usdkrw_now=Decimal("1385"),
    )
    d.update(kw)
    return MarketInputs(**d)


def test_moving_average_and_percentile():
    assert moving_average([Decimal(x) for x in [1, 2, 3, 4]], 2) == Decimal("3.5")
    assert moving_average([Decimal(1)], 2) is None
    assert percentile([1, 2, 3, 4, 5], 10) == pytest.approx(1.4)
    assert percentile([1, 2, 3, 4, 5], 90) == pytest.approx(4.6)
    assert percentile([], 10) is None


def test_realized_vol():
    closes = [Decimal(100 * math.exp(0.01 * (i % 2))) for i in range(21)]
    # 로그수익률이 +0.01, −0.01로 번갈아 20개 → 표본표준편차 0.01·√(20/19)
    assert realized_vol(closes, 20) == pytest.approx(0.01 * math.sqrt(20 / 19) * math.sqrt(252))
    assert realized_vol(closes[:5], 20) is None


def test_baseline_snapshot_passes_all_active():
    snap = compute_snapshot(base_inputs(), CFG, generated_at=NOW)
    items = snap.items
    assert items["kospi_regime"].passed is True
    assert items["flow"].passed is True
    assert items["overseas"].passed is True
    assert items["fx"].status == "shadow"
    assert items["volatility"].passed is True
    assert all(i.data_time is not None for i in items.values())
    assert snap.etf_ma20 is not None and snap.etf_ma60 is not None


def test_kospi_regime_boundary():
    closes = [100] * 259 + [100]
    snap = compute_snapshot(base_inputs(kospi=bars(closes)), CFG, generated_at=NOW)
    assert snap.items["kospi_regime"].passed is False  # 같으면 통과 아님 (>)
    snap = compute_snapshot(base_inputs(kospi=bars([100] * 259 + [100.5])), CFG, generated_at=NOW)
    assert snap.items["kospi_regime"].passed is True


def test_flow_uses_only_d_minus_1():
    hist = [1000 + (i % 7) * 10 for i in range(260)]
    good = compute_snapshot(base_inputs(flows=flows(hist)), CFG, generated_at=NOW)
    # 오늘 날짜(장중, 미확정) 행에 극단값이 들어와도 결과가 바뀌지 않아야 한다
    leaked = flows(hist) + [FlowDay(TODAY, -10**12)]
    snap = compute_snapshot(base_inputs(flows=leaked), CFG, generated_at=NOW)
    assert snap.items["flow"].value == good.items["flow"].value
    assert snap.items["flow"].passed == good.items["flow"].passed


def test_flow_below_p10_fails():
    hist = [1000] * 250 + [-5000] * 5
    snap = compute_snapshot(base_inputs(flows=flows(hist)), CFG, generated_at=NOW)
    assert snap.items["flow"].value == -25000
    assert snap.items["flow"].passed is False


def test_etf_and_kospi_exclude_today_bar():
    closes = [100] * 260
    leaked = bars(closes) + [DailyBar(TODAY, Decimal("1"))]
    snap = compute_snapshot(base_inputs(kospi=leaked, etf=leaked), CFG, generated_at=NOW)
    assert snap.items["kospi_regime"].value == Decimal("100")
    assert snap.etf_ma20 == Decimal("100")


@pytest.mark.parametrize(("prev", "last", "passed"), [(500, 490, False), (500, 489.9, False), (500, 490.05, True), (500, 510, True)])
def test_overseas_boundary(prev, last, passed):
    snap = compute_snapshot(base_inputs(spy=bars([prev, last])), CFG, generated_at=NOW)
    assert snap.items["overseas"].passed is passed


def test_fx_needs_history_and_threshold():
    snap = compute_snapshot(base_inputs(usdkrw_history=[]), CFG, generated_at=NOW)
    assert snap.items["fx"].passed is None
    hist = [(TODAY - timedelta(days=5 - i), Decimal("1000")) for i in range(5)]
    snap = compute_snapshot(base_inputs(usdkrw_history=hist, usdkrw_now=Decimal("1015")), CFG, generated_at=NOW)
    assert snap.items["fx"].passed is False  # +1.5%는 미만 아님
    snap = compute_snapshot(base_inputs(usdkrw_history=hist, usdkrw_now=Decimal("1014.9")), CFG, generated_at=NOW)
    assert snap.items["fx"].passed is True


def test_volatility_top_decile_fails():
    calm = [100 * math.exp(0.004 * (1 - i / 300) * math.sin(i)) for i in range(240)]
    wild = [calm[-1] * math.exp(0.05 * (1 if i % 2 else -1)) for i in range(21)]
    snap = compute_snapshot(base_inputs(etf=bars(calm + wild)), CFG, generated_at=NOW)
    assert snap.items["volatility"].passed is False
    snap = compute_snapshot(base_inputs(etf=bars(calm)), CFG, generated_at=NOW)
    assert snap.items["volatility"].passed is True


def test_missing_data_gives_none_not_pass():
    snap = compute_snapshot(base_inputs(kospi=bars([100] * 10), flows=[], spy=bars([500])), CFG, generated_at=NOW)
    assert snap.items["kospi_regime"].passed is None
    assert snap.items["flow"].passed is None
    assert snap.items["overseas"].passed is None


def test_save_and_read_snapshot(tmp_path):
    ledger = Ledger.open(tmp_path / "db.sqlite3")
    snap = compute_snapshot(base_inputs(), CFG, generated_at=NOW)
    path = save_snapshot(snap, ledger, tmp_path / "insights")
    assert path.name == "market-20261103.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["date"] == "2026-11-03"
    assert data["items"]["overseas"]["threshold"] == "-2.0"
    assert data["input_hash"]
    row = ledger.conn.execute("SELECT date, spy_ret FROM market_snapshots").fetchone()
    assert row[0] == "2026-11-03"
    save_snapshot(snap, ledger, tmp_path / "insights")  # 재실행 시 덮어쓰기
    assert ledger.conn.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0] == 1

    ok = read_insight(tmp_path / "insights", "market", TODAY, now=NOW + timedelta(minutes=29), max_age_min=30)
    assert ok.status is InsightStatus.OK and ok.data["date"] == "2026-11-03"
    stale = read_insight(tmp_path / "insights", "market", TODAY, now=NOW + timedelta(minutes=31), max_age_min=30)
    assert stale.status is InsightStatus.STALE
    missing = read_insight(tmp_path / "insights", "market", TODAY + timedelta(days=1), now=NOW, max_age_min=30)
    assert missing.status is InsightStatus.MISSING


def test_reader_rejects_corrupt_or_future_files(tmp_path):
    d = tmp_path / "insights"
    d.mkdir()
    (d / "market-20261103.json").write_text("{bad", encoding="utf-8")
    assert read_insight(d, "market", TODAY, now=NOW, max_age_min=30).status is InsightStatus.INVALID
    (d / "market-20261103.json").write_text(
        json.dumps({"generated_at": (NOW + timedelta(minutes=10)).isoformat(), "date": "2026-11-03"}),
        encoding="utf-8",
    )
    assert read_insight(d, "market", TODAY, now=NOW, max_age_min=30).status is InsightStatus.INVALID


async def test_fetch_inputs_pages_candles_and_parses_flows(tmp_path):
    from toss_trader.insights.market_job import fetch_inputs
    from toss_trader.models import Candle, CandlePage, ExchangeRate

    def page_for(n_total, before):
        # 최신순 200개씩, nextBefore는 인덱스 문자열
        end = int(before) if before else n_total
        start = max(0, end - 200)
        candles = [Candle(time=date(2025, 1, 1) + timedelta(days=i), open=1, high=1, low=1, close=100 + i)
                   for i in range(start, end)]
        return CandlePage(candles=candles, nextBefore=str(start) if start > 0 else None)

    class FakeClient:
        calls = 0

        async def get_candles(self, symbol, interval, before=None):
            FakeClient.calls += 1
            return page_for(400, before)

        async def get_market_indicator_candles(self, symbol, interval, before=None):
            return page_for(400, before)

        flow_calls: list = []

        async def get_market_investor_trading(self, symbol, **kw):
            # 스펙 형식: 최신순 records, count 최대 100, nextUntil로 과거 페이지
            self.flow_calls.append(kw)
            assert kw["count"] <= 100
            if kw.get("until") is None:
                return {"nextUntil": "2026-10-29", "records": [
                    {"date": "2026-10-31", "foreigner": {"buyAmount": "5", "sellAmount": "0"}, "institution": None},
                    {"date": "2026-10-30", "foreigner": {"buyAmount": "1500", "sellAmount": "500"},
                     "institution": {"buyAmount": "100", "sellAmount": "400"}}]}
            return {"nextUntil": None, "records": [
                {"date": "2026-10-29", "foreigner": {"buyAmount": "10", "sellAmount": "0"},
                 "institution": {"buyAmount": "0", "sellAmount": "20"}}]}

        async def get_exchange_rate(self):
            return ExchangeRate(rate="1385.5")

    ledger = Ledger.open(tmp_path / "db.sqlite3")
    client = FakeClient()
    inp = await fetch_inputs(client, ledger, TODAY, "496080", CFG)
    assert len(inp.etf) == 280 and inp.etf[-1].close == Decimal(499)
    assert len(inp.spy) == 5
    # 값이 빠진 행은 버리고, 순매수 = (외국인 매수-매도) + (기관 매수-매도)
    assert inp.flows == [FlowDay(date(2026, 10, 29), -10), FlowDay(date(2026, 10, 30), 700)]
    assert [c.get("until") for c in client.flow_calls] == [None, "2026-10-29"]
    assert inp.usdkrw_now == Decimal("1385.5")


async def test_prepare_forecast_input_writes_file(tmp_path):
    from toss_trader.config import AppConfig, Config, PathsConfig
    from toss_trader.insights.market_job import prepare_forecast_input
    from toss_trader.models import Candle, CandlePage

    days = [d for d in (date(2025, 1, 1) + timedelta(days=i) for i in range(700)) if d.weekday() < 5 and d < TODAY]

    class FakeClient:
        async def get_candles(self, symbol, interval, before=None):
            return CandlePage(candles=[Candle(time=d, open=1, high=1, low=1, close=100 + math.sin(i))
                                       for i, d in enumerate(days)])

        get_market_indicator_candles = get_candles

    (tmp_path / "events.toml").write_text(
        'updated = 2026-10-25\n[[event]]\ndate = 2026-11-05\ntype = "FOMC_RESULT"\nblock_new_buy = true\n',
        encoding="utf-8",
    )
    cfg = Config(app=AppConfig(paths=PathsConfig(base_dir=tmp_path)))
    inp = base_inputs(flows=[FlowDay(d, 1) for d in days])
    path = await prepare_forecast_input(FakeClient(), inp, cfg, tmp_path, TODAY)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert path.name == "forecast-input-20261103.json"
    assert data["future_dates"][2] == "2026-11-05"
    assert data["known_covariates"]["event"][-3] == 1


def test_snapshot_breakout_levels_use_prior_days_only():
    from datetime import date as _d, datetime as _dt, timedelta as _td
    from decimal import Decimal as D

    from toss_trader.config import StrategyConfig
    from toss_trader.insights.market_job import DailyBar, MarketInputs, compute_snapshot

    today = _d(2026, 11, 4)
    days = [today - _td(days=i) for i in range(30, 0, -1)]
    etf = [DailyBar(d, D(100 + i), D(110 + i), D(90 + i)) for i, d in enumerate(days)]
    etf.append(DailyBar(today, D(500), D(999), D(1)))  # 오늘(장중) 값은 쓰지 않는다
    snap = compute_snapshot(MarketInputs(today=today, etf=etf, kospi=[], flows=[], spy=[], usdkrw_history=[],
                                         usdkrw_now=None), StrategyConfig(), generated_at=_dt(2026, 11, 4, 9, 0))
    assert snap.etf_high_entry == D(110 + 29)  # 직전 20일 최고가 = 어제 고가
    assert snap.etf_low_exit == D(90 + 20)  # 직전 10일 최저가
    assert snap.to_json()["etf_high_entry"] == "139"
    no_hl = [DailyBar(b.date, b.close) for b in etf]
    snap2 = compute_snapshot(MarketInputs(today=today, etf=no_hl, kospi=[], flows=[], spy=[], usdkrw_history=[],
                                          usdkrw_now=None), StrategyConfig(), generated_at=_dt(2026, 11, 4, 9, 0))
    assert snap2.etf_high_entry is None
