"""전략 성향 바꾸기: 설정 파일의 해당 줄만 고치고(주석·다른 값 유지) 트레이더를 다시 시작한다.

    .venv\\Scripts\\python.exe scripts\\set_profile.py aggressive   ← 공격형
    .venv\\Scripts\\python.exe scripts\\set_profile.py default      ← 원래대로

관리자 권한 창에서 실행한다(설정 폴더 쓰기·서비스 재시작).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

# 파일 → 섹션(None = 맨 위) → 키 → 값(TOML 그대로, None이면 줄을 주석 처리)
Profile = dict[str, dict[str | None, dict[str, str | None]]]

PROFILES: dict[str, tuple[str, Profile]] = {
    "aggressive": (
        "공격형: 돌파 매매(직전 20일 최고가 돌파 매수, 직전 10일 최저가 이탈 매도), 시장 흐름 필터 끔, 예산 전부 매수. "
        "손실 중지는 최고점 대비 25%·하루 5%로 넓힘. 백테스트(2015~2026) 수익률 +142%, 최대 낙폭 21.8%",
        {
            "strategy.toml": {
                None: {"version": '"1.1.0a"'},
                "entry": {"rule": '"breakout"', "market_filter": "false"},
                "sizing": {"max_position_pct": '"100"'},
            },
            "risk.toml": {None: {"max_drawdown_pct": '"25"', "daily_realized_loss_limit_pct": '"5"'}},
        },
    ),
    "default": (
        "기본(v1.0.0): 추세 추종 + 시장 흐름 필터, 손실 중지는 금액 한도(최고점 대비 5,000원·하루 2,000원)",
        {
            "strategy.toml": {None: {"version": '"1.0.0"'}, "entry": {"rule": '"trend"', "market_filter": "true"}},
            "risk.toml": {None: {"max_drawdown_pct": None, "daily_realized_loss_limit_pct": None}},
        },
    ),
}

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


def apply_profile(config_dir: Path, name: str) -> list[str]:
    from toss_trader.config import load_config

    summary, profile = PROFILES[name]
    backups: dict[Path, str] = {}
    changed = []
    try:
        for fname, sections in profile.items():
            path = config_dir / fname
            if not path.exists():
                path.write_text((config_dir / fname.replace(".toml", ".example.toml")).read_text(encoding="utf-8"),
                                encoding="utf-8")
            text = path.read_text(encoding="utf-8")
            backups[path] = text
            new = text
            for section, values in sections.items():
                new = set_keys(new, section, values, f"set_profile {name}")
            if new != text:
                path.write_text(new, encoding="utf-8")
                changed.append(fname)
        load_config(config_dir)  # 잘못 고쳤으면 원래대로
    except Exception:
        for path, text in backups.items():
            path.write_text(text, encoding="utf-8")
        raise
    return [summary] + [f"고친 파일: {f}" for f in changed]


def restart_service(base: Path) -> str:
    nssm = base / "tools" / "nssm" / "nssm.exe"
    if sys.platform != "win32" or not nssm.exists():
        return "트레이더를 직접 다시 시작하세요"
    r = subprocess.run([str(nssm), "restart", "toss-trader"], capture_output=True, text=True)
    return "트레이더를 다시 시작했습니다" if r.returncode == 0 else f"재시작 실패(관리자 창인지 확인): {r.stderr.strip()}"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("profile", choices=sorted(PROFILES))
    p.add_argument("--config-dir", default="config")
    p.add_argument("--no-restart", action="store_true")
    args = p.parse_args()
    for line in apply_profile(Path(args.config_dir), args.profile):
        print(line)
    if not args.no_restart:
        print(restart_service(Path(args.config_dir).resolve().parent))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
