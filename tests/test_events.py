from datetime import date

import pytest

from toss_trader.insights.events import (
    EventsFileError,
    check_events,
    load_events,
    option_expiry,
)


def write(tmp_path, body, updated="2026-10-20"):
    p = tmp_path / "events.toml"
    p.write_text(f'updated = {updated}\n{body}', encoding="utf-8")
    return p


FOMC = '''
[[event]]
date = 2026-11-05
type = "FOMC_RESULT"
block_new_buy = true
note = "x"

[[event]]
date = 2026-11-20
type = "BOK_RATE"
block_new_buy = true

[[event]]
date = 2026-11-12
type = "US_CPI"
block_new_buy = false
'''


def test_option_expiry_second_thursday_and_holiday_shift():
    assert option_expiry(2026, 11) == date(2026, 11, 12)
    assert option_expiry(2026, 12) == date(2026, 12, 10)
    assert option_expiry(2026, 11, holidays={date(2026, 11, 12)}) == date(2026, 11, 11)


def test_fomc_blocks_day_and_previous_trading_day(tmp_path):
    ev = load_events(write(tmp_path, FOMC))
    assert check_events(ev, date(2026, 11, 5)).blocked
    r = check_events(ev, date(2026, 11, 4))
    assert r.blocked and "FOMC_RESULT" in r.reasons[0]
    assert not check_events(ev, date(2026, 11, 3)).blocked


def test_fomc_previous_day_skips_weekend(tmp_path):
    body = '[[event]]\ndate = 2026-11-09\ntype = "FOMC_RESULT"\nblock_new_buy = true\n'
    ev = load_events(write(tmp_path, body))
    assert check_events(ev, date(2026, 11, 6)).blocked  # 금요일 = 월요일 발표의 전 거래일


def test_bok_and_quad_witching_block_but_monthly_expiry_and_cpi_do_not(tmp_path):
    ev = load_events(write(tmp_path, FOMC))
    assert check_events(ev, date(2026, 11, 20)).blocked
    assert not check_events(ev, date(2026, 11, 12)).blocked  # 월물 만기 + CPI(block false)
    ev = load_events(write(tmp_path, FOMC, updated="2026-11-30"))
    r = check_events(ev, date(2026, 12, 10))
    assert r.blocked and any("QUAD_WITCHING" in x for x in r.reasons)


def test_next_event_reported(tmp_path):
    ev = load_events(write(tmp_path, FOMC))
    r = check_events(ev, date(2026, 11, 3))
    assert r.next_event == (date(2026, 11, 5), "FOMC_RESULT")


def test_stale_file_fails(tmp_path):
    ev = load_events(write(tmp_path, FOMC, updated="2026-09-01"))
    r = check_events(ev, date(2026, 11, 3), max_age_days=45)
    assert r.blocked is None and r.stale


@pytest.mark.parametrize(
    "body",
    ['[[event]]\ndate = 2026-11-05\ntype = "PARTY"\nblock_new_buy = true\n', "[[event]]\ntype = \"BOK_RATE\"\n"],
)
def test_invalid_file_raises(tmp_path, body):
    with pytest.raises(EventsFileError):
        load_events(write(tmp_path, body))


def test_missing_updated_raises(tmp_path):
    p = tmp_path / "events.toml"
    p.write_text(FOMC, encoding="utf-8")
    with pytest.raises(EventsFileError):
        load_events(p)


def test_repo_events_file_is_valid():
    from pathlib import Path

    ev = load_events(Path(__file__).resolve().parents[1] / "config" / "events.toml")
    assert ev.updated is not None
