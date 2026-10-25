import itertools
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from toss_trader.auth import TokenCache
from toss_trader.broker import TossClient
from toss_trader.checks import AccountSelectionError, render_check, run_check, select_account
from toss_trader.config import RiskConfig
from toss_trader.models import Account

KST = ZoneInfo("Asia/Seoul")


@pytest.fixture
async def client(tmp_path, clock, base_url):
    http = httpx.AsyncClient(base_url=base_url)
    cache = TokenCache(tmp_path / "token.json", "cid", "csecret", http, now=clock)
    yield TossClient(
        http=http, token_cache=cache, clock=clock, wall_clock=clock, sleep=clock.sleep,
        now_kst=lambda: datetime(2026, 11, 2, 10, 0, tzinfo=KST), jitter=lambda: 0.0,
    )
    await http.aclose()


def _mock_api(mock, base_url, *, security_type="ETF", leverage=None, warnings=(), is_open=True):
    issued = itertools.count(1)
    mock.post(f"{base_url}/oauth2/token").mock(
        side_effect=lambda r: httpx.Response(200, json={"access_token": f"secret-tok-{next(issued)}", "expires_in": 86400})
    )
    mock.get(f"{base_url}/api/v1/accounts").mock(
        return_value=httpx.Response(200, json={"result": [
            {"accountSeq": 17, "accountType": "BROKERAGE", "accountNo": "12345678901"},
            {"accountSeq": 18, "accountType": "PENSION", "accountNo": "99999999999"},
        ]})
    )
    mock.get(f"{base_url}/api/v1/holdings").mock(return_value=httpx.Response(200, json={"result": []}))
    mock.get(f"{base_url}/api/v1/prices").mock(
        return_value=httpx.Response(200, json={"result": [{"symbol": "496080", "price": "26105", "tradedValue": "5200000000"}]})
    )
    mock.get(f"{base_url}/api/v1/stocks").mock(
        return_value=httpx.Response(200, json={"result": [
            {"symbol": "496080", "name": "TIGER 코리아밸류업", "securityType": security_type, "leverageFactor": leverage}
        ]})
    )
    mock.get(f"{base_url}/api/v1/stocks/496080/warnings").mock(
        return_value=httpx.Response(200, json={"result": list(warnings)})
    )
    mock.get(f"{base_url}/api/v1/orderbook").mock(
        return_value=httpx.Response(200, json={"result": {
            "symbol": "496080",
            "asks": [{"price": 26110, "quantity": 100}, {"price": 26115, "quantity": 50}],
            "bids": [{"price": 26105, "quantity": 80}],
        }})
    )
    mock.get(f"{base_url}/api/v1/market-calendar/KR").mock(
        return_value=httpx.Response(200, json={"result": [{"date": "2026-11-02", "isOpen": is_open}]})
    )


async def test_check_passes_for_plain_etf(client, base_url):
    with respx.mock() as mock:
        _mock_api(mock, base_url)
        report = await run_check(client, ["496080"], RiskConfig(), today=date(2026, 11, 2))
    assert report.ok
    assert report.account_count == 2
    assert report.brokerage_account_seq == 17
    assert report.holdings_count == 0
    c = report.candidates[0]
    assert (c.price, c.best_ask, c.best_bid) == (26105, 26110, 26105)
    assert c.ok and c.problems == []
    assert report.market_open_today is True
    text = render_check(report)
    assert "secret-tok" not in text
    assert "12345678901" not in text and "99999999999" not in text
    assert "496080" in text


@pytest.mark.parametrize(
    ("kwargs", "problem"),
    [
        ({"security_type": "STOCK"}, "securityType"),
        ({"leverage": "2.0"}, "leverageFactor"),
        ({"warnings": [{"type": "INVESTMENT_WARNING", "message": "투자경고"}]}, "유의사항"),
    ],
)
async def test_check_flags_problems(client, base_url, kwargs, problem):
    with respx.mock() as mock:
        _mock_api(mock, base_url, **kwargs)
        report = await run_check(client, ["496080"], RiskConfig(), today=date(2026, 11, 2))
    assert not report.ok
    assert any(problem in p for p in report.candidates[0].problems)


def test_select_account_prefers_configured_seq():
    accounts = [Account(accountSeq=1, accountType="BROKERAGE"), Account(accountSeq=2, accountType="BROKERAGE")]
    assert select_account(accounts, preferred_seq=2).account_seq == 2
    with pytest.raises(AccountSelectionError):
        select_account(accounts)  # 여러 개면 명시해야 함
    with pytest.raises(AccountSelectionError):
        select_account(accounts, preferred_seq=3)
    with pytest.raises(AccountSelectionError):
        select_account([Account(accountSeq=5, accountType="PENSION")])
