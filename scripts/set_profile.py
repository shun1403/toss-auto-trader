"""전략 성향 바꾸기: 설정 파일의 해당 줄만 고치고(주석·다른 값 유지) 트레이더를 다시 시작한다.

    .venv\\Scripts\\python.exe scripts\\set_profile.py stable       ← 안정형 (v1.0.0 추세 추종, default도 같음)
    .venv\\Scripts\\python.exe scripts\\set_profile.py aggressive   ← 공격형 (v1.1.0a 돌파 매매)
    .venv\\Scripts\\python.exe scripts\\set_profile.py hold         ← 보유형 (v1.2.1h 그냥 보유)

관리자 권한 창에서 실행한다(설정 폴더 쓰기·서비스 재시작). 페이퍼·관찰 모드에서는 대시보드에서도 바꿀 수 있다.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from toss_trader.profiles import ALIASES, PROFILES, apply_profile, set_keys  # noqa: F401  (set_keys: 테스트용 재노출)


def restart_service(base: Path) -> str:
    nssm = base / "tools" / "nssm" / "nssm.exe"
    if sys.platform != "win32" or not nssm.exists():
        return "트레이더를 직접 다시 시작하세요"
    r = subprocess.run([str(nssm), "restart", "toss-trader"], capture_output=True, text=True)
    return "트레이더를 다시 시작했습니다" if r.returncode == 0 else f"재시작 실패(관리자 창인지 확인): {r.stderr.strip()}"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("profile", choices=sorted([*PROFILES, *ALIASES]))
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
