"""설정 로더.

- 일반 설정은 `config/*.toml`에서 읽는다. 파일이 없으면 코드 기본값(= 예시 파일 값)을 쓴다.
- 비밀값은 `secrets.env`(또는 환경변수)에서만 읽고 `SecretStr`로 감싼다.
- 알 수 없는 키는 거부한다(오타가 조용히 기본값으로 바뀌는 것을 막기 위함).
"""

from __future__ import annotations

import os
import sys
import tomllib
from collections.abc import Iterable
from datetime import datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

KST_TZ_NAME = "Asia/Seoul"


class Mode(StrEnum):
    OBSERVE = "observe"
    PAPER = "paper"
    APPROVE = "approve"
    AUTO = "auto"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------- risk (7.2)


class RiskConfig(_Strict):
    initial_capital_krw: int = 100_000
    cash_reserve_krw: int = 20_000
    max_symbols_held: int = 1
    daily_realized_loss_limit_krw: int = 2_000
    max_drawdown_krw: int = 5_000
    max_open_buy_orders: int = 1
    max_orders_per_day: int = 20  # 15분마다 판단하면 미체결 매수를 다시 내는 만큼 늘어난다
    allowed_order_types: list[str] = Field(default_factory=lambda: ["LIMIT"])
    allowed_security_types: list[str] = Field(default_factory=lambda: ["ETF"])
    allowed_leverage_factor: list[Decimal | None] = Field(default_factory=lambda: [None, Decimal("1.0")])
    whitelist: list[str] = Field(default_factory=lambda: ["496080"])
    price_max_age_sec: int = 15
    trading_window_start: time = time(9, 10)
    trading_window_end: time = time(15, 15)
    limit_price_max_deviation_pct: Decimal = Decimal("1.0")
    insight_max_age_min: int = 30
    max_order_attempts_per_minute: int = 3
    # 서버 시계와 이 PC 시계의 허용 오차(초). 넘으면 매수 중지. 서버 Date 헤더가 초 단위라 측정에 ±1초 오차가 있고,
    # 15분 간격 판단에는 몇 초 차이가 영향이 없어 5초로 둔다. PC 시간 동기화는 install_windows.ps1이 설정한다.
    max_clock_skew_sec: Decimal = Decimal("5")
    # 비율 한도(선택). 설정하면 위의 금액 한도 대신 '최고점 평가자산 × 비율'을 쓴다.
    # 금액 한도는 계좌가 커질수록 비율로 점점 빡빡해지므로, 전략 v1.1.0부터 비율 한도를 검토한다.
    max_drawdown_pct: Decimal | None = None
    daily_realized_loss_limit_pct: Decimal | None = None

    def drawdown_limit_krw(self, peak_equity: int) -> int:
        if self.max_drawdown_pct is None:
            return self.max_drawdown_krw
        return int(Decimal(peak_equity) * self.max_drawdown_pct / 100)

    def daily_loss_limit_krw(self, peak_equity: int) -> int:
        if self.daily_realized_loss_limit_pct is None:
            return self.daily_realized_loss_limit_krw
        return int(Decimal(peak_equity) * self.daily_realized_loss_limit_pct / 100)

    @field_validator("allowed_leverage_factor", mode="before")
    @classmethod
    def _parse_null(cls, v: Any) -> Any:
        # TOML에는 null이 없으므로 문자열 "null"을 None으로 받는다.
        if isinstance(v, list):
            return [None if (isinstance(x, str) and x.lower() == "null") else x for x in v]
        return v

    @field_validator("allowed_order_types")
    @classmethod
    def _only_limit(cls, v: list[str]) -> list[str]:
        if set(v) != {"LIMIT"}:
            raise ValueError("allowed_order_types는 LIMIT만 허용한다 (시장가는 별도 승인 전까지 금지)")
        return v

    @field_validator("allowed_leverage_factor")
    @classmethod
    def _no_leverage(cls, v: list[Decimal | None]) -> list[Decimal | None]:
        for f in v:
            if f is not None and f != Decimal("1"):
                raise ValueError("레버리지/인버스 ETF는 허용하지 않는다")
        return v

    @model_validator(mode="after")
    def _sane(self) -> RiskConfig:
        positive = (
            "initial_capital_krw",
            "daily_realized_loss_limit_krw",
            "max_drawdown_krw",
            "max_orders_per_day",
            "price_max_age_sec",
            "insight_max_age_min",
            "max_clock_skew_sec",
        )
        for name in positive:
            if getattr(self, name) <= 0:
                raise ValueError(f"{name}는 0보다 커야 한다")
        if not 0 <= self.cash_reserve_krw < self.initial_capital_krw:
            raise ValueError("cash_reserve_krw는 0 이상, 초기금 미만이어야 한다")
        for name in ("max_drawdown_pct", "daily_realized_loss_limit_pct"):
            v = getattr(self, name)
            if v is not None and not Decimal("0") < v <= Decimal("50"):
                raise ValueError(f"{name}는 0 초과 50 이하(%)여야 한다")
        if self.trading_window_start >= self.trading_window_end:
            raise ValueError("거래 시간창 시작이 종료보다 늦다")
        if not self.whitelist:
            raise ValueError("whitelist가 비어 있다")
        return self


# ---------------------------------------------------------------- strategy (6.3)

EvidenceStatus = Literal["active", "shadow"]


class TrendRule(_Strict):
    ma_short: int = 20
    ma_long: int = 60


class EntryRule(_Strict):
    """매수·매도 방식. trend = 추세 추종(v1.0.0), breakout = 돌파 매매(직전 N일 최고가 돌파 매수, 직전 M일 최저가 이탈 매도),
    hold = 그냥 보유(거부권만 피해서 사고, 전략으로는 팔지 않음)."""

    rule: Literal["trend", "breakout", "hold"] = "trend"
    breakout_high_days: int = 20
    breakout_exit_low_days: int = 10
    market_filter: bool = True  # L2 시장 흐름을 매수 조건에 넣을지(끄면 참고로만 표시)

    @model_validator(mode="after")
    def _check(self) -> EntryRule:
        for name in ("breakout_high_days", "breakout_exit_low_days"):
            if not 5 <= getattr(self, name) <= 120:
                raise ValueError(f"{name}는 5~120일")
        return self


class KospiRegimeRule(_Strict):
    status: EvidenceStatus = "active"
    ma: int = 60


class FlowRule(_Strict):
    status: EvidenceStatus = "active"
    window_days: int = 5
    lookback_days: int = 250
    min_percentile: Decimal = Decimal("10")


class OverseasRule(_Strict):
    status: EvidenceStatus = "active"
    symbol: str = "SPY"
    min_return_pct: Decimal = Decimal("-2.0")


class FxRule(_Strict):
    status: EvidenceStatus = "shadow"
    window_days: int = 5
    max_rise_pct: Decimal = Decimal("1.5")
    min_history_days: int = 60


class VolatilityRule(_Strict):
    status: EvidenceStatus = "active"
    window_days: int = 20
    lookback_days: int = 250
    max_percentile: Decimal = Decimal("90")


class MarketRules(_Strict):
    kospi_regime: KospiRegimeRule = KospiRegimeRule()
    flow: FlowRule = FlowRule()
    overseas: OverseasRule = OverseasRule()
    fx: FxRule = FxRule()
    volatility: VolatilityRule = VolatilityRule()
    min_pass_ratio: Decimal = Decimal("0.75")
    min_active_for_ratio: int = 4


class ForecastRule(_Strict):
    status: EvidenceStatus = "shadow"
    model_size: str = "123M"
    horizon_days: int = 5
    min_median_edge_pct: Decimal = Decimal("0.5")
    min_q10_return_pct: Decimal = Decimal("-3.0")


class VetoRules(_Strict):
    news_block_level: Literal["HIGH"] = "HIGH"
    news_veto: bool = True  # false면 뉴스 위험은 참고로만 표시(보유형: 백테스트도 뉴스 없이 계산)
    events_file_max_age_days: int = 45


class ExitRules(_Strict):
    stop_loss_pct: Decimal = Decimal("3.0")
    exit_below_ma_short: bool = True
    forecast_exit_status: EvidenceStatus = "shadow"
    forecast_exit_consecutive_days: int = 2


class Freshness(_Strict):
    """분석 결과 유효시간(분). 예측은 risk.insight_max_age_min(30분)을 쓴다.

    계획서 타임라인상 15:00 판단 때 market_job(14:30)은 30분, news_job(14:25)은 35분이 지나 있으므로
    시장·뉴스에는 여유를 둔다.
    """

    market_max_age_min: int = 45
    news_max_age_min: int = 60


SizingMode = Literal["all_in", "half_kelly"]
# 실거래(approve·auto) 모드에서 쓸 수 없는 비중 방식. 여기서 빼려면 docs/LIVE_READINESS.md의 관문
# (백테스트 합격, 페이퍼 10거래일)을 통과한 뒤 사용자가 결정하고 코드로 바꾼다 — 설정값으로는 못 푼다.
PAPER_ONLY_SIZING_MODES: frozenset[str] = frozenset({"half_kelly"})


class Sizing(_Strict):
    """비중. mode = all_in: 살 때 예산 전부(상한 max_position_pct), 전량 매수·전량 매도.
    mode = half_kelly: [kelly]로 목표 비중을 정하고 [rebalance]로 그 비중에 맞춘다(페이퍼 전용).

    max_position_pct는 두 방식 모두의 비중 상한이다(평가자산 대비 %).
    """

    mode: SizingMode = "all_in"
    max_position_pct: Decimal = Decimal("100")

    @field_validator("max_position_pct")
    @classmethod
    def _range(cls, v: Decimal) -> Decimal:
        if not Decimal("1") <= v <= Decimal("100"):
            raise ValueError("max_position_pct는 1~100")
        return v


class KellyRule(_Strict):
    """켈리 목표 비중(sizing.py). w = multiplier × (기대 초과수익 ÷ 수익률 분산), 0 ~ 상한으로 자른다.

    기대 초과수익(하루) = min(shrinkage × (표본 평균 − 무위험), 상한). 표본 평균은 오차가 커서
    그대로 쓰지 않는다(docs/KELLY_REBALANCE.md).
    """

    multiplier: Decimal = Decimal("0.5")  # 켈리 배수. 0.5 = 하프 켈리
    max_weight_pct: Decimal = Decimal("100")  # 목표 비중 상한(%). sizing.max_position_pct와 둘 중 작은 쪽을 쓴다
    mean_window_days: int = 250  # 기대 수익 추정 창(거래일, D-1까지)
    var_window_days: int = 60  # 분산 추정 창(거래일, D-1까지)
    min_samples: int = 60  # 수익률 표본이 이보다 적으면 목표 비중 0
    risk_free_pct: Decimal = Decimal("2.5")  # 연 무위험 수익률(%)
    shrinkage: Decimal = Decimal("0.5")  # 표본 초과수익에 곱하는 축소 계수(0 = 전혀 안 믿음, 1 = 그대로)
    max_excess_return_pct: Decimal = Decimal("6")  # 연 기대 초과수익 상한(%)
    use_forecast: bool = False  # true면 Timestral 중앙값이 더 낮을 때 그 값을 쓴다(비중을 줄이는 쪽으로만)

    @model_validator(mode="after")
    def _check(self) -> KellyRule:
        if not Decimal("0") < self.multiplier <= Decimal("1"):
            raise ValueError("kelly.multiplier는 0 초과 1 이하(1 초과는 풀 켈리보다 큰 베팅)")
        if not Decimal("1") <= self.max_weight_pct <= Decimal("100"):
            raise ValueError("kelly.max_weight_pct는 1~100(레버리지 없음)")
        if not 20 <= self.var_window_days <= self.mean_window_days <= 750:
            raise ValueError("20 ≤ kelly.var_window_days ≤ kelly.mean_window_days ≤ 750")
        if not 20 <= self.min_samples <= self.mean_window_days:
            raise ValueError("20 ≤ kelly.min_samples ≤ kelly.mean_window_days")
        if not Decimal("0") <= self.risk_free_pct <= Decimal("20"):
            raise ValueError("kelly.risk_free_pct는 0~20")
        if not Decimal("0") <= self.shrinkage <= Decimal("1"):
            raise ValueError("kelly.shrinkage는 0~1")
        if not Decimal("0") < self.max_excess_return_pct <= Decimal("30"):
            raise ValueError("kelly.max_excess_return_pct는 0 초과 30 이하")
        return self


class RebalanceRule(_Strict):
    """리밸런싱(sizing.py). 현재 비중이 목표에서 허용 폭 이상 벗어나면 정수 주로 맞춘다."""

    band_pct: Decimal = Decimal("10")  # 허용 폭(%p). 한 주의 비중보다 작으면 한 주 비중이 폭이 된다
    min_interval_days: int = 5  # 마지막 체결 뒤 이 일수(달력일) 안에는 비중을 늘리지 않는다(줄이는 것은 바로)
    min_trade_krw: int = 10_000  # 이보다 작은 금액의 거래는 하지 않는다(목표 0으로 전량 정리는 예외)

    @model_validator(mode="after")
    def _check(self) -> RebalanceRule:
        if not Decimal("1") <= self.band_pct <= Decimal("50"):
            raise ValueError("rebalance.band_pct는 1~50")
        if not 0 <= self.min_interval_days <= 60:
            raise ValueError("rebalance.min_interval_days는 0~60")
        if self.min_trade_krw < 0:
            raise ValueError("rebalance.min_trade_krw는 0 이상")
        return self


class Schedule(_Strict):
    """하루 판단 시각들.

    우선순위: `decision_times`(직접 지정) → `decision_every_min`(first~last 사이 일정 간격) → `decision_time` 한 번.
    기본은 09:15부터 15:00까지 15분마다(장 시작 직후 09:00~09:10 급변 구간과 15:20 이후 동시호가는 피한다).
    """

    decision_time: time = time(15, 0)
    decision_times: list[time] = Field(default_factory=list)
    decision_every_min: int = 15  # 0이면 간격 판단 끔
    first_decision: time = time(9, 15)
    last_decision: time = time(15, 0)
    approval_window_min: int = 10  # 판단마다 승인 대기 시간(분). approval_deadline을 넘지 않는다
    approval_deadline: time = time(15, 10)  # 하루 마지막 승인 마감
    cancel_open_orders_time: time = time(15, 15)

    @model_validator(mode="after")
    def _check(self) -> Schedule:
        if self.decision_every_min and not 15 <= self.decision_every_min <= 120:
            raise ValueError("decision_every_min은 0(끔) 또는 15~120분")
        if self.first_decision > self.last_decision:
            raise ValueError("first_decision이 last_decision보다 늦다")
        cycles = self.cycles()
        if len(set(cycles)) != len(cycles):
            raise ValueError("decision_times에 같은 시각이 두 번 있다")
        if not 1 <= self.approval_window_min <= 60:
            raise ValueError("approval_window_min은 1~60분")
        if cycles[-1] > self.approval_deadline or self.approval_deadline >= self.cancel_open_orders_time:
            raise ValueError("판단 시각 ≤ approval_deadline < cancel_open_orders_time 이어야 한다")
        if cycles[0] < time(9, 10):
            raise ValueError("첫 판단은 09:10 이후(거래 시간창 시작)")
        for a, b in zip(cycles, cycles[1:]):
            if _minutes(b) - _minutes(a) < 15:
                raise ValueError(f"판단 간격은 15분 이상: {a:%H:%M} → {b:%H:%M}")
        return self

    def cycles(self) -> list[time]:
        if self.decision_times:
            return sorted(self.decision_times)
        if self.decision_every_min:
            start, end = _minutes(self.first_decision), _minutes(self.last_decision)
            return [time(m // 60, m % 60) for m in range(start, end + 1, self.decision_every_min)]
        return [self.decision_time]

    def approval_deadline_for(self, created: datetime) -> datetime:
        """그 판단에서 나온 승인 요청의 마감: 요청 + approval_window_min, 단 하루 마감을 넘지 않는다."""
        day_end = datetime.combine(created.date(), self.approval_deadline, tzinfo=created.tzinfo)
        return min(created + timedelta(minutes=self.approval_window_min), day_end)


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


class StrategyConfig(_Strict):
    version: str = "1.0.0"
    entry: EntryRule = EntryRule()
    trend: TrendRule = TrendRule()
    market: MarketRules = MarketRules()
    forecast: ForecastRule = ForecastRule()
    veto: VetoRules = VetoRules()
    exit: ExitRules = ExitRules()
    sizing: Sizing = Sizing()
    kelly: KellyRule = KellyRule()
    rebalance: RebalanceRule = RebalanceRule()
    freshness: Freshness = Freshness()
    schedule: Schedule = Schedule()

    @property
    def paper_only(self) -> bool:
        """실거래(approve·auto) 모드에서 쓸 수 없는 전략인지."""
        return self.sizing.mode in PAPER_ONLY_SIZING_MODES


# ---------------------------------------------------------------- news (6.5)


class LlmConfig(_Strict):
    provider: Literal["claude", "mistral"] = "claude"
    model: str = "claude-haiku-5-5"
    effort: Literal["low", "medium", "high"] = "low"  # Claude 전용
    max_tokens: int = 4096
    timeout_sec: float = 60.0


class NewsConfig(_Strict):
    source: Literal["auto", "naver", "google_rss"] = "auto"  # auto: 네이버 키가 있으면 네이버, 없으면 구글 뉴스 RSS
    market_keywords: list[str] = Field(
        default_factory=lambda: ["코스피", "증시", "외국인 순매도", "기준금리", "환율", "FOMC", "밸류업"]
    )
    constituent_keywords: list[str] = Field(default_factory=list)
    per_keyword: int = 100
    lookback_hours: int = 24
    title_similarity: float = 0.9
    max_articles_for_llm: int = 300
    llm: LlmConfig = LlmConfig()

    @property
    def keywords(self) -> list[str]:
        return list(dict.fromkeys([*self.market_keywords, *self.constituent_keywords]))


# ---------------------------------------------------------------- app


def _default_secrets_file() -> Path:
    if sys.platform == "win32":
        return Path(r"C:\ProgramData\toss-trader\secrets.env")
    return Path.home() / ".config" / "toss-trader" / "secrets.env"


class PathsConfig(_Strict):
    base_dir: Path = Path(".")
    secrets_file: Path = Field(default_factory=_default_secrets_file)

    @property
    def state_dir(self) -> Path:
        return self.base_dir / "state"

    @property
    def logs_dir(self) -> Path:
        return self.base_dir / "logs"

    @property
    def reports_dir(self) -> Path:
        return self.base_dir / "reports"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "trader.sqlite3"

    @property
    def token_path(self) -> Path:
        # state\는 대시보드(로그온 사용자)도 쓰므로 토큰은 trader·관리자만 접근하는 하위 폴더에 둔다
        return self.state_dir / "private" / "token.json"

    @property
    def kill_file(self) -> Path:
        return self.state_dir / "KILL"

    @property
    def live_armed_file(self) -> Path:
        return self.state_dir / "LIVE_ARMED"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "trader.lock"

    @property
    def insights_dir(self) -> Path:
        return self.state_dir / "insights"


class ApiConfig(_Strict):
    base_url: str = "https://openapi.tossinvest.com"
    ws_url: str = "wss://openapi-ws.tossinvest.com/ws/v1"
    timeout_sec: float = 10.0


class AppConfig(_Strict):
    mode: Mode = Mode.OBSERVE
    live_trading: bool = False
    log_level: str = "INFO"
    paths: PathsConfig = PathsConfig()
    api: ApiConfig = ApiConfig()


# ---------------------------------------------------------------- 묶음 로더


class Config(_Strict):
    app: AppConfig = AppConfig()
    risk: RiskConfig = RiskConfig()
    strategy: StrategyConfig = StrategyConfig()
    news: NewsConfig = NewsConfig()


def paper_only_block_reason(strategy: StrategyConfig, mode: Mode) -> str | None:
    """페이퍼 전용 전략을 실거래 모드에서 쓰려 하면 거부 이유를, 아니면 None을 돌려준다.

    설정을 읽을 때 막지 않고(그러면 긴급정지·상태 확인 CLI까지 못 쓴다) 쓰는 곳에서 막는다:
    성향 선택(profiles.apply_profile), 모드 전환(control `mode approve`), 매수 판단·주문(evidence, main).
    """
    if strategy.paper_only and mode in (Mode.APPROVE, Mode.AUTO):
        return (f"비중 방식 {strategy.sizing.mode}(전략 v{strategy.version})는 페이퍼 전용이다 — {mode.value} 모드에서는 "
                "쓸 수 없다. 실거래 허용은 docs/LIVE_READINESS.md의 관문(백테스트 합격, 페이퍼 10거래일)을 통과한 뒤 "
                "사용자가 따로 정한다")
    return None


_SECTIONS: dict[str, type[_Strict]] = {
    "app": AppConfig,
    "risk": RiskConfig,
    "strategy": StrategyConfig,
    "news": NewsConfig,
}


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        return tomllib.load(f)


def load_app_config(config_dir: Path | str = "config") -> AppConfig:
    """app.toml만 읽는다(다른 설정 파일이 잘못돼 있어도 모드를 알 수 있게)."""
    path = Path(config_dir) / "app.toml"
    return AppConfig.model_validate(_read_toml(path)) if path.exists() else AppConfig()


def load_config(config_dir: Path | str = "config", *, use_examples: bool = False) -> Config:
    """`config_dir/{app,risk,strategy,news}.toml`을 읽는다.

    `use_examples=True`면 `*.example.toml`을 읽는다(테스트·초기 점검용).
    """
    config_dir = Path(config_dir)
    parts: dict[str, Any] = {}
    for name, model in _SECTIONS.items():
        fname = f"{name}.example.toml" if use_examples else f"{name}.toml"
        path = config_dir / fname
        parts[name] = model.model_validate(_read_toml(path)) if path.exists() else model()
    return Config(**parts)


# ---------------------------------------------------------------- secrets


class MissingSecretsError(RuntimeError):
    def __init__(self, missing: Iterable[str], source: Path):
        self.missing = list(missing)
        self.source = source
        super().__init__(
            f"필수 비밀값이 없습니다: {', '.join(self.missing)}. "
            f"{source} 파일이나 환경변수에 설정하세요 (값은 출력하지 않음)."
        )


class Secrets(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=True)

    TOSS_CLIENT_ID: SecretStr | None = None
    TOSS_CLIENT_SECRET: SecretStr | None = None
    TOSS_ACCOUNT_SEQ: str | None = None
    NAVER_CLIENT_ID: SecretStr | None = None
    NAVER_CLIENT_SECRET: SecretStr | None = None
    LLM_API_KEY: SecretStr | None = None
    TELEGRAM_BOT_TOKEN: SecretStr | None = None
    TELEGRAM_CHAT_ID: SecretStr | None = None


TRADER_SECRETS = ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET")
NEWS_SECRETS = ("LLM_API_KEY",)  # 네이버 키는 선택(없으면 구글 뉴스 RSS)


def load_secrets(env_file: Path | str | None = None, required: Iterable[str] = TRADER_SECRETS) -> Secrets:
    """비밀값을 읽고, `required` 중 빠진 것이 있으면 `MissingSecretsError`.

    로드된 비밀값은 로그 마스킹 대상으로 자동 등록된다.
    """
    if env_file is None:
        env_file = os.environ.get("TOSS_TRADER_SECRETS_FILE") or _default_secrets_file()
    env_file = Path(env_file)
    secrets = Secrets(_env_file=env_file if env_file.exists() else None, _env_file_encoding="utf-8")
    missing = [k for k in required if not _has_value(getattr(secrets, k))]
    if missing:
        raise MissingSecretsError(missing, env_file)

    from toss_trader.logsetup import register_secret

    for name in Secrets.model_fields:
        value = getattr(secrets, name)
        if isinstance(value, SecretStr):
            register_secret(value.get_secret_value())
    return secrets


def _has_value(v: SecretStr | str | None) -> bool:
    if v is None:
        return False
    raw = v.get_secret_value() if isinstance(v, SecretStr) else v
    return bool(raw.strip())


def mask_account(value: str | int | None) -> str:
    """계좌번호류는 끝 2자리만 남긴다."""
    if value is None:
        return ""
    s = str(value)
    if len(s) <= 2:
        return "*" * len(s)
    return "*" * (len(s) - 2) + s[-2:]
