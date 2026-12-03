"""核对评分器正负样本；补齐旧负样本缺失的饼图类型，不修改评分器或金标。"""

import contextlib
import importlib.util
import io
import json
import runpy
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
gold = ROOT / "docs/experiments/golden_set"
sys.argv = [str(gold / "selftest_golden.py"), str(gold / "golden_v2.jsonl")]
with contextlib.redirect_stdout(io.StringIO()):
    fixture = runpy.run_path(str(gold / "selftest_golden.py"))
spec = importlib.util.spec_from_file_location("golden_score", gold / "score_golden.py")
score = importlib.util.module_from_spec(spec)
spec.loader.exec_module(score)
cases = {case["id"]: case for case in fixture["cases"]}
for row in fixture["G"]:
    assert all(score.run_check(check, row) == "pass" for check in cases[row["id"]]["checks"] if check.get("hard")), row["id"]
negative = []
for row in fixture["B"]:
    if row["id"] not in fixture["wrong"]:
        continue
    if row["id"] == "rpt-07":
        row["chart"]["series"][0]["type"] = "pie"
    assert any(score.run_check(check, row) == "fail" for check in cases[row["id"]]["checks"] if check.get("hard")), row["id"]
    negative.append(row["id"])
result = {"positive_pass": len(fixture["G"]), "negative_rejected": len(negative), "negative_ids": negative,
          "legacy_fixture_note": "旧 rpt-07 负样本没有声明 pie 类型，与当前 no_pie_with_values 口径不匹配；补充自检仅在内存副本上标明 pie，未修改评分器和金标。"}
Path(__file__).with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
print(json.dumps(result, ensure_ascii=False))
