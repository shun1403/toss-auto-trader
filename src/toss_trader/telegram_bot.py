"""텔레그램 연동 (계획서 10.2, Task 19). 별도 프로세스로 실행한다.

    uv run python -m toss_trader.telegram_bot

- 허용된 `TELEGRAM_CHAT_ID`의 메시지만 처리한다. 나머지는 무시한다.
- 명령: /status, /stop, /resume CONFIRM, /mode observe|paper|approve, /pending, /evidence [YYYY-MM-DD],
  /classify <id> dividend|ignore — CLI와 같은 동작이다.
- 알림: `alerts`를 커서 방식으로 읽어 보낸다(PC 토스트와 별개로 전달).
- 승인: 승인 대기 주문마다 근거 카드 요약과 [승인] [거절] 버튼을 보낸다. 유효시간은 120초 또는 15:10 중 먼저 오는 시각.
  승인은 DB에 기록만 하고, 트레이더가 위험 게이트를 다시 돌린 뒤 제출한다.
- 메시지에는 계좌번호·토큰·accountSeq를 넣지 않는다(마스킹 후 전송).
- 텔레그램 장애는 매매 루프에 영향을 주지 않는다(별도 프로세스, PC 알림은 계속 동작).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from toss_trader.approval import ApprovalError, ApprovalQueue
from toss_trader.config import Config
from toss_trader.control import CLI_MODES, status_lines
from toss_trader.execution import Executor, IntentState
from toss_trader.kill_switch import KillSwitch
from toss_trader.ledger import Ledger, LedgerError
from toss_trader.logsetup import get_logger, redact_text

log = get_logger(__name__)
KST = ZoneInfo("Asia/Seoul")
BUTTON_TTL = timedelta(seconds=120)
MAX_TEXT = 3500


class TelegramApi:
    def __init__(self, http: httpx.AsyncClient, token: str):
        self._http = http
        self._base = f"https://api.telegram.org/bot{token}"

    async def _call(self, method: str, **payload: Any) -> Any:
        resp = await self._http.post(f"{self._base}/{method}", json=payload, timeout=40)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"telegram {method} 실패: {data.get('description')}")
        return data.get("result")

    async def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict[str, Any]]:
        return await self._call("getUpdates", offset=offset, timeout=timeout,
                                allowed_updates=["message", "callback_query"])

    async def send_message(self, chat_id: str, text: str, reply_markup: dict | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return await self._call("sendMessage", **payload)

    async def answer_callback(self, callback_id: str, text: str) -> None:
        await self._call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    async def clear_buttons(self, chat_id: str, message_id: int) -> None:
        await self._call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                         reply_markup={"inline_keyboard": []})


def _safe(text: str) -> str:
    return redact_text(text)[:MAX_TEXT]


class TelegramBot:
    def __init__(
        self,
        config: Config,
        ledger: Ledger,
        api: Any,
        chat_id: str,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(KST),
        cancel_live: Callable[[], Any] | None = None,
    ):
        self.cfg = config
        self.ledger = ledger
        self.api = api
        self.chat_id = str(chat_id)
        self.now = now
        self._cancel_live = cancel_live
        ex = Executor(ledger, port=None, now=now)  # type: ignore[arg-type]

        async def _no_reeval(_row):  # 봇은 기록만, 재검증·제출은 트레이더
            raise RuntimeError("봇에서는 재검증하지 않음")

        self.approvals = ApprovalQueue(ex, _no_reeval, deadline=config.strategy.schedule.approval_deadline, now=now)
        self.kill = KillSwitch(ledger, config.app.paths.kill_file)

    async def send(self, text: str, markup: dict | None = None) -> dict[str, Any]:
        return await self.api.send_message(self.chat_id, _safe(text), markup)

    # ------------------------------------------------------------ 수신

    async def handle_update(self, upd: dict[str, Any]) -> None:
        if "callback_query" in upd:
            cq = upd["callback_query"]
            chat = str(((cq.get("message") or {}).get("chat") or {}).get("id"))
            if chat != self.chat_id:
                log.warning("telegram_unauthorized_callback")
                return
            await self._on_callback(cq)
            return
        msg = upd.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != self.chat_id:
            log.warning("telegram_unauthorized_message")
            return
        text = (msg.get("text") or "").strip()
        if text.startswith("/"):
            await self._on_command(text)

    async def _on_command(self, text: str) -> None:
        parts = text.split()
        cmd, args = parts[0].split("@")[0].lower(), parts[1:]
        if cmd == "/status":
            await self.send("\n".join(status_lines(self.cfg, self.ledger)))
        elif cmd == "/stop":
            self.kill.activate("telegram /stop")
            self.ledger.set_state("cancel_all_requested", self.now().isoformat())
            result = ""
            if self._cancel_live is not None:
                try:
                    lines = await self._cancel_live()
                    result = "\n" + ("\n".join(lines) if lines else "실계좌 미체결 없음")
                except Exception as e:
                    result = f"\n실계좌 미체결 취소 실패({type(e).__name__}) — 토스 앱에서 확인하세요"
            await self.send("긴급정지: 킬 스위치 활성, 미체결 취소 요청" + result)
        elif cmd == "/resume":
            if args[:1] != ["CONFIRM"]:
                await self.send("재개하려면 /resume CONFIRM")
                return
            self.kill.resume(confirm=True)
            await self.send("중지 해제됨")
        elif cmd == "/mode":
            if not args or args[0] not in CLI_MODES:
                await self.send("사용법: /mode observe|paper|approve (auto는 설정 파일로만)")
                return
            self.ledger.set_state("mode", args[0])
            await self.send(f"모드: {args[0]}")
        elif cmd == "/pending":
            rows = self.approvals.pending()
            await self.send("\n".join(f"{r['intent_id'][:8]} {r['side']} {r['symbol']} {r['qty']}주 @ {r['limit_price']:,}"
                                      for r in rows) or "승인 대기 없음")
        elif cmd == "/evidence":
            day = date.fromisoformat(args[0]) if args else self.now().date()
            await self.send(self._dossier_text(day) or f"{day} 근거 카드 없음")
        elif cmd == "/classify":
            try:
                self.ledger.classify(int(args[0]), args[1])  # type: ignore[arg-type]
                await self.send(f"#{args[0]} → {args[1]}. 전략 현금 {self.ledger.strategy_cash():,}원")
            except (IndexError, ValueError, LedgerError) as e:
                await self.send(f"오류: {e}\n사용법: /classify <id> dividend|ignore")
        else:
            await self.send("명령: /status /stop /resume CONFIRM /mode /pending /evidence /classify")

    async def _on_callback(self, cq: dict[str, Any]) -> None:
        action, _, prefix = (cq.get("data") or "").partition(":")
        msg = cq.get("message") or {}
        sent_at = self.ledger.get_state(f"tg_approval:{prefix}")
        if action not in ("approve", "reject") or not sent_at:
            await self.api.answer_callback(cq["id"], "알 수 없는 버튼")
            return
        if self.now() > self._button_deadline(datetime.fromisoformat(sent_at)):
            await self.api.answer_callback(cq["id"], "만료된 승인 요청")
            await self._clear(msg)
            return
        try:
            iid = (self.approvals.grant(prefix, by="telegram") if action == "approve"
                   else self.approvals.reject(prefix, by="telegram"))
        except ApprovalError as e:
            await self.api.answer_callback(cq["id"], str(e)[:180])
            await self._clear(msg)
            return
        await self.api.answer_callback(cq["id"], "승인 — 위험 게이트 재검증 후 제출" if action == "approve" else "거절")
        await self._clear(msg)
        await self.send(f"{'승인' if action == 'approve' else '거절'}: {iid[:8]}")

    async def _clear(self, msg: dict[str, Any]) -> None:
        if msg.get("message_id"):
            try:
                await self.api.clear_buttons(self.chat_id, msg["message_id"])
            except Exception:
                pass

    def _button_deadline(self, sent_at: datetime) -> datetime:
        cutoff = datetime.combine(sent_at.date(), self.cfg.strategy.schedule.approval_deadline, tzinfo=sent_at.tzinfo)
        return min(sent_at + BUTTON_TTL, cutoff)

    def _dossier_text(self, day: date) -> str | None:
        path = self.cfg.app.paths.reports_dir / "evidence" / f"{day:%Y%m%d}.md"
        if not path.exists():
            return None
        blocks = [b.split("```")[0] for b in path.read_text(encoding="utf-8").split("```text\n")[1:]]
        return blocks[-1].strip() if blocks else None

    # ------------------------------------------------------------ 송신(알림·승인 요청)

    async def push_alerts(self) -> int:
        cursor = int(self.ledger.get_state("telegram_alert_cursor", "0"))
        rows = self.ledger.conn.execute(
            "SELECT id, level, code, message FROM alerts WHERE id > ? ORDER BY id LIMIT 20", (cursor,)).fetchall()
        for aid, level, code, message in rows:
            if code != "APPROVAL_REQUESTED":  # 승인 요청은 버튼 메시지로 따로 보낸다
                await self.send(f"[{level}] {code}\n{message}")
            self.ledger.set_state("telegram_alert_cursor", str(aid))
        return len(rows)

    async def push_approvals(self) -> int:
        n = 0
        for row in self.approvals.pending():
            prefix = row["intent_id"][:12]
            if self.ledger.get_state(f"tg_approval:{prefix}"):
                continue
            card = self._dossier_text(datetime.fromisoformat(row["created_at"]).date()) or ""
            deadline = self._button_deadline(self.now())
            text = (f"[승인 요청] {row['side']} {row['symbol']} {row['qty']}주 @ {row['limit_price']:,}원\n"
                    f"유효: {deadline:%H:%M:%S}까지\n\n{card}")
            markup = {"inline_keyboard": [[{"text": "승인", "callback_data": f"approve:{prefix}"},
                                           {"text": "거절", "callback_data": f"reject:{prefix}"}]]}
            await self.send(text, markup)
            self.ledger.set_state(f"tg_approval:{prefix}", self.now().isoformat())
            n += 1
        return n

    async def run_forever(self) -> None:  # pragma: no cover - 운영 루프
        offset = None
        backoff = 1.0
        while True:
            try:
                await self.push_approvals()
                await self.push_alerts()
                for upd in await self.api.get_updates(offset):
                    offset = upd["update_id"] + 1
                    await self.handle_update(upd)
                backoff = 1.0
            except Exception as e:
                log.warning("telegram_loop_error", error=type(e).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)


async def _main(argv: list[str] | None = None) -> int:  # pragma: no cover
    from toss_trader.config import load_config, load_secrets
    from toss_trader.control import _cancel_all_live
    from toss_trader.logsetup import configure_logging

    p = argparse.ArgumentParser(prog="telegram_bot")
    p.add_argument("--config-dir", default="config")
    args = p.parse_args(argv)
    config = load_config(args.config_dir)
    configure_logging(log_file=config.app.paths.logs_dir / "telegram_bot.log")
    secrets = load_secrets(required=("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"))
    ledger = Ledger.open(config.app.paths.db_path)
    async with httpx.AsyncClient() as http:
        api = TelegramApi(http, secrets.TELEGRAM_BOT_TOKEN.get_secret_value())  # type: ignore[union-attr]
        bot = TelegramBot(config, ledger, api, secrets.TELEGRAM_CHAT_ID.get_secret_value(),  # type: ignore[union-attr]
                          cancel_live=lambda: _cancel_all_live(config))
        await bot.run_forever()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(_main()))
