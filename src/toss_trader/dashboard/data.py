"""대시보드에 보여 줄 데이터 모음. DB·분석 결과 파일을 읽기만 한다(주문 API 접근 없음).

계좌번호·토큰·accountSeq는 포함하지 않는다.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from toss_trader.config import Config
from toss_trader.control import effective_mode
from toss_trader.execution import OPEN_STATES, IntentState
from toss_trader import capital
from toss_trader.insights.events import EventsFileError, check_events, events_file_status, load_events
from toss_trader.insights.reader import read_insight
from toss_trader.kill_switch import KillSwitch
from toss_trader.ledger import Ledger
from toss_trader.logsetup import redact_text

KST = ZoneInfo("Asia/Seoul")
LAYER_ORDER = ("L1", "L2", "L3", "V1", "V2", "V3")


def _approval_deadline(config: Config, created_at: str) -> str:
    created = datetime.fromisoformat(created_at)
    if created.tzinfo is None:
        created = created.replace(tzinfo=KST)
    return config.strategy.schedule.approval_deadline_for(created).isoformat()


def snapshot(config: Config, ledger: Ledger, now: datetime, config_dir: Path = Path("config")) -> dict[str, Any]:
    today = now.date()
    paths = config.app.paths
    risk = config.risk
    ks = KillSwitch(ledger, paths.kill_file)

    # 자산·손익
    positions = ledger.positions()
    cash = ledger.strategy_cash()
    initial = ledger.initial_capital()
    principal = ledger.capital_base()  # 운용 원금 = 최초 배정금 + 편입 − 제외. 손익의 기준
    # principal: 그날 기록할 때의 운용 원금(이전 버전이 쓴 행은 최초 배정금). 평가 자산이 배정금 변경으로 뛴 것과
    # 수익으로 오른 것을 구분할 수 있게 함께 보낸다.
    series = [
        {"date": d, "equity": e, "peak": p, "principal": b, "pnl": e - b}
        for d, e, p, b in ledger.conn.execute(
            "SELECT date, equity, peak_equity, COALESCE(capital_base, ?) FROM daily_risk ORDER BY date DESC LIMIT 120",
            (initial,)).fetchall()[::-1]
    ]
    last = series[-1] if series else None
    cost_basis = sum(p.cost_basis_krw for p in positions)
    # 가장 최근 평가값(트레이더가 시세로 갱신). 기록이 없으면 매입원가 기준으로 대신한다.
    equity = last["equity"] if last else cash + cost_basis
    equity_basis = last["date"] if last else "매입원가 기준"
    # 최고점은 트레이더(위험 게이트)와 같은 값: 가장 최근 기록. 배정금을 바꾸면 그 기록이 새 기준으로 옮겨진다.
    peak = max(last["peak"] if last else principal, equity)

    # 주문
    cur = ledger.conn.execute(
        "SELECT intent_id, side, symbol, qty, limit_price, state, created_at, submitted_at, approved_by "
        "FROM order_intents ORDER BY created_at DESC LIMIT 30")
    cols = [c[0] for c in cur.description]
    intents = [dict(zip(cols, r)) for r in cur.fetchall()]
    open_states = {s.value for s in OPEN_STATES}
    pending = [
        {**_intent_view(r), "deadline": _approval_deadline(config, r["created_at"])}
        for r in intents if r["state"] == IntentState.AWAITING_USER.value
    ]
    open_orders = [_intent_view(r) for r in intents if r["state"] in open_states
                   or r["state"] == IntentState.USER_APPROVED.value]
    recent_orders = [_intent_view(r) for r in intents[:10]]
    fills = [
        {"order_id": o, "side": s, "qty": q, "amount": a, "commission": c, "tax": t, "filled_at": f}
        for o, s, q, a, c, t, f in ledger.conn.execute(
            "SELECT order_id, side, qty_delta, amount_delta, commission_delta, tax_delta, filled_at FROM fills "
            "ORDER BY id DESC LIMIT 10")
    ]

    # 근거 카드
    dossier = None
    row = ledger.conn.execute(
        "SELECT id, decided_at, strategy_version, symbol, decision, layers_json, reason_codes FROM evidence_dossiers "
        "ORDER BY id DESC LIMIT 1").fetchone()
    if row:
        layers = json.loads(row[5])
        dossier = {
            "id": row[0], "decided_at": row[1], "strategy_version": row[2], "symbol": row[3], "decision": row[4],
            "reason_codes": json.loads(row[6]), "is_today": row[1][:10] == today.isoformat(),
            "layers": [_layer_view(layers[k]) for k in LAYER_ORDER if k in layers],
        }

    # 분석 결과 최신성
    fresh = config.strategy.freshness
    insights = []
    for kind, label, max_age in (("news", "뉴스 분석", fresh.news_max_age_min),
                                 ("market", "시장 지표", fresh.market_max_age_min),
                                 ("forecast", "Timestral 예측", risk.insight_max_age_min)):
        r = read_insight(paths.insights_dir, kind, today, now=now, max_age_min=max_age)
        data = r.data or {}
        insights.append({
            "kind": kind, "label": label, "status": r.status.value,
            "job_status": data.get("status", "OK" if r.data else None),
            "generated_at": data.get("generated_at"), "age_min": None if r.age_min is None else round(r.age_min, 1),
            "max_age_min": max_age,
            "summary": _insight_summary(kind, data),
        })

    # 이벤트
    max_age = config.strategy.veto.events_file_max_age_days
    try:
        ev = check_events(load_events(config_dir / "events.toml"), today, max_age_days=max_age)
        events = {"blocked": ev.blocked, "reasons": ev.reasons, "stale": ev.stale,
                  "next": [ev.next_event[0].isoformat(), ev.next_event[1]] if ev.next_event else None,
                  "updated": ev.updated.isoformat() if ev.updated else None}
    except EventsFileError as e:
        events = {"blocked": None, "reasons": [str(e)], "stale": True, "next": None, "updated": None}
    # 일정 파일 만료 예고(14일 전부터)와 만료 사유. 만료되면 V2가 실패해 신규 매수가 막힌다.
    fs = events_file_status(config_dir / "events.toml", today, max_age_days=max_age)
    events["file"] = {"level": fs.level, "message": fs.message, "days_left": fs.days_left,
                      "expires_on": fs.expires_on.isoformat() if fs.expires_on else None, "max_age_days": max_age}

    alerts = [
        {"id": i, "level": lv, "code": c, "message": redact_text(m), "created_at": t}
        for i, lv, c, m, t in ledger.conn.execute(
            "SELECT id, level, code, message, created_at FROM alerts ORDER BY id DESC LIMIT 15")
    ]
    recon = [
        {"trigger": t, "ok": bool(ok), "created_at": c}
        for t, ok, c in ledger.conn.execute(
            "SELECT trigger, ok, created_at FROM reconciliation_runs ORDER BY id DESC LIMIT 5")
    ]
    sched = config.strategy.schedule
    t = now.timetz().replace(tzinfo=None)
    upcoming = [c for c in sched.cycles() if c > t]
    schedule = {
        "next": datetime.combine(today, upcoming[0], tzinfo=KST).isoformat() if upcoming else None,
        "first": sched.cycles()[0].strftime("%H:%M"), "last": sched.cycles()[-1].strftime("%H:%M"),
        "count": len(sched.cycles()), "every_min": sched.decision_every_min if not sched.decision_times else None,
        "decide_now_open": now.weekday() < 5 and risk.trading_window_start <= t < sched.approval_deadline,
    }
    from toss_trader.profiles import PROFILES, current_profile

    profiles = {
        "current": current_profile(config_dir),
        "pending": bool(ledger.get_state("profile_requested")),
        "items": [{"key": p.key, "label": p.label, "version": p.version, "summary": p.summary, "backtest": p.backtest}
                  for p in PROFILES.values()],
    }
    hb = ledger.get_state("heartbeat")
    hb_age = (now - datetime.fromisoformat(hb)).total_seconds() if hb else None
    mode = effective_mode(config, ledger).value
    try:
        cap_result = json.loads(ledger.get_state(capital.RESULT_KEY) or "null")
    except ValueError:
        cap_result = None
    capital_view = {
        "principal": principal, "initial": initial, "outside_cash": ledger.excluded_external_cash_krw(),
        "strategy_cash": cash, "equity": equity,
        "min": capital.MIN_CHANGE_KRW, "max": capital.MAX_CHANGE_KRW, "min_remaining": capital.MIN_REMAINING_EQUITY_KRW,
        # 페이퍼·관찰 모드는 계좌가 가상이라 늘릴 때 모자란 만큼을 가상 입금으로 기록한다
        "virtual": mode in ("paper", "observe"),
        "pending": bool(ledger.get_state(capital.REQUEST_KEY)),
        "trader_alive": hb_age is not None and hb_age <= 60,
        "result": cap_result,
        "history": [{"id": c.id, "type": c.type, "amount": c.amount_krw, "note": c.note, "created_at": c.created_at}
                    for c in ledger.capital_changes(8)],
    }

    return {
        "now": now.isoformat(),
        "schedule": schedule,
        "profiles": profiles,
        "buy_paused": ledger.get_state("buy_paused") == "1",
        "symbol": risk.whitelist[0],
        "mode": mode,
        "config_mode": config.app.mode.value,
        "live": {"live_trading": config.app.live_trading, "armed": paths.live_armed_file.exists()},
        "kill_active": ks.kill_active(),
        "halt_state": ks.halt_state(today).value,
        "halt_reason": ledger.get_state("halt_reason") or "",
        "heartbeat": {"at": hb, "age_sec": None if hb_age is None else round(hb_age)},
        "money": {
            "initial": initial, "principal": principal, "pnl": equity - principal,
            "outside_cash": capital_view["outside_cash"],
            "strategy_cash": cash, "equity": equity, "equity_basis": equity_basis,
            "peak": peak,
            "drawdown": peak - equity, "drawdown_limit": risk.drawdown_limit_krw(peak),
            "realized_today": ledger.realized_pnl_net_on(today), "daily_loss_limit": risk.daily_loss_limit_krw(peak),
            "cash_reserve": risk.cash_reserve_krw, "total_costs": ledger.total_costs_krw(),
        },
        "positions": [
            {"symbol": p.symbol, "qty": p.qty, "cost_basis": p.cost_basis_krw,
             "avg_price": round(p.cost_basis_krw / p.qty) if p.qty else None, "realized": p.realized_pnl_krw}
            for p in positions
        ],
        "equity_series": series,
        "holdings": holdings(config, ledger, now, config_dir),
        "pending_approvals": pending,
        "open_orders": open_orders,
        "recent_orders": recent_orders,
        "fills": fills,
        "dossier": dossier,
        "insights": insights,
        "events": events,
        "alerts": alerts,
        "reconciliation": recon,
        "quarantine": [{"id": i, "amount": a} for i, a in ledger.unclassified_quarantine()],
        "capital": capital_view,
    }


EXIT_RULE_TEXT = {
    "trend": "3% 손절 또는 20일 평균 아래로 내려가면 매도",
    "breakout": "직전 10일 최저가 아래로 내려가면 매도",
    "hold": "전략으로는 팔지 않음(손실 한도·긴급정지만)",
}


def _opened_at(ledger: Ledger, symbol: str) -> str | None:
    """지금 보유분을 처음 산 체결 시각(보유가 0에서 늘어난 마지막 시점)."""
    qty, opened = 0, None
    for delta, at in ledger.conn.execute(
            "SELECT qty_delta, filled_at FROM fills WHERE symbol=? ORDER BY id", (symbol,)):
        if qty == 0 and delta > 0:
            opened = at
        qty += delta
    return opened if qty > 0 else None


def holdings(config: Config, ledger: Ledger, now: datetime, config_dir: Path) -> list[dict[str, Any]]:
    from toss_trader.config import load_config
    from toss_trader.symbols import SYMBOL_INFO

    try:  # 대시보드가 켜진 뒤 전략 성향이 바뀌었을 수 있으니 설정 파일을 다시 읽는다
        rule = load_config(config_dir).strategy.entry.rule
    except Exception:
        rule = config.strategy.entry.rule
    quote = json.loads(ledger.get_state("last_quote") or "{}")
    names = json.loads(ledger.get_state("symbol_name") or "{}")
    out = []
    for p in ledger.positions():
        info = SYMBOL_INFO.get(p.symbol, {})
        price = quote.get("price") if quote.get("symbol") == p.symbol else None
        value = p.qty * price if price is not None else None
        opened = _opened_at(ledger, p.symbol)
        days = (now.date() - datetime.fromisoformat(opened).date()).days if opened else None
        out.append({
            "symbol": p.symbol, "name": names.get(p.symbol) or info.get("name") or p.symbol,
            "qty": p.qty, "cost_basis": p.cost_basis_krw, "avg_price": round(p.cost_basis_krw / p.qty),
            "price": price, "price_at": quote.get("at") if price is not None else None,
            "value": value, "pnl": None if value is None else value - p.cost_basis_krw,
            "pnl_pct": None if value is None else round((value - p.cost_basis_krw) / p.cost_basis_krw * 100, 2),
            "opened_at": opened, "days": days,
            "about": info.get("about", ""), "index": info.get("index", ""), "manager": info.get("manager", ""),
            "tax": info.get("tax", ""), "exit_rule": EXIT_RULE_TEXT.get(rule, ""),
            "top": config.news.constituent_keywords[:10] if p.symbol == config.risk.whitelist[0] else [],
        })
    return out


def _intent_view(r: dict[str, Any]) -> dict[str, Any]:
    return {"id": r["intent_id"][:12], "side": r["side"], "symbol": r["symbol"], "qty": r["qty"],
            "limit_price": r["limit_price"], "state": r["state"], "created_at": r["created_at"],
            "approved_by": r.get("approved_by")}


def _layer_view(layer: dict[str, Any]) -> dict[str, Any]:
    return {
        "key": layer["key"], "label": layer["label"], "status": layer["status"], "passed": layer["passed"],
        "text": layer.get("value") or layer.get("detail") or "",
        "children": [
            {"label": c["label"], "status": c["status"], "passed": c["passed"], "text": c.get("value") or ""}
            for c in layer.get("children", [])
        ],
    }


def _insight_summary(kind: str, data: dict[str, Any]) -> str:
    if not data:
        return ""
    if kind == "news":
        return f"{data.get('market_risk') or '-'} · {data.get('summary') or ''}".strip(" ·")
    if kind == "market":
        items = data.get("items", {})
        active = [v for v in items.values() if v.get("status") == "active"]
        ok = sum(1 for v in active if v.get("passed"))
        return f"active 통과 {ok}/{len(active)}"
    if kind == "forecast":
        if data.get("status") != "OK":
            return data.get("error", "실패")
        import math

        q = data.get("quantiles") or []
        if len(q) == 21:
            return f"5일 중앙값 {math.expm1(q[10]) * 100:+.1f}% · q10 {math.expm1(q[2]) * 100:+.1f}%"
    return ""
