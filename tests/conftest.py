from __future__ import annotations

import pytest

BASE = "https://openapi.tossinvest.test"


class FakeClock:
    """테스트용 시계. sleep을 호출하면 시간이 그만큼 흐른다."""

    def __init__(self, start: float = 1_800_000_000.0):
        self.t = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)
        self.t += max(sec, 0)

    def advance(self, sec: float) -> None:
        self.t += sec


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def base_url() -> str:
    return BASE
