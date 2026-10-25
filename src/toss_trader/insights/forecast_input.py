"""Timestral 예측 입력 구성 (계획서 6.6, Task 8-3). 트레이더 가상환경에서 실행한다.

예측 워커(`forecast/forecast_job.py`)는 별도 가상환경에서 돌기 때문에, 데이터 수집·정렬은 여기서 하고
`state/insights/forecast-input-YYYYMMDD.json`으로 넘긴다.

- 대상: ETF 일별 로그수익률(오늘 이전, 최대 1,000개)
- 과거 공변량: KOSPI 로그수익률, KODEX 200(대리 지표) 로그수익률, 외국인+기관 순매수, ETF 20일 실현변동성
- 미래 기지 공변량: 이벤트 일정 더미(FOMC·금통위·만기일), 요일 — 과거 구간과 예측 구간 모두
- 결측 규칙: 공변량은 최대 3거래일까지 직전 값으로 채운다. 그보다 긴 공백이 있으면 공백 이후 구간만 쓴다.
  대상 계열은 ETF 거래일 기준이라 결측이 없다. 남은 길이가 60 미만이면 실패.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from toss_trader.insights.market_job import DailyBar, FlowDay
from toss_trader.insights.reader import write_insight

MAX_HISTORY = 1000
MIN_HISTORY = 60
MAX_FFILL_DAYS = 3
VOL_WINDOW = 20


def next_trading_days(after: date, n: int, holidays: set[date]) -> list[date]:
    out, d = [], after
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in holidays:
            out.append(d)
    return out


def _logrets(bars: list[DailyBar], today: date) -> dict[date, float]:
    bs = sorted((b for b in bars if b.date < today), key=lambda b: b.date)
    return {bs[i].date: math.log(float(bs[i].close) / float(bs[i - 1].close)) for i in range(1, len(bs))}


def build_forecast_input(
    *,
    today: date,
    symbol: str,
    etf: list[DailyBar],
    proxy: list[DailyBar],
    kospi: list[DailyBar],
    flows: list[FlowDay],
    event_dates: set[date],
    holidays: set[date],
    horizon: int,
    generated_at: datetime,
    max_history: int = MAX_HISTORY,
) -> dict[str, Any]:
    etf_bars = sorted((b for b in etf if b.date < today), key=lambda b: b.date)
    target = _logrets(etf_bars, today)
    dates = sorted(target)
    rets = [target[d] for d in dates]
    vol: dict[date, float] = {}
    for i in range(VOL_WINDOW - 1, len(rets)):
        w = rets[i - VOL_WINDOW + 1 : i + 1]
        m = sum(w) / len(w)
        vol[dates[i]] = math.sqrt(sum((x - m) ** 2 for x in w) / (len(w) - 1)) * math.sqrt(252)
    raw_cov: dict[str, dict[date, float]] = {
        "kospi_logret": _logrets(kospi, today),
        "proxy_logret": _logrets(proxy, today),
        "flow_net": {f.date: float(f.net_krw) for f in flows if f.date < today},
        "vol20": vol,
    }

    # 결측 처리: 공변량마다 직전 값으로 최대 3일 채우고, 더 긴 공백이 있으면 그 지점 이후만 사용
    start = 0
    notes: list[str] = []
    filled: dict[str, list[float | None]] = {}
    for name, m in raw_cov.items():
        vals: list[float | None] = []
        last: float | None = None
        gap = 0
        for i, d in enumerate(dates):
            if d in m:
                last, gap = m[d], 0
                vals.append(last)
                continue
            gap += 1
            if last is None or gap > MAX_FFILL_DAYS:
                start = max(start, i + 1)
                vals.append(None)
            else:
                vals.append(last)
        filled[name] = vals
    if start > 0 and start < len(dates):
        notes.append(f"공변량 결측으로 {dates[start - 1].isoformat()} 이전 구간 제외")
    begin = max(start, len(dates) - max_history)
    dates = dates[begin:]
    if len(dates) < MIN_HISTORY:
        raise ValueError(f"예측 입력 이력이 너무 짧다: {len(dates)} < {MIN_HISTORY}")
    rets = rets[begin:]
    covariates = {k: v[begin:] for k, v in filled.items()}

    future = next_trading_days(dates[-1], horizon, holidays)
    all_dates = dates + future
    payload: dict[str, Any] = {
        "date": today.isoformat(),
        "generated_at": generated_at.isoformat(),
        "symbol": symbol,
        "last_close": str(etf_bars[-1].close),
        "last_close_date": etf_bars[-1].date.isoformat(),
        "horizon": horizon,
        "target": {"name": "etf_logret", "dates": [d.isoformat() for d in dates], "values": rets},
        "past_covariates": covariates,
        "known_covariates": {
            "event": [1 if d in event_dates else 0 for d in all_dates],
            "weekday": [d.weekday() for d in all_dates],
        },
        "future_dates": [d.isoformat() for d in future],
        "notes": notes,
    }
    payload["input_hash"] = hashlib.sha256(
        json.dumps({k: payload[k] for k in ("target", "past_covariates", "known_covariates")}, sort_keys=True).encode()
    ).hexdigest()[:16]
    return payload


def write_forecast_input(insights_dir: Path, payload: dict[str, Any]) -> Path:
    return write_insight(insights_dir, "forecast-input", date.fromisoformat(payload["date"]), payload)
