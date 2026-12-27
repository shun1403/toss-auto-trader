"""전략 성향(안정형·공격형·보유형). 설정 파일의 해당 줄만 고쳐서 바꾼다(주석·다른 값 유지).

쓰는 곳
- `scripts/set_profile.py <이름>`: 관리자 창에서 직접 바꾸고 트레이더 재시작
- 대시보드 '전략 성향': 페이퍼·관찰 모드에서만. 트레이더가 바꾼 뒤 스스로 재시작한다(NSSM이 다시 띄움)

손실 한도도 함께 바뀌므로 실거래(승인·자동) 모드에서는 웹에서 바꾸지 못한다.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

# 파일 → 섹션(None = 맨 위) → 키 → 값(TOML 그대로, None이면 줄을 주석 처리)
Changes = dict[str, dict[str | None, dict[str, str | None]]]


@dataclass(frozen=True)
class Profile:
    key: str
    label: str
    version: str
    summary: str
    backtest: str  # 매매 방식 비교 백테스트(2015-07 ~ 2026-10, 10만원) 결과
    changes: Changes
    paper_only: bool = False  # 실거래(승인·자동) 모드에서는 고를 수 없다


class ProfileNotAllowed(ValueError):
    """이 모드에서는 고를 수 없는 성향."""


PROFILES: dict[str, Profile] = {
    "stable": Profile(
        "stable", "안정형", "1.0.0",
        "추세 추종(현재가 > 20일 > 60일 평균) + 시장 흐름 필터, 3% 손절·20일선 이탈 매도. 손실 중지 최고점 대비 5,000원·하루 2,000원",
        "+86%, 최대 낙폭 25.6%",
        {
            "strategy.toml": {
                None: {"version": '"1.0.0"'},
                "entry": {"rule": '"trend"', "market_filter": "true"},
                "sizing": {"mode": '"all_in"', "max_position_pct": '"100"'},
                "veto": {"news_veto": "true"},
            },
            "risk.toml": {None: {"max_drawdown_pct": None, "daily_realized_loss_limit_pct": None}},
        },
    ),
    "aggressive": Profile(
        "aggressive", "공격형", "1.1.0a",
        "돌파 매매(직전 20일 최고가 돌파 매수, 직전 10일 최저가 이탈 매도), 시장 흐름 필터 끔. 손실 중지 최고점 대비 25%·하루 5%",
        "+142%, 최대 낙폭 21.8%",
        {
            "strategy.toml": {
                None: {"version": '"1.1.0a"'},
                "entry": {"rule": '"breakout"', "market_filter": "false"},
                "sizing": {"mode": '"all_in"', "max_position_pct": '"100"'},
                "veto": {"news_veto": "true"},
            },
            "risk.toml": {None: {"max_drawdown_pct": '"25"', "daily_realized_loss_limit_pct": '"5"'}},
        },
    ),
    "hold": Profile(
        "hold", "보유형", "1.2.1h",
        "그냥 보유: 바로 예산만큼 사고 전략으로는 팔지 않음. 뉴스 위험은 참고만(백테스트와 같게), 이벤트일·종목 이상만 피함. "
        "손실 중지 최고점 대비 40%(신규 주문 중지, 보유는 유지)",
        "+261%, 최대 낙폭 36.4%",
        {
            "strategy.toml": {
                None: {"version": '"1.2.1h"'},
                "entry": {"rule": '"hold"', "market_filter": "false"},
                "sizing": {"mode": '"all_in"', "max_position_pct": '"100"'},
                "veto": {"news_veto": "false"},
            },
            "risk.toml": {None: {"max_drawdown_pct": '"40"', "daily_realized_loss_limit_pct": '"10"'}},
        },
    ),
    "kelly": Profile(
        "kelly", "하프 켈리형", "1.3.0k",
        "안정형과 같은 조건(추세 + 시장 흐름 필터, 3% 손절·20일선 이탈 매도)으로 사도 되는지 정하고, 얼마나 실을지는 "
        "하프 켈리 목표 비중(변동성이 크면 덜, 최근 1년 수익이 나쁘면 0)으로 정해 허용 폭을 벗어날 때만 주 단위로 맞춘다. "
        "손실 중지는 안정형과 같음(최고점 대비 5,000원·하루 2,000원). 페이퍼 전용",
        "실제 데이터 백테스트 미실행 (docs/KELLY_REBALANCE.md)",
        {
            "strategy.toml": {
                None: {"version": '"1.3.0k"'},
                "entry": {"rule": '"trend"', "market_filter": "true"},
                "sizing": {"mode": '"half_kelly"', "max_position_pct": '"100"'},
                "veto": {"news_veto": "true"},
            },
            "risk.toml": {None: {"max_drawdown_pct": None, "daily_realized_loss_limit_pct": None}},
        },
        paper_only=True,
    ),
}
ALIASES = {"default": "stable", "trend": "stable", "breakout": "aggressive", "c": "hold", "half_kelly": "kelly"}
# 성향 정의가 바뀌어 버전이 오르면, 옛 버전을 쓰던 PC는 업데이트 때 새 정의로 다시 적용한다(migrate_config)
UPGRADES = {"1.2.0h": "hold"}


def resolve(name: str) -> Profile:
    key = ALIASES.get(name.lower(), name.lower())
    if key not in PROFILES:
        raise KeyError(f"알 수 없는 성향: {name} ({'·'.join(PROFILES)})")
    return PROFILES[key]


def current_version(config_dir: Path) -> str:
    path = Path(config_dir) / "strategy.toml"
    try:
        return str(tomllib.loads(path.read_text(encoding="utf-8")).get("version", "1.0.0"))
    except (OSError, tomllib.TOMLDecodeError):
        return "1.0.0"


def current_profile(config_dir: Path) -> str | None:
    """strategy.toml의 version으로 지금 성향을 찾는다. 직접 고친 설정이면 None."""
    version = current_version(config_dir)
    return next((p.key for p in PROFILES.values() if p.version == version), None)


_HEADER = re.compile(r"^\s*\[([^\]]+)\]\s*(#.*)?$")


def _sections(lines: list[str]) -> dict[str | None, tuple[int, int]]:
    """섹션 이름 → (시작 줄, 끝 줄 다음). 맨 위(섹션 없는 부분)는 None."""
    heads = [(i, m.group(1).strip()) for i, line in enumerate(lines) if (m := _HEADER.match(line))]
    out: dict[str | None, tuple[int, int]] = {None: (0, heads[0][0] if heads else len(lines))}
    for n, (i, name) in enumerate(heads):
        out[name] = (i + 1, heads[n + 1][0] if n + 1 < len(heads) else len(lines))
    return out


def set_keys(text: str, section: str | None, values: dict[str, str | None], tag: str) -> str:
    lines = text.splitlines()
    for key, value in values.items():
        secs = _sections(lines)
        pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
        if section not in secs:
            if value is not None:
                lines += ["", f"[{section}]", f"{key} = {value}  # {tag}"]
            continue
        start, end = secs[section]
        hit = next((i for i in range(start, end) if pat.match(lines[i])), None)
        if hit is not None:
            lines[hit] = f"{key} = {value}  # {tag}" if value is not None else f"# {lines[hit].lstrip()}"
        elif value is not None:
            at = end
            while at > start and not lines[at - 1].strip():
                at -= 1
            lines.insert(at, f"{key} = {value}  # {tag}")
    return "\n".join(lines) + "\n"


def configs_for(profile: Profile, strategy=None, risk=None):
    """성향을 적용한 (StrategyConfig, RiskConfig). 파일을 고치지 않는다 — 백테스트 비교용."""
    from toss_trader.config import RiskConfig, StrategyConfig

    def value(raw: str | None):
        return None if raw is None else tomllib.loads(f"v = {raw}")["v"]

    s = (strategy or StrategyConfig()).model_dump()
    for section, values in profile.changes.get("strategy.toml", {}).items():
        (s if section is None else s[section]).update({k: value(v) for k, v in values.items()})
    r = (risk or RiskConfig()).model_dump()
    for section, values in profile.changes.get("risk.toml", {}).items():
        (r if section is None else r[section]).update({k: value(v) for k, v in values.items()})
    return StrategyConfig.model_validate(s), RiskConfig.model_validate(r)


def not_allowed_reason(profile: Profile, mode) -> str | None:
    """이 모드에서 성향을 고를 수 없으면 이유를, 고를 수 있으면 None."""
    from toss_trader.config import Mode

    if profile.paper_only and mode in (Mode.APPROVE, Mode.AUTO):
        return (f"{profile.label}(v{profile.version})은 페이퍼 전용이라 {mode.value} 모드에서는 고를 수 없다. "
                "실거래 허용은 docs/LIVE_READINESS.md의 관문(백테스트 합격, 페이퍼 10거래일)을 통과한 뒤 사용자가 따로 정한다")
    return None


def apply_profile(config_dir: Path, name: str, changes: Changes | None = None, *, mode=None) -> list[str]:
    """설정 파일을 고치고, 고친 설정을 읽어 검증한다. 실패하면 원래대로 되돌리고 예외를 다시 낸다.

    `mode`는 지금 실제로 도는 모드(CLI `mode` 명령 반영). 안 주면 app.toml의 모드로 본다.
    페이퍼 전용 성향을 실거래 모드에서 고르면 파일을 건드리지 않고 `ProfileNotAllowed`.
    """
    from toss_trader.config import load_app_config, load_config

    profile = resolve(name) if changes is None else None
    config_dir = Path(config_dir)
    if profile is not None and profile.paper_only:
        reason = not_allowed_reason(profile, mode if mode is not None else load_app_config(config_dir).mode)
        if reason:
            raise ProfileNotAllowed(reason)
    backups: dict[Path, str] = {}
    changed = []
    try:
        for fname, sections in (changes if changes is not None else profile.changes).items():  # type: ignore[union-attr]
            path = config_dir / fname
            if not path.exists():
                path.write_text((config_dir / fname.replace(".toml", ".example.toml")).read_text(encoding="utf-8"),
                                encoding="utf-8")
            text = path.read_text(encoding="utf-8")
            backups[path] = text
            new = text
            for section, values in sections.items():
                new = set_keys(new, section, values, f"성향 {name}")
            if new != text:
                path.write_text(new, encoding="utf-8")
                changed.append(fname)
        load_config(config_dir)
    except Exception:
        for path, text in backups.items():
            path.write_text(text, encoding="utf-8")
        raise
    head = f"{profile.label}(v{profile.version}): {profile.summary}" if profile else name
    return [head] + [f"고친 파일: {f}" for f in changed]
