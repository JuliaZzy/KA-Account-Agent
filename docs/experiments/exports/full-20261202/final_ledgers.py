"""在本批任务结束后补采账本；不改写客户端的原始超时、耗时或初始账本。"""

import argparse
import importlib.util
import json
from pathlib import Path

from backend.db import Database


parser = argparse.ArgumentParser()
parser.add_argument("--input", required=True)
parser.add_argument("--out", required=True)
args = parser.parse_args()
root = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location("golden_runner", root / "docs/experiments/golden_set/run_golden.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
db = Database()
output = []
for row in (json.loads(line) for line in Path(args.input).read_text().splitlines()):
    if not row.get("run_id"):
        continue
    result = {key: row.get(key) for key in ["id", "repeat", "run_id", "error", "seconds"]}
    try:
        result["ledger"], extra = runner.ledger(db, row["run_id"])
        original = Path(args.input).parent / (Path(args.input).stem + "-raw") / f"{row['id']}-{row.get('repeat', 1)}.json"
        if not original.exists():
            raw = Path(args.input).parent / (Path(args.input).stem + "-settled-raw")
            raw.mkdir(exist_ok=True)
            root_trace = (extra["runs"].get(row["run_id"]) or {}).get("trace")
            (raw / f"{row['id']}-{row.get('repeat', 1)}.json").write_text(json.dumps(
                {"trace": root_trace, "children": extra["runs"], "captured_after_client_window": True},
                ensure_ascii=False, default=str))
    except Exception as error:
        result["ledger_error"] = type(error).__name__ + ": " + str(error)[:160]
    output.append(result)
Path(args.out).write_text("\n".join(json.dumps(row, ensure_ascii=False, default=str) for row in output))
db.engine.dispose()
print(json.dumps({"runs": len(output), "ledger_errors": sum(bool(row.get("ledger_error")) for row in output)}))
