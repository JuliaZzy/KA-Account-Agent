"""从实验自己的进度和原始文件读取阶段状态，不查询共享队列。"""

import json
from pathlib import Path


OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[3]
path = OUT / "domain-progress.json"
stages = json.loads(path.read_text()) if path.exists() else []
measurements = [row for row in stages if any(value.endswith("/run_golden.py") for value in row["command"])]
output = {"activity": stages[-1]["name"] + " " + stages[-1]["status"] if stages else "waiting"}
if measurements:
    row = measurements[-1]
    argv = row["command"]

    def arg(name, default=None):
        return argv[argv.index(name) + 1] if name in argv else default

    cases = [json.loads(line) for line in (ROOT / arg("--cases")).read_text().splitlines()]
    wanted = set(arg("--split", "core,dev").split(","))
    only = set(arg("--only", "").split(",")) if arg("--only") else None
    phases = {"pre": {"any", "pre_contract"}, "post": {"post_contract"}, "ingest-check": {"ingest"}}
    selected = [case for case in cases if case["phase"] in phases[arg("--phase")] and case.get("split", "core") in wanted
                and (only is None or case["id"] in only)]
    count = len(selected)
    count *= int(arg("--repeats", "1")) if arg("--phase") != "ingest-check" else 1
    raw = ROOT / arg("--raw-dir")
    results = ROOT / arg("--out")
    saved = [json.loads(line) for line in results.read_text().splitlines()] if results.exists() else []
    output.update(measurement=row["name"], started_at=row["started_at"], status=row["status"],
                  expected_samples=count, reply_raw_files=len(list(raw.glob("*.json"))) if raw.exists() else 0,
                  saved_results=len(saved), client_errors=sum(bool(item.get("error")) for item in saved) if results.exists() else None)
    if arg("--concurrency") == "1":
        jobs = [f"{case['id']}-{repeat}" for case in selected for repeat in range(1, int(arg("--repeats", "1")) + 1)]
        present = {path.stem for path in raw.glob("*.json")} if raw.exists() else set()
        finished_indices = [index for index, name in enumerate(jobs) if name in present]
        output["earlier_jobs_without_raw"] = [name for name in jobs[:max(finished_indices) + 1] if name not in present] if finished_indices else []
print(json.dumps(output, ensure_ascii=False))
