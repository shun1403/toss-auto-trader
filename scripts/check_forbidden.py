"""CI 금지어 검사.

출금·이체 관련 코드와 하드코딩된 시장가 주문을 막는다(계획서 7.1, Task 1).
대상은 코드·설정 디렉터리이며 문서(docs/)와 이 스크립트 자신은 제외한다.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

SCAN_DIRS = ("src", "scripts", "forecast", "config")
SCAN_SUFFIXES = {".py", ".toml", ".ps1", ".bat", ".json", ".yml", ".yaml"}
SELF = Path(__file__).resolve()

# 문자열을 나눠 써서 이 파일 자체가 걸리지 않게 한다.
_WORDS = ["with" + "draw", "trans" + "fer", "출" + "금", "이" + "체"]
PATTERNS = [
    (re.compile("|".join(_WORDS), re.IGNORECASE), "출금·이체 관련 코드 금지"),
    (re.compile(r"""["']MAR""" + r"""KET["']"""), "하드코딩된 시장가 주문 금지"),
]


@dataclass(frozen=True)
class Violation:
    path: Path
    line_no: int
    reason: str
    line: str


def _iter_files(root: Path):
    for d in SCAN_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file() and p.suffix in SCAN_SUFFIXES and ".venv" not in p.parts and p.resolve() != SELF:
                yield p


def find_violations(root: Path) -> list[Violation]:
    out: list[Violation] = []
    for path in _iter_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for pat, reason in PATTERNS:
                if pat.search(line):
                    out.append(Violation(path, i, reason, line.strip()))
    return out


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]) if argv else Path(__file__).resolve().parents[1]
    violations = find_violations(root)
    for v in violations:
        print(f"{v.path}:{v.line_no}: {v.reason}: {v.line}")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
