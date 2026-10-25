"""Timestral 예측 워커 (계획서 6.6, Task 8). 매 거래일 14:40, `forecast/.venv`에서 실행한다.

    forecast\\.venv\\Scripts\\python forecast\\forecast_job.py --base-dir C:\\toss-trader

- 입력: 트레이더 쪽 `market_job`이 만든 `state/insights/forecast-input-YYYYMMDD.json`
- 출력: 향후 5거래일 누적 로그수익률 21개 분위수 → 가격 환산 → `forecasts` 테이블 + `forecast-YYYYMMDD.json`
- 실패·타임아웃(60초)이면 실패 레코드를 남기고 종료 코드 ≠ 0
- 이 파일은 트레이더 패키지와 PyTorch에 의존하지 않는다(표준 라이브러리만). 모델 의존성은
  `TimestralPredictor` 안에서만 늦게 import한다.

누적 분포: 모델이 낸 일별 분위수에서 역CDF 보간으로 표본을 뽑아 5일을 더한다(일별 독립 가정, 고정 시드).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import random
import sqlite3
import sys
import time
import traceback
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
QUANTILES = [0.01] + [round(0.05 * i, 2) for i in range(1, 20)] + [0.99]
TIMEOUT_SEC = 60.0
MC_SAMPLES = 20_000
MC_SEED = 20261015


class Predictor(Protocol):
    model_size: str
    weights_hash: str

    def predict(self, inp: dict[str, Any], horizon: int, quantiles: list[float]) -> list[list[float]]:
        """horizon × len(quantiles) 일별 로그수익률 분위수."""
        ...


# ---------------------------------------------------------------- 분포 계산 (표준 라이브러리)


def normal_ppf(p: float) -> float:
    """표준정규 역CDF (Acklam 근사, 오차 < 1.2e-9)."""
    if not 0 < p < 1:
        raise ValueError(p)
    a = [-3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02, 1.383577518672690e02,
         -3.066479806614716e01, 2.506628277459239e00]
    b = [-5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02, 6.680131188771972e01,
         -1.328068155288572e01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00, -2.549732539343734e00,
         4.374664141464968e00, 2.938163982698783e00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e00, 3.754408661907416e00]
    lo, hi = 0.02425, 1 - 0.02425
    if p < lo:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > hi:
        return -normal_ppf(1 - p)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
        ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def _inverse_cdf(levels: list[float], values: list[float], u: float) -> float:
    """분위수 표를 선형 보간한 역CDF. 양 끝은 마지막 두 점의 기울기로 외삽한다."""
    if u <= levels[0]:
        i = 0
    elif u >= levels[-1]:
        i = len(levels) - 2
    else:
        i = next(k for k in range(len(levels) - 1) if levels[k] <= u <= levels[k + 1])
    x0, x1, y0, y1 = levels[i], levels[i + 1], values[i], values[i + 1]
    return y0 + (y1 - y0) * (u - x0) / (x1 - x0)


def aggregate_cumulative(
    daily: list[list[float]], levels: list[float], *, samples: int = MC_SAMPLES, seed: int = MC_SEED
) -> list[float]:
    rng = random.Random(seed)
    sorted_daily = [sorted(row) for row in daily]  # 분위수 교차 방지
    sums = []
    for _ in range(samples):
        sums.append(sum(_inverse_cdf(levels, row, rng.random()) for row in sorted_daily))
    sums.sort()
    out = []
    for q in levels:
        k = (len(sums) - 1) * q
        lo, hi = math.floor(k), math.ceil(k)
        out.append(sums[lo] + (sums[hi] - sums[lo]) * (k - lo))
    return out


# ---------------------------------------------------------------- 실행


def _insight_path(insights_dir: Path, kind: str, day: date) -> Path:
    return insights_dir / f"{kind}-{day.strftime('%Y%m%d')}.json"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _record(db: Path, row: dict[str, Any]) -> None:
    conn = sqlite3.connect(db, timeout=10)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute(
            "INSERT INTO forecasts(run_at, status, model_size, weights_hash, horizon, quantiles_json, input_hash, error)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (row["generated_at"], row["status"], row.get("model_size"), row.get("weights_hash"), row.get("horizon"),
             json.dumps(row.get("quantiles")), row.get("input_hash"), row.get("error")),
        )
        conn.commit()
    finally:
        conn.close()


def run(
    input_path: Path,
    db: Path,
    insights_dir: Path,
    predictor: Predictor,
    *,
    timeout_sec: float = TIMEOUT_SEC,
    now: datetime | None = None,
) -> int:
    now = now or datetime.now(KST)
    today = now.date()
    base: dict[str, Any] = {
        "date": today.isoformat(),
        "generated_at": now.isoformat(),
        "model_size": getattr(predictor, "model_size", None),
        "weights_hash": getattr(predictor, "weights_hash", None),
    }
    out_path = _insight_path(insights_dir, "forecast", today)
    try:
        inp = json.loads(Path(input_path).read_text(encoding="utf-8"))
        if inp.get("date") != today.isoformat():
            raise ValueError(f"입력 날짜 {inp.get('date')}가 오늘({today})이 아님")
        horizon = int(inp["horizon"])
        base.update(horizon=horizon, input_hash=inp["input_hash"], last_close=inp["last_close"],
                    future_dates=inp.get("future_dates"))
        started = time.perf_counter()
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            daily = pool.submit(predictor.predict, inp, horizon, QUANTILES).result(timeout=timeout_sec)
        except concurrent.futures.TimeoutError:
            raise TimeoutError(f"추론 timeout ({timeout_sec}s)") from None
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if len(daily) != horizon or any(len(r) != len(QUANTILES) for r in daily):
            raise ValueError(f"예측 출력 형태 오류: {len(daily)}×{len(daily[0]) if daily else 0}")
        if any(not math.isfinite(x) for r in daily for x in r):
            raise ValueError("예측 출력에 NaN/inf")
        cum = aggregate_cumulative(daily, QUANTILES)
        last = float(inp["last_close"])
        result = {
            **base,
            "status": "OK",
            "quantile_levels": QUANTILES,
            "quantiles": cum,
            "price_quantiles": [last * math.exp(q) for q in cum],
            "daily_quantiles": daily,
            "inference_ms": elapsed_ms,
        }
        _record(db, result)
        _write_json(out_path, result)
        print(f"forecast OK: median {cum[QUANTILES.index(0.5)]:+.4f}, q10 {cum[QUANTILES.index(0.1)]:+.4f}, "
              f"{elapsed_ms}ms")
        return 0
    except Exception as e:
        failure = {**base, "status": "FAILED", "error": f"{type(e).__name__}: {e}"}
        try:
            _record(db, failure)
        except Exception:
            traceback.print_exc()
        _write_json(out_path, failure)
        print(f"forecast FAILED: {failure['error']}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- Timestral 어댑터


class TimestralPredictor:
    """실제 Timestral 모델 어댑터.

    주의: Timestral 추론 API는 이 저장소 작성 환경에서 확인하지 못했다(HF·GitHub 접근 불가).
    운영 PC에서 `mistralai/timestral` README로 호출부(`_load`, `predict`)를 확인·수정한 뒤
    Task 8 완료 조건(실제 1회 추론)을 검증한다.
    """

    def __init__(self, model_size: str = "123M", weights_dir: Path | None = None):
        self.model_size = model_size
        self._weights_dir = weights_dir
        self._pipe: Any = None
        self.weights_hash = "unloaded"

    def _load(self) -> None:
        import torch  # noqa: F401  (CPU 빌드)
        from huggingface_hub import snapshot_download
        from timestral import TimestralPipeline  # 확인 필요

        repo = f"mistralai/Timestral-{self.model_size}"
        path = Path(self._weights_dir or snapshot_download(repo))
        self.weights_hash = _hash_weights(path)
        self._pipe = TimestralPipeline.from_pretrained(str(path), device="cpu")

    def predict(self, inp: dict[str, Any], horizon: int, quantiles: list[float]) -> list[list[float]]:
        import numpy as np

        if self._pipe is None:
            self._load()
        target = np.asarray(inp["target"]["values"], dtype=np.float32)
        past = np.asarray([inp["past_covariates"][k] for k in sorted(inp["past_covariates"])], dtype=np.float32)
        known = np.asarray([inp["known_covariates"][k] for k in sorted(inp["known_covariates"])], dtype=np.float32)
        q = self._pipe.predict(  # 확인 필요: 인자 이름·출력 형태
            target, past_covariates=past, known_covariates=known, horizon=horizon, quantile_levels=quantiles
        )
        arr = np.asarray(q, dtype=np.float64).reshape(horizon, len(quantiles))
        return arr.tolist()


def _hash_weights(path: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(path.rglob("*")):
        if f.is_file() and f.suffix in {".safetensors", ".bin", ".pt"}:
            with f.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
    return h.hexdigest()[:16]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="forecast_job")
    p.add_argument("--base-dir", default=str(Path(__file__).resolve().parents[1]))
    p.add_argument("--model-size", default="123M")
    p.add_argument("--weights-dir", default=None)
    p.add_argument("--timeout", type=float, default=TIMEOUT_SEC)
    args = p.parse_args(argv)
    base = Path(args.base_dir)
    state = base / "state"
    today = datetime.now(KST).date()
    predictor = TimestralPredictor(args.model_size, Path(args.weights_dir) if args.weights_dir else None)
    return run(
        _insight_path(state / "insights", "forecast-input", today),
        state / "trader.sqlite3",
        state / "insights",
        predictor,
        timeout_sec=args.timeout,
    )


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)  # 타임아웃 후 남은 추론 스레드가 프로세스를 붙잡지 않도록
