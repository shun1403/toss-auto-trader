from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from toss_trader.config import AppConfig, Config, PathsConfig
from toss_trader.execution import Executor, IntentState
from toss_trader.ledger import Ledger
from toss_trader.logsetup import register_secret
from toss_trader.telegram_bot import TelegramBot

KST = ZoneInfo("Asia/Seoul")
CHAT = "4242"


class FakeApi:
    def __init__(self):
        self.sent, self.answers, self.cleared = [], [], []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return {"message_id": len(self.sent)}

    async def answer_callback(self, cid, text):
        self.answers.append(text)

    async def clear_buttons(self, chat_id, mid):
        self.cleared.append(mid)


class Clock:
    def __init__(self):
        self.t = datetime(2026, 11, 3, 15, 0, 30, tzinfo=KST)

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    config = Config(app=AppConfig(paths=PathsConfig(base_dir=tmp_path)))
    ledger = Ledger.open(config.app.paths.db_path)
    ledger.ensure_initial(100_000)
    clock = Clock()
    api = FakeApi()
    cancels = []

    async def cancel_live():
        cancels.append(1)
        return ["취소 요청: O1"]

    bot = TelegramBot(config, ledger, api, CHAT, now=clock, cancel_live=cancel_live)
    return bot, api, ledger, clock, cancels, config


def msg(text, chat=CHAT):
    return {"update_id": 1, "message": {"chat": {"id": int(chat)}, "text": text}}


def cb(data, chat=CHAT, mid=7):
    return {"update_id": 2, "callback_query": {"id": "c1", "data": data,
                                               "message": {"message_id": mid, "chat": {"id": int(chat)}}}}


async def test_unauthorized_chat_ignored(env):
    bot, api, ledger, *_ = env
    await bot.handle_update(msg("/stop", chat="999"))
    await bot.handle_update(cb("approve:x", chat="999"))
    assert api.sent == [] and ledger.get_state("halt_state") is None


async def test_status_stop_resume_mode(env):
    bot, api, ledger, clock, cancels, config = env
    await bot.handle_update(msg("/status"))
    assert "전략 현금: 100,000원" in api.sent[-1][1]
    await bot.handle_update(msg("/stop"))
    assert config.app.paths.kill_file.exists() and cancels == [1]
    assert ledger.get_state("cancel_all_requested") and "O1" in api.sent[-1][1]
    await bot.handle_update(msg("/resume"))
    assert config.app.paths.kill_file.exists()
    await bot.handle_update(msg("/resume CONFIRM"))
    assert not config.app.paths.kill_file.exists()
    await bot.handle_update(msg("/mode auto"))
    assert ledger.get_state("mode") is None
    await bot.handle_update(msg("/mode approve"))
    assert ledger.get_state("mode") == "approve"


async def test_classify_and_evidence(env):
    bot, api, ledger, clock, _, config = env
    qid = ledger.quarantine_deposit(1_000, "x")
    await bot.handle_update(msg(f"/classify {qid} dividend"))
    assert "101,000원" in api.sent[-1][1]
    await bot.handle_update(msg("/classify nope"))
    assert "사용법" in api.sent[-1][1]
    ev = config.app.paths.reports_dir / "evidence"
    ev.mkdir(parents=True)
    (ev / "20261103.md").write_text("```text\n[근거 카드] A\n```\n\n```text\n[근거 카드] B\n```\n", encoding="utf-8")
    await bot.handle_update(msg("/evidence"))
    assert api.sent[-1][1] == "[근거 카드] B"


def awaiting(ledger, clock):
    ex = Executor(ledger, port=None, now=clock)
    iid = ex.create_intent(symbol="496080", side="BUY", qty=3, limit_price=26_105, dossier_id=None)
    ex.set_state(iid, IntentState.AWAITING_USER)
    return ex, iid


async def test_approval_button_grants_and_revalidation_left_to_trader(env):
    bot, api, ledger, clock, *_ = env
    ex, iid = awaiting(ledger, clock)
    assert await bot.push_approvals() == 1
    text, markup = api.sent[-1][1], api.sent[-1][2]
    assert "[승인 요청] BUY 496080 3주" in text and "15:02:30" in text
    assert markup["inline_keyboard"][0][0]["callback_data"] == f"approve:{iid[:12]}"
    assert await bot.push_approvals() == 0  # 같은 요청을 다시 보내지 않음
    clock.t += timedelta(seconds=60)
    await bot.handle_update(cb(f"approve:{iid[:12]}"))
    assert ex.intent(iid)["state"] == IntentState.USER_APPROVED and ex.intent(iid)["approved_by"] == "telegram"
    assert api.cleared == [7]


async def test_button_expires_after_120s_or_1510(env):
    bot, api, ledger, clock, *_ = env
    ex, iid = awaiting(ledger, clock)
    await bot.push_approvals()
    clock.t += timedelta(seconds=121)
    await bot.handle_update(cb(f"approve:{iid[:12]}"))
    assert api.answers[-1] == "만료된 승인 요청"
    assert ex.intent(iid)["state"] == IntentState.AWAITING_USER

    ex2, iid2 = awaiting(ledger, clock)
    clock.t = datetime(2026, 11, 3, 15, 9, 30, tzinfo=KST)
    await bot.push_approvals()
    assert "15:10:00" in api.sent[-1][1]  # 120초보다 15:10이 먼저
    clock.t = datetime(2026, 11, 3, 15, 10, 1, tzinfo=KST)
    await bot.handle_update(cb(f"reject:{iid2[:12]}"))
    assert api.answers[-1] == "만료된 승인 요청"


async def test_reject_button(env):
    bot, api, ledger, clock, *_ = env
    ex, iid = awaiting(ledger, clock)
    await bot.push_approvals()
    await bot.handle_update(cb(f"reject:{iid[:12]}"))
    assert ex.intent(iid)["state"] == IntentState.REJECTED


async def test_alerts_forwarded_once_and_secrets_masked(env):
    bot, api, ledger, *_ = env
    register_secret("tg-super-secret-token")
    ledger.add_alert("WARN", "X", "token tg-super-secret-token leaked?")
    ledger.add_alert("INFO", "APPROVAL_REQUESTED", "skip")
    assert await bot.push_alerts() == 2
    assert len(api.sent) == 1 and "tg-super-secret-token" not in api.sent[0][1]
    assert await bot.push_alerts() == 0


async def test_telegram_failure_does_not_touch_trading_state(env):
    bot, api, ledger, *_ = env

    async def boom(*a, **k):
        raise RuntimeError("telegram down")

    api.send_message = boom
    ledger.add_alert("WARN", "X", "y")
    with pytest.raises(RuntimeError):
        await bot.push_alerts()
    assert ledger.get_state("telegram_alert_cursor") is None  # 다음에 다시 보냄
    assert ledger.get_state("halt_state") is None
