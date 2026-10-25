import json
import math
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.evidence_review import forward_return, render, review  # noqa: E402
from toss_trader.ledger import Ledger  # noqa: E402

LEVELS = [0.01] + [round(0.05 * i, 2) for i in range(1, 20)] + [0.99]


def seed(tmp_path):
    lg = Ledger.open(tmp_path / "db.sqlite3")
    days = [date(2026, 11, 2) + timedelta(days=i) for i in range(20)]
    days = [d for d in days if d.weekday() < 5]
    for i, d in enumerate(days):  # 종가 100, 101, 102 ... (D 스냅샷 = 전일 종가)
        lg.conn.execute("INSERT INTO market_snapshots(date, raw_json) VALUES (?,?)",
                        (d.isoformat(), json.dumps({"etf_last_close": str(100 + i)})))
    return lg, days


def test_forward_return(tmp_path):
    lg, days = seed(tmp_path)
    from scripts.evidence_review import _closes

    closes = _closes(lg)
    # 스냅샷 D의 etf_last_close는 D 직전 거래일 종가 → closes는 (종가 날짜, 종가) 목록
    r = forward_return(closes, days[3])
    base = dict(closes)[days[2]]
    fifth = [c for d, c in closes if d >= days[3]][4]
    assert r == pytest.approx(fifth / base - 1)
    assert forward_return(closes, days[-1]) is None


def test_review_news_veto_and_coverage(tmp_path):
    lg, days = seed(tmp_path)
    for d in (days[2], days[4]):
        lg.conn.execute("INSERT INTO evidence_dossiers(decided_at, strategy_version, symbol, decision, layers_json, "
                        "reason_codes) VALUES (?,?,?,?,?,?)",
                        (f"{d}T15:00:00+09:00", "1.0.0", "496080", "HOLD", "{}", json.dumps(["V1_NEWS_HIGH"])))
    wide = [math.log1p(-0.5 + lv) for lv in LEVELS]     # 넓은 구간 → 적중
    narrow = [math.log1p(-0.2 + 0.01 * lv) for lv in LEVELS]  # 음수 좁은 구간 → 이탈
    for d, q in ((days[2], wide), (days[3], wide), (days[4], narrow)):
        lg.conn.execute("INSERT INTO forecasts(run_at, status, quantiles_json) VALUES (?,?,?)",
                        (f"{d}T14:40:00+09:00", "OK", json.dumps(q)))
    res = review(lg, days[0])
    assert res["news_veto_days"] == 2 and res["news_veto_avg_5d_return"] > 0
    assert res["forecast_samples"] == 3 and res["forecast_coverage"] == pytest.approx(2 / 3)
    text = render(res, days[0])
    assert "V1 뉴스 거부권" in text and "66.7%" in text and "미충족" in text
