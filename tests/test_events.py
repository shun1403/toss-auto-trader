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


# ---------------------------------------------------------------- 만료 예고 (14일 전부터) · 저장소 일정 파일


def test_events_file_status_levels(tmp_path):
    from toss_trader.insights.events import events_file_status

    p = write(tmp_path, "", updated="2026-12-27")  # 45일 → 2027-02-10까지 유효
    ok = events_file_status(p, date(2027, 1, 26), max_age_days=45)  # 15일 전: 아직 조용
    assert (ok.level, ok.days_left, ok.expires_on, ok.message) == ("ok", 15, date(2027, 2, 10), "")
    soon = events_file_status(p, date(2027, 1, 27), max_age_days=45)  # 14일 전부터 경고
    assert soon.level == "expiring" and soon.days_left == 14 and "14일 뒤(2027-02-10) 만료" in soon.message
    last = events_file_status(p, date(2027, 2, 10), max_age_days=45)
    assert last.level == "expiring" and last.days_left == 0 and "오늘" in last.message
    assert check_events(load_events(p), date(2027, 2, 10)).blocked is False  # 마지막 날까지는 매수 판단 정상
    gone = events_file_status(p, date(2027, 2, 11), max_age_days=45)
    assert gone.level == "expired" and gone.days_left == -1 and "신규 매수가 막혀" in gone.message
    assert check_events(load_events(p), date(2027, 2, 11)).blocked is None  # 같은 날부터 V2 실패 — 기준이 같다
    missing = events_file_status(tmp_path / "none.toml", date(2027, 1, 1))
    assert missing.level == "invalid" and "신규 매수가 막혀" in missing.message


def test_repository_events_file_is_current_and_sourced():
    """저장소의 일정 파일: 형식이 맞고, 갱신일이 최신이며, 넣은 일정마다 출처가 note에 있다."""
    from pathlib import Path

    from toss_trader.insights.events import events_file_status

    path = Path(__file__).resolve().parents[1] / "config" / "events.toml"
    cal = load_events(path)
    assert cal.updated >= date(2026, 12, 27)
    assert events_file_status(path, cal.updated).level == "ok"
    assert cal.events, "일정이 비어 있다"
    for e in cal.events:
        assert "출처:" in e.note, e
    by_type = {t: [e.date for e in cal.events if e.type == t] for t in ("FOMC_RESULT", "BOK_RATE", "US_CPI", "US_JOBS")}
    assert date(2027, 1, 28) in by_type["FOMC_RESULT"]  # 미국 1/26~27 → 한국 시간 1/28 새벽
    assert {date(2027, 1, 14), date(2027, 2, 25)} <= set(by_type["BOK_RATE"])
    assert {date(2027, 1, 13), date(2027, 2, 11)} <= set(by_type["US_CPI"])
    assert {date(2027, 1, 8), date(2027, 2, 5)} <= set(by_type["US_JOBS"])
    # 매수 금지일: FOMC 결과 당일·전 거래일, 금통위 당일. 미국 CPI·고용은 기록만(지금까지와 같은 매수 규칙)
    assert check_events(cal, date(2027, 1, 27)).blocked and check_events(cal, date(2027, 1, 28)).blocked
    assert check_events(cal, date(2027, 1, 14)).blocked
    # 2/25 금통위는 이 파일의 유효기간(갱신 뒤 45일 = 2/10) 밖이다. 그 전에 다시 갱신해야 하며, 일정 자체는 들어 있다
    assert check_events(cal, date(2027, 2, 25)).blocked is None
    assert check_events(cal, date(2027, 2, 25), max_age_days=90).blocked
    assert not check_events(cal, date(2027, 1, 13)).blocked and not check_events(cal, date(2027, 1, 8)).blocked
    assert check_events(cal, date(2026, 12, 28)).blocked is False  # 오늘 기준으로 더는 '노후'가 아니다
