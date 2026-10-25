"""근거별 효과 점검 (계획서 6.11·Task 18). 분기마다 실행.

    uv run python scripts/evidence_review.py --days 90

- V1 뉴스: 뉴스 HIGH로 매수를 막은 날 이후 5거래일 수익률(막은 것이 도움이 됐는지)
- L3 Timestral: 전진 예측의 80% 구간(q10~q90) 적중률 (기준 70~90%)

가격은 `market_snapshots`의 `etf_last_close`(그날 기준 전일 종가)를 이어 붙여 쓴다.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from toss_trader.config import load_config
from toss_trader.ledger import Ledger

KST = ZoneInfo("Asia/Seoul")
HORIZON = 5


def _closes(ledger: Ledger) -> list[tuple[date, float]]:
    """(종가 날짜, 종가) — 스냅샷 D의 etf_last_close는 D 직전 거래일 종가다."""
    rows = ledger.conn.execute("SELECT date, raw_json FROM market_snapshots ORDER BY date").fetchall()
    out = []
    for i, (d, raw) in enumerate(rows):
        c = json.loads(raw).get("etf_last_close")
        if c is not None and i > 0:
            out.append((date.fromisoformat(rows[i - 1][0]), float(c)))
    return out


def forward_return(closes: list[tuple[date, float]], day: date, horizon: int = HORIZON) -> float | None:
    """day 판단 기준: day 이후 horizon번째 거래일 종가 / day 직전 종가 − 1."""
    dates = [d for d, _ in closes]
    prev = [i for i, d in enumerate(dates) if d < day]
    nxt = [i for i, d in enumerate(dates) if d >= day]
    if not prev or len(nxt) < horizon:
        return None
    return closes[nxt[horizon - 1]][1] / closes[prev[-1]][1] - 1


def review(ledger: Ledger, since: date) -> dict:
    closes = _closes(ledger)
    vetoes = []
    for decided_at, reasons in ledger.conn.execute(
        "SELECT decided_at, reason_codes FROM evidence_dossiers WHERE substr(decided_at,1,10) >= ? ORDER BY id",
        (since.isoformat(),),
    ):
        if "V1_NEWS_HIGH" in json.loads(reasons):
            d = date.fromisoformat(decided_at[:10])
            vetoes.append((d, forward_return(closes, d)))
    hits = n = 0
    for run_at, qj in ledger.conn.execute(
        "SELECT run_at, quantiles_json FROM forecasts WHERE status='OK' AND substr(run_at,1,10) >= ?",
        (since.isoformat(),),
    ):
        q = json.loads(qj)
        r = forward_return(closes, date.fromisoformat(run_at[:10]))
        if r is None or not q or len(q) != 21:
            continue
        n += 1
        hits += math.expm1(q[2]) <= r <= math.expm1(q[18])
    known = [r for _, r in vetoes if r is not None]
    return {
        "news_veto_days": len(vetoes),
        "news_veto_avg_5d_return": sum(known) / len(known) if known else None,
        "news_veto_details": vetoes,
        "forecast_samples": n,
        "forecast_coverage": hits / n if n else None,
    }


def render(res: dict, since: date) -> str:
    lines = [f"# 근거 효과 점검 ({since} 이후)", "", "## V1 뉴스 거부권", ""]
    lines.append(f"- 막은 날: {res['news_veto_days']}일")
    avg = res["news_veto_avg_5d_return"]
    lines.append(f"- 막은 날 이후 5거래일 평균 수익률: {avg:+.2%}" if avg is not None else "- 수익률 계산 가능한 표본 없음")
    lines.append("  (음수면 막은 것이 손실을 피한 방향)")
    for d, r in res["news_veto_details"]:
        lines.append(f"  - {d}: {r:+.2%}" if r is not None else f"  - {d}: 계산 불가(이후 데이터 부족)")
    lines += ["", "## L3 Timestral 전진 적중률", ""]
    cov = res["forecast_coverage"]
    lines.append(f"- 표본 {res['forecast_samples']}개, 80% 구간 적중률 "
                 + (f"{cov:.1%} → 기준(70~90%) {'충족' if 0.7 <= cov <= 0.9 else '미충족'}" if cov is not None else "-"))
    return "\n".join(lines) + "\n"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config-dir", default="config")
    p.add_argument("--days", type=int, default=90)
    args = p.parse_args()
    paths = load_config(args.config_dir).app.paths
    since = datetime.now(KST).date() - timedelta(days=args.days)
    text = render(review(Ledger.open(paths.db_path), since), since)
    out = paths.reports_dir / "review" / f"{datetime.now(KST):%Y%m%d}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
