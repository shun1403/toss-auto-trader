import json
import math
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "forecast"))

import forecast_job as fj  # noqa: E402

from toss_trader.insights.forecast_input import build_forecast_input, next_trading_days, write_forecast_input  # noqa: E402
from toss_trader.insights.market_job import DailyBar, FlowDay  # noqa: E402
from toss_trader.ledger import Ledger  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
TODAY = date(2026, 11, 3)  # 화요일
NOW = datetime(2026, 11, 3, 14, 40, tzinfo=KST)


def weekdays_back(n, end=TODAY - timedelta(days=1)):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


def series(n, start=100.0, step=0.001):
    days = weekdays_back(n)
    return [DailyBar(d, Decimal(str(round(start * math.exp(step * i + 0.01 * math.sin(i)), 4)))) for i, d in enumerate(days)]


def make_input(**kw):
    etf = kw.pop("etf", series(300))
    args = dict(
        today=TODAY, symbol="496080", etf=etf, proxy=series(300, 300), kospi=series(300, 4000),
        flows=[FlowDay(b.date, 1000 + i) for i, b in enumerate(series(300))],
        event_dates={date(2026, 11, 5)}, holidays=set(), horizon=5, generated_at=NOW,
    )
    args.update(kw)
    return build_forecast_input(**args)


# ---------------------------------------------------------------- 입력 구성 (트레이더 쪽)


def test_next_trading_days_skips_weekends_and_holidays():
    assert next_trading_days(date(2026, 11, 6), 3, holidays={date(2026, 11, 10)}) == [
        date(2026, 11, 9), date(2026, 11, 11), date(2026, 11, 12)]


def test_input_shape_and_alignment():
    inp = make_input()
    n = len(inp["target"]["values"])
    assert n == 280  # 300 종가 → 299 수익률, 그중 vol20(20개 수익률 필요)이 있는 280개
    assert all(len(v) == n for v in inp["past_covariates"].values())
    assert set(inp["past_covariates"]) == {"kospi_logret", "proxy_logret", "flow_net", "vol20"}
    assert len(inp["known_covariates"]["event"]) == n + 5
    assert inp["future_dates"] == ["2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"]
    assert inp["known_covariates"]["event"][n + 2] == 1  # 11-05 이벤트
    assert inp["known_covariates"]["weekday"][n] == 1  # 화요일
    assert inp["last_close"] == str(series(300)[-1].close)
    assert inp["input_hash"] and inp["date"] == "2026-11-03"


def test_input_excludes_today_bar_and_caps_history():
    etf = series(1200) + [DailyBar(TODAY, Decimal("1"))]
    inp = make_input(etf=etf, proxy=series(1200, 300), kospi=series(1200, 4000),
                     flows=[FlowDay(b.date, 1) for b in series(1200)])
    assert len(inp["target"]["values"]) == 1000
    assert inp["target"]["dates"][-1] < "2026-11-03"


def test_missing_covariates_forward_filled_up_to_3_days_then_truncated():
    flows = [FlowDay(b.date, 1) for b in series(300)]
    del flows[-3:-1]  # 최근 2일 결측 → 앞 값으로 채움
    inp = make_input(flows=flows)
    assert len(inp["target"]["values"]) == 280
    flows = [FlowDay(b.date, 1) for b in series(300)]
    del flows[100:105]  # 5일 연속 결측 → 그 이후 구간만 사용
    inp = make_input(flows=flows)
    assert len(inp["target"]["values"]) == 299 - 104  # 마지막 결측일 다음부터
    assert inp["notes"]


def test_too_short_history_raises():
    with pytest.raises(ValueError):
        make_input(etf=series(40))


# ---------------------------------------------------------------- 예측 워커 (별도 가상환경, 표준 라이브러리만)


class FakePredictor:
    model_size = "fake"
    weights_hash = "deadbeef"

    def __init__(self, mu=0.001, sigma=0.01, delay=0.0, fail=False):
        self.mu, self.sigma, self.delay, self.fail = mu, sigma, delay, fail

    def predict(self, inp, horizon, quantiles):
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("model exploded")
        z = [fj.normal_ppf(q) for q in quantiles]
        return [[self.mu + self.sigma * zi for zi in z] for _ in range(horizon)]


def test_quantile_levels():
    assert len(fj.QUANTILES) == 21
    assert fj.QUANTILES[0] == 0.01 and fj.QUANTILES[-1] == 0.99 and 0.5 in fj.QUANTILES


def test_aggregate_cumulative_matches_normal_sum():
    z = [fj.normal_ppf(q) for q in fj.QUANTILES]
    daily = [[0.001 + 0.01 * zi for zi in z] for _ in range(5)]
    cum = fj.aggregate_cumulative(daily, fj.QUANTILES, samples=40_000, seed=1)
    med = cum[fj.QUANTILES.index(0.5)]
    q10 = cum[fj.QUANTILES.index(0.1)]
    assert med == pytest.approx(0.005, abs=0.001)
    assert q10 == pytest.approx(0.005 - 1.2816 * 0.01 * math.sqrt(5), abs=0.002)
    assert cum == sorted(cum)


def _prepare(tmp_path):
    ledger = Ledger.open(tmp_path / "trader.sqlite3")
    ledger.close()
    inp = make_input()
    path = write_forecast_input(tmp_path / "insights", inp)
    return path, tmp_path / "trader.sqlite3"


def test_run_writes_db_and_json(tmp_path):
    inp_path, db = _prepare(tmp_path)
    code = fj.run(inp_path, db, tmp_path / "insights", FakePredictor(), timeout_sec=10, now=NOW)
    assert code == 0
    out = json.loads((tmp_path / "insights" / "forecast-20261103.json").read_text(encoding="utf-8"))
    assert out["status"] == "OK" and out["horizon"] == 5 and out["model_size"] == "fake"
    assert len(out["quantiles"]) == 21 and len(out["price_quantiles"]) == 21
    last = float(out["last_close"])
    med_ret = out["quantiles"][fj.QUANTILES.index(0.5)]
    assert out["price_quantiles"][fj.QUANTILES.index(0.5)] == pytest.approx(last * math.exp(med_ret), rel=1e-6)
    assert out["input_hash"] == json.loads(inp_path.read_text(encoding="utf-8"))["input_hash"]
    assert out["inference_ms"] >= 0
    row = sqlite3.connect(db).execute(
        "SELECT status, model_size, weights_hash, horizon, input_hash FROM forecasts").fetchone()
    assert row[:4] == ("OK", "fake", "deadbeef", 5)


def test_failure_records_and_nonzero_exit(tmp_path):
    inp_path, db = _prepare(tmp_path)
    code = fj.run(inp_path, db, tmp_path / "insights", FakePredictor(fail=True), timeout_sec=10, now=NOW)
    assert code != 0
    out = json.loads((tmp_path / "insights" / "forecast-20261103.json").read_text(encoding="utf-8"))
    assert out["status"] == "FAILED" and "model exploded" in out["error"]
    row = sqlite3.connect(db).execute("SELECT status, error FROM forecasts").fetchone()
    assert row[0] == "FAILED"


def test_timeout_records_failure(tmp_path):
    inp_path, db = _prepare(tmp_path)
    code = fj.run(inp_path, db, tmp_path / "insights", FakePredictor(delay=1.0), timeout_sec=0.1, now=NOW)
    assert code != 0
    out = json.loads((tmp_path / "insights" / "forecast-20261103.json").read_text(encoding="utf-8"))
    assert out["status"] == "FAILED" and "timeout" in out["error"].lower()


def test_stale_or_missing_input_fails(tmp_path):
    inp_path, db = _prepare(tmp_path)
    code = fj.run(inp_path, db, tmp_path / "insights", FakePredictor(), timeout_sec=10,
                  now=NOW + timedelta(days=1))
    assert code != 0  # 입력 날짜가 오늘이 아님
    code = fj.run(tmp_path / "nope.json", db, tmp_path / "insights", FakePredictor(), timeout_sec=10, now=NOW)
    assert code != 0


def test_bad_predictor_output_shape_fails(tmp_path):
    class Bad(FakePredictor):
        def predict(self, inp, horizon, quantiles):
            return [[0.0] * 3]

    inp_path, db = _prepare(tmp_path)
    assert fj.run(inp_path, db, tmp_path / "insights", Bad(), timeout_sec=10, now=NOW) != 0


def test_forecast_job_does_not_import_trader_or_torch():
    src = (ROOT / "forecast" / "forecast_job.py").read_text(encoding="utf-8")
    top = src.split("class TimestralPredictor")[0]
    assert "toss_trader" not in src
    assert "import torch" not in top and "import numpy" not in top
