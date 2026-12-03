"""全部测量后补齐所属任务账本、生成对比与记录，不发送模型请求。"""

import hashlib
import json
import runpy
import sys
from datetime import datetime, timezone
from pathlib import Path


OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[3]


def run(name, arguments):
    sys.argv = [str(OUT / name), *arguments]
    runpy.run_path(str(OUT / name), run_name="__main__")


loads = ["s1", "s2", "s3", "s4-r1", "s4-r2", "s4-r3", "a1", "a2", "a2-r2", "a3-r2"]
for name in loads:
    source = OUT / f"{name}.json"
    if source.exists():
        run("load_final_snapshot.py", ["--input", str(source), "--out", str(OUT / f"{name}-final-snapshot.json"), "--wait", "180"])
for name in ["a2-r2", "a3-r2"]:
    source = OUT / f"{name}.json"
    if source.exists():
        run("stage_breakdown.py", ["--input", str(source), "--out", str(OUT / f"{name}-stage-breakdown.json")])
for name in ["load-test-greeting-a2-500", "load-test-greeting-a3-2000-r3"]:
    source = OUT.parent / f"{name}.json"
    if source.exists():
        run("stage_breakdown.py", ["--input", str(source), "--out", str(OUT / f"baseline-{name}-stage-breakdown.json")])
for source in sorted(OUT.glob("*.jsonl")):
    name = source.stem
    if name.endswith("-final-ledgers") or name in {"live-history", "contract-import-cases"} or name.endswith("-gates"):
        continue
    if name.startswith(("golden-", "b2-", "d-w", "org-w")) or name == "contract-import":
        run("final_ledgers.py", ["--input", str(source), "--out", str(OUT / f"{name}-final-ledgers.jsonl")])
manifest_path = OUT / "manifest.json"
manifest = json.loads(manifest_path.read_text())
changed = []
for path, original in manifest["source_sha256"].items():
    source = ROOT / path
    if not source.exists() or hashlib.sha256(source.read_bytes()).hexdigest() != original:
        changed.append(path)
manifest["source_changes_during_experiment"] = changed
golden_changes = []
for name, original in manifest["golden_sha256"].items():
    source = ROOT / "docs/experiments/golden_set" / name
    if not source.exists() or hashlib.sha256(source.read_bytes()).hexdigest() != original:
        golden_changes.append(name)
manifest["golden_changes_during_experiment"] = golden_changes
manifest["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
manifest["started_at_utc"] = json.loads((OUT / "s1.json").read_text())["workload"]["started_at_utc"]
manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
run("wave_resume_audit.py", [])
run("summarize_suite.py", [])
run("write_record.py", [])
print(json.dumps({"source_changes_during_experiment": changed, "golden_changes_during_experiment": golden_changes,
                  "completeness": json.loads((OUT / "completeness.json").read_text())}, ensure_ascii=False))
