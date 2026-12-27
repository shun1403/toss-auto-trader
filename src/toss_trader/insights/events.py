"""이벤트 일정 (계획서 6.7, V2 거부권).

- `config/events.toml`: 최상위 `updated`(마지막 갱신일)와 `[[event]]` 목록.
- 신규 매수 금지: FOMC 결과 발표 당일·전 거래일, `block_new_buy = true`인 일정 당일,
  선물·옵션 동시 만기일(3·6·9·12월 둘째 목요일).
- 월물 옵션 만기일(매월 둘째 목요일)은 코드로 계산해 기록하지만 막지는 않는다.
- 만기일이 휴장일이면 직전 거래일로 당긴다(휴장일은 장 운영 API 값으로 보정).
- `updated`가 45일 넘게 지났으면 V2를 "실패"로 본다(`blocked=None`).
- `events_file_status`: 만료 14일 전부터 미리 알릴 수 있게 남은 날을 계산한다(대시보드 경고·트레이더 알림).
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

EVENT_TYPES = {"FOMC_RESULT", "BOK_RATE", "US_CPI", "US_JOBS", "OPTION_EXPIRY", "QUAD_WITCHING"}
QUAD_MONTHS = {3, 6, 9, 12}


class EventsFileError(ValueError):
    pass


@dataclass(frozen=True)
class Event:
    date: date
    type: str
    block_new_buy: bool
    note: str = ""


@dataclass(frozen=True)
class EventCalendar:
    updated: date
    events: list[Event]


@dataclass(frozen=True)
class EventCheck:
    blocked: bool | None  # None = 일정 파일 노후·없음 → V2 실패
    reasons: list[str] = field(default_factory=list)
    next_event: tuple[date, str] | None = None
    stale: bool = False
    updated: date | None = None


EXPIRY_WARN_DAYS = 14


@dataclass(frozen=True)
class EventsFileStatus:
    level: str  # ok | expiring(곧 만료) | expired(만료 → 신규 매수 막힘) | invalid(읽을 수 없음 → 신규 매수 막힘)
    message: str
    updated: date | None = None
    expires_on: date | None = None  # 이 날까지 유효하다. 다음 날부터 V2 실패
    days_left: int | None = None


def events_file_status(path: Path, today: date, *, max_age_days: int = 45,
                       warn_days: int = EXPIRY_WARN_DAYS) -> EventsFileStatus:
    """이벤트 일정 파일이 유효한지, 며칠 남았는지. `check_events`의 노후 판정과 같은 기준이다."""
    try:
        cal = load_events(path)
    except EventsFileError as e:
        return EventsFileStatus("invalid", f"이벤트 일정 파일을 읽을 수 없어 신규 매수가 막혀 있습니다: {e}")
    expires_on = cal.updated + timedelta(days=max_age_days)
    left = (expires_on - today).days
    if left < 0:
        return EventsFileStatus(
            "expired", f"이벤트 일정 파일이 오래돼 신규 매수가 막혀 있습니다 (마지막 갱신 {cal.updated}, "
                       f"{expires_on}까지 유효했음). config\\events.toml을 갱신하세요.", cal.updated, expires_on, left)
    if left <= warn_days:
        when = "오늘" if left == 0 else f"{left}일 뒤"
        return EventsFileStatus(
            "expiring", f"이벤트 일정 파일이 {when}({expires_on}) 만료됩니다. 그 뒤에는 신규 매수가 막힙니다. "
                        f"config\\events.toml을 갱신하세요 (마지막 갱신 {cal.updated}).", cal.updated, expires_on, left)
    return EventsFileStatus("ok", "", cal.updated, expires_on, left)


def load_events(path: Path) -> EventCalendar:
    try:
        with Path(path).open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise EventsFileError(f"이벤트 파일을 읽을 수 없음: {e}") from e
    updated = data.get("updated")
    if not isinstance(updated, date):
        raise EventsFileError("events.toml에 updated = YYYY-MM-DD 가 필요하다")
    events = []
    for i, raw in enumerate(data.get("event", [])):
        d, t = raw.get("date"), raw.get("type")
        if not isinstance(d, date) or t not in EVENT_TYPES:
            raise EventsFileError(f"{i + 1}번째 event 형식 오류: date={d!r} type={t!r}")
        events.append(Event(d, t, bool(raw.get("block_new_buy", False)), str(raw.get("note", ""))))
    return EventCalendar(updated, sorted(events, key=lambda e: e.date))


def _is_trading_day(d: date, holidays: set[date]) -> bool:
    return d.weekday() < 5 and d not in holidays


def previous_trading_day(d: date, holidays: set[date]) -> date:
    d -= timedelta(days=1)
    while not _is_trading_day(d, holidays):
        d -= timedelta(days=1)
    return d


def option_expiry(year: int, month: int, holidays: set[date] | None = None) -> date:
    holidays = holidays or set()
    first = date(year, month, 1)
    first_thu = first + timedelta(days=(3 - first.weekday()) % 7)
    d = first_thu + timedelta(days=7)
    while not _is_trading_day(d, holidays):
        d -= timedelta(days=1)
    return d


def _computed_events(around: date, holidays: set[date]) -> list[Event]:
    out = []
    for offset in (-1, 0, 1, 2):
        y, m = divmod(around.month - 1 + offset, 12)
        year, month = around.year + y, m + 1
        d = option_expiry(year, month, holidays)
        if month in QUAD_MONTHS:
            out.append(Event(d, "QUAD_WITCHING", True, "선물·옵션 동시 만기일(계산)"))
        else:
            out.append(Event(d, "OPTION_EXPIRY", False, "옵션 만기일(계산)"))
    return out


def check_events(
    cal: EventCalendar, today: date, *, holidays: set[date] | None = None, max_age_days: int = 45
) -> EventCheck:
    holidays = holidays or set()
    if (today - cal.updated).days > max_age_days:
        return EventCheck(None, [f"일정 파일 노후: {cal.updated} 갱신"], stale=True, updated=cal.updated)
    events = cal.events + [
        e for e in _computed_events(today, holidays) if not any(x.date == e.date and x.type == e.type for x in cal.events)
    ]
    reasons = []
    for e in events:
        if e.type == "FOMC_RESULT" and e.block_new_buy:
            if today == e.date:
                reasons.append(f"FOMC_RESULT 당일 ({e.date})")
            elif today == previous_trading_day(e.date, holidays):
                reasons.append(f"FOMC_RESULT 전일 ({e.date})")
        elif e.block_new_buy and today == e.date:
            reasons.append(f"{e.type} 당일 ({e.date})")
    upcoming = sorted((e for e in events if e.date > today and (e.block_new_buy or e.type == "FOMC_RESULT")),
                      key=lambda e: e.date)
    nxt = (upcoming[0].date, upcoming[0].type) if upcoming else None
    return EventCheck(bool(reasons), reasons, nxt, updated=cal.updated)
