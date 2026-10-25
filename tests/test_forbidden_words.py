from pathlib import Path

from scripts.check_forbidden import find_violations, main

ROOT = Path(__file__).resolve().parents[1]


def test_repository_has_no_forbidden_code():
    assert find_violations(ROOT) == []
    assert main([str(ROOT)]) == 0


def test_detects_forbidden_words(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "bad.py").write_text("def do_with" + "draw():\n    pass\n", encoding="utf-8")
    (src / "bad2.py").write_text("# 계좌 " + "이체\n", encoding="utf-8")
    (src / "bad3.py").write_text("order_type = 'MAR" + "KET'\n", encoding="utf-8")
    (src / "bad4.py").write_text('payload = {"orderType": "MAR' + 'KET"}\n', encoding="utf-8")
    (src / "ok.py").write_text("MARKET_DATA = 15\nmarket_job = 1\n", encoding="utf-8")
    found = {v.path.name for v in find_violations(tmp_path)}
    assert found == {"bad.py", "bad2.py", "bad3.py", "bad4.py"}
    assert main([str(tmp_path)]) == 1
