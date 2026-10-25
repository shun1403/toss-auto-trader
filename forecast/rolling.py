"""Timestral 롤링 백테스트 예측 (Task 10-6). `forecast/.venv`에서 실행한다.

    forecast\\.venv\\Scripts\\python forecast\\rolling.py data\\forecast_inputs data\\forecasts_rolling.csv

각 입력 파일은 그 시점까지의 데이터만 담고 있다(scripts/backtest.py --emit-forecast-inputs).
결과 CSV: date, 5일 누적 로그수익률 21개 분위수.
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import date
from pathlib import Path

from forecast_job import QUANTILES, TimestralPredictor, aggregate_cumulative


def main(argv: list[str]) -> int:
    in_dir, out_csv = Path(argv[0]), Path(argv[1])
    model_size = argv[2] if len(argv) > 2 else "123M"
    predictor = TimestralPredictor(model_size)
    files = sorted(in_dir.glob("forecast-input-*.json"))
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", *[f"q{q}" for q in QUANTILES]])
        for i, path in enumerate(files, 1):
            inp = json.loads(path.read_text(encoding="utf-8"))
            daily = predictor.predict(inp, int(inp["horizon"]), QUANTILES)
            cum = aggregate_cumulative(daily, QUANTILES)
            w.writerow([date.fromisoformat(inp["date"]).isoformat(), *cum])
            if i % 50 == 0:
                print(f"{i}/{len(files)}")
    print(f"완료: {len(files)}개 → {out_csv} (모델 {model_size}, 가중치 {predictor.weights_hash})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
