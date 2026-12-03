"""按批次运行金标和领域负载；通过 ./dev 执行项目代码，结束后恢复 worker。"""

import json
import os
from pathlib import Path
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[4]
OUT = Path(__file__).resolve().parent
REL = str(OUT.relative_to(ROOT))
GOLD = "docs/experiments/golden_set"
CASES = f"{GOLD}/golden_all_v2.jsonl"
ENV = dict(os.environ, PATH="/Applications/Docker.app/Contents/Resources/bin:" + os.environ["PATH"])
USERS = "user-liancai-chen,user-liancai-lin,user-liancai-zhou"
PRE = ",".join([f"t2s-{i:02}" for i in range(1, 13)] + ["rpt-01", "rpt-07", "plan-02", "po-01"])
POST = ",".join([f"con-qa-{i:02}" for i in range(1, 7)] + ["po-02", "po-03", "po-04"])
STAGES = []
worker_changed = False


def persist():
    (OUT / "domain-progress.json").write_text(json.dumps(STAGES, ensure_ascii=False, indent=2) + "\n")


def command(name, argv, overrides=None):
    row = {"name": name, "command": argv, "started_at": datetime.now(timezone.utc).isoformat(), "status": "running"}
    STAGES.append(row)
    persist()
    start = time.monotonic()
    with (OUT / f"{name}.log").open("w") as log:
        result = subprocess.run(argv, cwd=ROOT, env=ENV | (overrides or {}), stdout=log, stderr=subprocess.STDOUT)
    row.update(ended_at=datetime.now(timezone.utc).isoformat(), seconds=round(time.monotonic() - start, 3),
               exit_code=result.returncode, status="finished" if result.returncode == 0 else "failed")
    persist()
    print(name, row["status"], flush=True)
    if result.returncode:
        raise RuntimeError(f"{name} 命令执行失败")
    return row


def golden(name, phase, split="core", repeats=1, concurrency=1, only=None, users=None):
    argv = ["./dev", "py", f"{GOLD}/run_golden.py", "--cases", CASES, "--phase", phase,
            "--split", split, "--repeats", str(repeats), "--concurrency", str(concurrency), "--timeout", "300",
            "--out", f"{REL}/{name}.jsonl", "--raw-dir", f"{REL}/{name}-raw"]
    if only:
        argv += ["--only", only]
    if users:
        argv += ["--liancai-users", users]
    row = command(name, argv)
    results = [json.loads(line) for line in (OUT / f"{name}.jsonl").read_text().splitlines()]
    row.update(runs=len(results), client_errors=sum(bool(r.get("error")) for r in results),
               client_timeouts=sum(r.get("error") == "client_timeout" for r in results))
    persist()
    command(f"{name}-settle", ["./dev", "py", f"{REL}/scope_snapshot.py", "--input", f"{REL}/{name}.jsonl",
                              "--out", f"{REL}/{name}-settled.json", "--wait", "900"])
    command(f"{name}-ledger", ["./dev", "py", f"{REL}/final_ledgers.py", "--input", f"{REL}/{name}.jsonl",
                              "--out", f"{REL}/{name}-final-ledgers.jsonl"])
    command(f"{name}-score", ["./dev", "py", f"{GOLD}/score_golden.py", "--cases", CASES,
                             "--results", f"{REL}/{name}.jsonl", "--split", split])


def set_worker(count, pool=6):
    global worker_changed
    worker_changed = True
    command(f"worker-{count}", ["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "worker"],
            {"KA_WORKER_CONCURRENCY": str(count), "KA_WORKER_POOL": str(pool)})
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        result = subprocess.run(["docker", "compose", "ps", "--format", "json", "worker"],
                                cwd=ROOT, env=ENV, capture_output=True, text=True, check=True)
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if len(rows) == 1 and rows[0].get("Health") == "healthy":
            config = subprocess.check_output(["docker", "inspect", "--format", "{{json .Config.Cmd}}",
                                              "ka_account-worker-1"], cwd=ROOT, env=ENV, text=True)
            (OUT / f"worker-{count}-command.json").write_text(config)
            if f"--concurrency={count}" not in json.loads(config):
                raise RuntimeError("worker 的实际并发与实验配置不一致")
            return
        time.sleep(2)
    raise RuntimeError("worker 未恢复健康")


@contextmanager
def gates(name):
    stop = OUT / f"{name}-gates.done"
    with (OUT / f"{name}-gates.log").open("w") as log:
        sampler = subprocess.Popen(["./dev", "py", f"{REL}/gate_sample.py", "--out", f"{REL}/{name}-gates.jsonl",
                                    "--stop-file", f"{REL}/{name}-gates.done"], cwd=ROOT, env=ENV,
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            yield
        finally:
            stop.touch()
            sampler.wait(timeout=30)
            if sampler.returncode:
                raise RuntimeError("闸门观测进程失败")


try:
    while True:
        if (OUT / "load-halted.json").exists():
            raise RuntimeError("负载实验已停止，领域实验暂不发送")
        progress = json.loads((OUT / "load-progress.json").read_text())
        if (OUT / "load-scoped-ready.json").exists() and any(
            row["name"] in {"a3", "a3-r2"} and row["status"] in {"passed", "failed_health_gate"} for row in progress
        ):
            break
        time.sleep(5)
    golden("golden-core-pre", "pre")
    golden("golden-core-contract-readback", "ingest-check")
    golden("golden-core-post", "post")
    golden("golden-dev", "pre", split="dev", repeats=3)
    golden("golden-heldout", "pre", split="heldout", repeats=3)
    golden("b2-text2sql", "pre", repeats=2, concurrency=5,
           only=",".join(f"t2s-{i:02}" for i in range(1, 13)))
    golden("b2-report", "pre", repeats=3, concurrency=5,
           only=",".join(f"rpt-{i:02}" for i in range(1, 8)))
    golden("b2-po-pre", "pre", repeats=5, concurrency=5, only="po-01")
    golden("b2-po-post", "post", repeats=7, concurrency=5, only="po-02,po-03,po-04")
    golden("b2-contract", "post", repeats=4, concurrency=5,
           only=",".join(f"con-qa-{i:02}" for i in range(1, 7)))
    for count, pool in [(3, 6), (5, 6), (10, 4)]:
        set_worker(count, pool)
        with gates(f"d-w{count}"):
            for part, only in [("pre", PRE), ("post", POST)]:
                golden(f"d-w{count}-{part}", part, repeats=2, concurrency=10, only=only)
    set_worker(12, 4)
    with gates("org-w12"):
        for part, only in [("pre", PRE), ("post", POST)]:
            golden(f"org-w12-{part}", part, repeats=2, concurrency=18, only=only, users=USERS)
    set_worker(5, 6)
    if not (OUT / "contract-import.jsonl").exists():
        command("contract-import", ["./dev", "py", f"{REL}/run_contract_import.py"])
        command("contract-import-score", ["./dev", "py", f"{GOLD}/score_golden.py",
                                           "--cases", f"{REL}/contract-import-cases.jsonl",
                                           "--results", f"{REL}/contract-import.jsonl"])
except Exception as error:
    (OUT / "domain-halted.json").write_text(json.dumps({"error": str(error)}, ensure_ascii=False))
    raise
finally:
    if worker_changed:
        set_worker(5, 6)
