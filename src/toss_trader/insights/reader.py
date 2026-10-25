"""트레이더용 분석 결과 읽기 (Task 6-4).

`state/insights/{kind}-YYYYMMDD.json`을 읽고 최신성을 검사한다.
생성 시각이 `max_age_min`을 넘었거나, 날짜가 다르거나, 파일이 깨졌으면 "실패"로 본다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

FUTURE_TOLERANCE_SEC = 120


class InsightStatus(StrEnum):
    OK = "OK"
    STALE = "STALE"
    MISSING = "MISSING"
    INVALID = "INVALID"


@dataclass(frozen=True)
class InsightRead:
    status: InsightStatus
    data: dict[str, Any] | None
    path: Path
    age_min: float | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status is InsightStatus.OK


def insight_path(insights_dir: Path, kind: str, day: date) -> Path:
    return Path(insights_dir) / f"{kind}-{day.strftime('%Y%m%d')}.json"


def read_insight(insights_dir: Path, kind: str, day: date, *, now: datetime, max_age_min: float) -> InsightRead:
    path = insight_path(insights_dir, kind, day)
    if not path.exists():
        return InsightRead(InsightStatus.MISSING, None, path, reason="파일 없음")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        generated_at = datetime.fromisoformat(data["generated_at"])
        if generated_at.tzinfo is None:
            raise ValueError("generated_at에 시간대가 없음")
    except (ValueError, KeyError, TypeError) as e:
        return InsightRead(InsightStatus.INVALID, None, path, reason=f"형식 오류: {type(e).__name__}")
    if data.get("date") != day.isoformat():
        return InsightRead(InsightStatus.INVALID, None, path, reason=f"날짜 불일치 {data.get('date')}")
    age_min = (now - generated_at).total_seconds() / 60
    if age_min * 60 < -FUTURE_TOLERANCE_SEC:
        return InsightRead(InsightStatus.INVALID, None, path, age_min, reason="생성 시각이 미래")
    if age_min > max_age_min:
        return InsightRead(InsightStatus.STALE, data, path, age_min, reason=f"{age_min:.1f}분 경과")
    return InsightRead(InsightStatus.OK, data, path, age_min)


def write_insight(insights_dir: Path, kind: str, day: date, payload: dict[str, Any]) -> Path:
    """원자적으로 저장한다(쓰는 도중 트레이더가 반쯤 쓴 파일을 읽지 않도록)."""
    path = insight_path(insights_dir, kind, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)
    return path
