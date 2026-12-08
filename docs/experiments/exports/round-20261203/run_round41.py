"""记录 41：按 A / B / C 三关复跑。项目命令都走 ./dev。"""

import json
import os
import statistics
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
OUT = Path(__file__).resolve().parent
REL = str(OUT.relative_to(ROOT))
GOLD = "docs/experiments/golden_set"
CASES = f"{GOLD}/golden_all_v2.jsonl"
ENV = dict(os.environ, PATH="/Applications/Docker.app/Contents/Resources/bin:" + os.environ.get("PATH", ""))
USERS = "user-liancai-chen,user-liancai-lin,user-liancai-zhou"
PRE = ",".join([f"t2s-{i:02}" for i in range(1, 13)] + ["rpt-01", "rpt-07", "plan-02", "po-01"])
POST = ",".join([f"con-qa-{i:02}" for i in range(1, 7)] + ["po-02", "po-03", "po-04"])
PROGRESS = OUT / "progress.json"
STAGES = json.loads(PROGRESS.read_text()) if PROGRESS.exists() else []
worker_changed = False


def persist():
    PROGRESS.write_text(json.dumps(STAGES, ensure_ascii=False, indent=2) + "\n")


def done(name):
    return any(row["name"] == name and row["status"] in {"finished", "passed", "failed_health_gate"} for row in STAGES)


def command(name, argv, allow_failure=False):
    if done(name):
        print(name, "skip", flush=True)
        return next(row for row in STAGES if row["name"] == name)
    row = {"name": name, "command": argv, "started_at": datetime.now(timezone.utc).isoformat(), "status": "running"}
    STAGES.append(row)
    persist()
    start = time.monotonic()
    with (OUT / f"{name}.log").open("w") as log:
        result = subprocess.run(argv, cwd=ROOT, env=ENV, stdout=log, stderr=subprocess.STDOUT)
    row.update(
        ended_at=datetime.now(timezone.utc).isoformat(),
        seconds=round(time.monotonic() - start, 3),
        exit_code=result.returncode,
        status="finished" if result.returncode == 0 else "failed",
    )
    persist()
    print(name, row["status"], row["seconds"], flush=True)
    if result.returncode and not allow_failure:
        raise RuntimeError(f"{name} 命令执行失败")
    return row


def p50(name):
    path = OUT / f"{name}.jsonl"
    if not path.exists():
        return None
    values = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("error"):
            continue
        if isinstance(row.get("seconds"), (int, float)):
            values.append(float(row["seconds"]))
    if not values:
        return None
    values.sort()
    return round(statistics.median(values), 2)


def inflight() -> int:
    result = subprocess.run(
        [
            "docker", "compose", "exec", "-T", "postgres", "psql", "-U", "ka_account", "-d", "ka_account", "-tA",
            "-c",
            "SELECT count(*) FROM agent_runs WHERE status IN "
            "('queued','running','waiting_for_tasks','waiting_for_user')",
        ],
        cwd=ROOT, env=ENV, capture_output=True, text=True, check=True,
    )
    return int(result.stdout.strip())


def wait_idle() -> None:
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        count = inflight()
        print("inflight", count, flush=True)
        if count == 0:
            return
        time.sleep(10)
    raise RuntimeError("仍有未结束的任务，不能开始下一批")


def golden(name, phase, split="core", repeats=1, concurrency=1, only=None, users=None):
    if not done(name):
        wait_idle()
    argv = [
        "./dev", "py", f"{GOLD}/run_golden.py", "--cases", CASES, "--phase", phase,
        "--split", split, "--repeats", str(repeats), "--concurrency", str(concurrency),
        "--timeout", "300", "--out", f"{REL}/{name}.jsonl", "--raw-dir", f"{REL}/{name}-raw",
    ]
    if only:
        argv += ["--only", only]
    if users:
        argv += ["--liancai-users", users]
    row = command(name, argv, allow_failure=True)
    if (OUT / f"{name}.jsonl").exists():
        results = [json.loads(line) for line in (OUT / f"{name}.jsonl").read_text().splitlines() if line.strip()]
        row.update(
            runs=len(results),
            client_errors=sum(bool(item.get("error")) for item in results),
            client_timeouts=sum(item.get("error") == "client_timeout" for item in results),
            p50_seconds=p50(name),
        )
        persist()
    if row["status"] == "finished":
        command(f"{name}-score", [
            "./dev", "py", f"{GOLD}/score_golden.py", "--cases", CASES,
            "--results", f"{REL}/{name}.jsonl", "--split", split,
        ], allow_failure=True)
    return row


def set_worker(count, pool=6):
    global worker_changed
    worker_changed = True
    previous = ENV.get("KA_WORKER_CONCURRENCY"), ENV.get("KA_WORKER_POOL")
    ENV["KA_WORKER_CONCURRENCY"] = str(count)
    ENV["KA_WORKER_POOL"] = str(pool)
    STAGES[:] = [row for row in STAGES if row["name"] != f"worker-{count}"]
    persist()
    try:
        command(
            f"worker-{count}",
            ["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "worker"],
        )
    finally:
        if previous[0] is None:
            ENV.pop("KA_WORKER_CONCURRENCY", None)
        else:
            ENV["KA_WORKER_CONCURRENCY"] = previous[0]
        if previous[1] is None:
            ENV.pop("KA_WORKER_POOL", None)
        else:
            ENV["KA_WORKER_POOL"] = previous[1]
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        result = subprocess.run(
            ["docker", "compose", "ps", "--format", "json", "worker"],
            cwd=ROOT, env=ENV, capture_output=True, text=True, check=True,
        )
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if len(rows) == 1 and rows[0].get("Health") == "healthy":
            config = subprocess.check_output(
                ["docker", "inspect", "--format", "{{json .Config.Cmd}}", "ka_account-worker-1"],
                cwd=ROOT, env=ENV, text=True,
            )
            (OUT / f"worker-{count}-command.json").write_text(config)
            if f"--concurrency={count}" not in json.loads(config):
                raise RuntimeError("worker 的实际并发与实验配置不一致")
            return
        time.sleep(2)
    raise RuntimeError("worker 未恢复健康")


def load_a3():
    if done("a3"):
        print("a3 skip", flush=True)
        return
    target = OUT / "a3.json"
    argv = [
        "./dev", "py", "scripts/load_test_chat.py", "--base-url", "http://api:8000",
        "--partnership-id", "ps-liancai-01", "--user-id", "user-liancai-chen",
        "--requests", "2000", "--concurrency", "5", "--output", str(target.relative_to(ROOT)),
        "--user-ids", USERS,
    ]
    if not done("a3"):
        wait_idle()
    row = command("a3", argv, allow_failure=True)
    if target.exists():
        summary = json.loads(target.read_text()).get("summary") or {}
        row["summary"] = summary
        if row["exit_code"] and summary.get("route_fallback"):
            row["status"] = "failed_health_gate"
        persist()


def audit():
    command("wave-resume-audit", ["./dev", "py", f"{REL}/wave_resume_audit.py"], allow_failure=True)


def sweeper_up() -> None:
    command("sweeper", ["docker", "compose", "up", "-d", "--no-deps", "sweeper"])
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        result = subprocess.run(
            ["docker", "compose", "ps", "--format", "json", "sweeper"],
            cwd=ROOT, env=ENV, capture_output=True, text=True, check=True,
        )
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if len(rows) == 1 and rows[0].get("Health") == "healthy":
            return
        time.sleep(2)
    raise RuntimeError("sweeper 未恢复健康")


def warmup():
    command("warmup", ["./dev", "py", f"{REL}/warmup_api.py"])


def preflight() -> None:
    """API 先单独建一次会话，sweeper 在跑，在途任务为 0，才进入下一批。"""
    sweeper_up()
    warmup()
    wait_idle()


try:
    print("预热 API，确认 sweeper，在途任务清零", flush=True)
    set_worker(5, 6)
    preflight()
    print("A 关：B2 查数", flush=True)
    golden("b2-text2sql", "pre", repeats=2, concurrency=5, only=",".join(f"t2s-{i:02}" for i in range(1, 13)))
    print("A 关：d-w3", flush=True)
    set_worker(3, 6)
    golden("d-w3-pre", "pre", repeats=2, concurrency=10, only=PRE)
    golden("d-w3-post", "post", repeats=2, concurrency=10, only=POST)
    set_worker(5, 6)
    audit()
    print("A 关：A3 问候 2000", flush=True)
    load_a3()
    print("B 关：核心聊天、开发集、B2", flush=True)
    golden("golden-core-pre", "pre")
    golden("golden-core-contract-readback", "ingest-check")
    golden("golden-core-post", "post")
    golden("golden-dev", "pre", split="dev", repeats=3)
    golden("b2-report", "pre", repeats=3, concurrency=5, only=",".join(f"rpt-{i:02}" for i in range(1, 8)))
    golden("b2-po-pre", "pre", repeats=5, concurrency=5, only="po-01")
    golden("b2-po-post", "post", repeats=7, concurrency=5, only="po-02,po-03,po-04")
    golden("b2-contract", "post", repeats=4, concurrency=5, only=",".join(f"con-qa-{i:02}" for i in range(1, 7)))
    print("C 关：留出集", flush=True)
    golden("golden-heldout", "pre", split="heldout", repeats=3)
    print("round41 finished", flush=True)
except Exception as error:
    (OUT / "halted.json").write_text(json.dumps({"error": str(error)}, ensure_ascii=False))
    print("halted", error, flush=True)
    raise
finally:
    if worker_changed:
        try:
            set_worker(5, 6)
        except Exception as error:
            print("restore worker failed", error, flush=True)
