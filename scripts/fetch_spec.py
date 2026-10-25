"""토스 Open API 공식 스펙을 받아 spec/에 저장하고, 이전 사본과 경로 차이를 출력한다 (계획서 4절).

운영 PC에서 구현 착수 시·주기적으로 실행한다: `uv run python scripts/fetch_spec.py`
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

BASE = "https://openapi.tossinvest.com/openapi-docs"
FILES = {"overview.md": f"{BASE}/overview.md", "openapi.json": f"{BASE}/latest/openapi.json",
         "asyncapi.json": f"{BASE}/latest/asyncapi.json"}
SPEC_DIR = Path(__file__).resolve().parents[1] / "spec"


def _paths(doc: dict) -> set[str]:
    return {f"{m.upper()} {p}" for p, ops in doc.get("paths", {}).items() for m in ops if not m.startswith("x-")}


def main() -> int:
    SPEC_DIR.mkdir(exist_ok=True)
    with httpx.Client(timeout=30) as http:
        for name, url in FILES.items():
            resp = http.get(url)
            resp.raise_for_status()
            target = SPEC_DIR / name
            if name == "openapi.json" and target.exists():
                old, new = _paths(json.loads(target.read_text(encoding="utf-8"))), _paths(resp.json())
                for line in sorted(new - old):
                    print(f"+ {line}")
                for line in sorted(old - new):
                    print(f"- {line}")
                print(f"openapi version: {resp.json().get('info', {}).get('version')}")
            target.write_bytes(resp.content)
            print(f"saved {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
