"""在宿主机编排实验；所有项目 Python 命令仍通过 ./dev 进入容器。"""

import json
import argparse
import os
from pathlib import Path
import subprocess
import time
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[4]
OUT = Path(__file__).resolve().parent
ENV = dict(os.environ, PATH="/Applications/Docker.app/Contents/Resources/bin:" + os.environ["PATH"])
USERS = "user-liancai-chen,user-liancai-lin,user-liancai-zhou"
STAGES = json.loads((OUT / "load-progress.json").read_text()) if (OUT / "load-progress.json").exists() else []


def persist():
    (OUT / "load-progress.json").write_text(json.dumps(STAGES, ensure_ascii=False, indent=2) + "\n")


def command(name, argv, allow_health_failure=False):
    row = {"name": name, "command": argv, "started_at": datetime.now(timezone.utc).isoformat(), "status": "running"}
    STAGES.append(row)
    persist()
    with (OUT / f"{name}.log").open("w") as log:
        result = subprocess.run(argv, cwd=ROOT, env=ENV, stdout=log, stderr=subprocess.STDOUT)
    row.update(ended_at=datetime.now(timezone.utc).isoformat(), exit_code=result.returncode,
               status="passed" if result.returncode == 0 else "failed")
    persist()
    print(name, row["status"], flush=True)
    if result.returncode and not (allow_health_failure and result.returncode == 1):
        raise RuntimeError(f"{name} 未通过，后续负载未发送")
    return row


def load(name, count, users=None, partnerships=None):
    if any(row["name"] == name and row["status"] in {"passed", "failed_health_gate"} for row in STAGES):
        return
    target = OUT / f"{name}.json"
    argv = ["./dev", "py", "scripts/load_test_chat.py", "--base-url", "http://api:8000",
            "--partnership-id", "ps-liancai-01", "--user-id", "user-liancai-chen",
            "--requests", str(count), "--concurrency", "5", "--output", str(target.relative_to(ROOT))]
    if users:
        argv += ["--user-ids", users]
    if partnerships:
        argv += ["--partnership-ids", partnerships]
    row = command(name, argv, allow_health_failure=True)
    summary = json.loads(target.read_text())["summary"]
    row["summary"] = summary
    if row["exit_code"]:
        if not summary.get("route_fallback"):
            raise RuntimeError(f"{name} 失败并非已识别的健康路径降级")
        row["status"] = "failed_health_gate"
    if summary["completion_rate"] < 95 or summary["timeouts"]:
        row["status"] = "failed"
        persist()
        raise RuntimeError(f"{name} 完成率或超时异常，停止升档")
    if summary.get("fallback_rate", 0) > .05:
        persist()
        raise RuntimeError(f"{name} 降级比例超过 5%，停止升档")
    persist()


def cold_restart(name):
    if any(row["name"] == name and row["status"] in {"passed", "failed_health_gate"} for row in STAGES):
        return
    command(f"{name}-restart", ["docker", "compose", "restart", "worker", "title-worker"])
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        result = subprocess.run(["docker", "compose", "ps", "--format", "json", "worker", "title-worker"],
                                cwd=ROOT, env=ENV, capture_output=True, text=True, check=True)
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if len(rows) == 2 and all(row.get("Health") == "healthy" for row in rows):
            return
        time.sleep(2)
    raise RuntimeError("重启后 worker 未恢复健康")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--after-recovery", action="store_true")
    args = parser.parse_args()
    try:
        if args.after_recovery:
            recovery = json.loads((OUT / "recovery-r3.json").read_text())["summary"]
            if recovery["route_fallback"] or recovery["completion_rate"] != 100:
                raise RuntimeError("小批恢复冒烟未通过，暂不升档")
            for name, count in [("a2-r2", 500), ("a3-r2", 2000)]:
                load(name, count, USERS)
        else:
            load("s3", 50, USERS + ",user-haina-zhao,user-haina-wu,user-haina-zheng",
                 "ps-liancai-01,ps-liancai-01,ps-liancai-01,ps-haina-activia,ps-haina-lavazza,ps-haina-lipton")
            for name, users in [("s4-r1", None), ("s4-r2", USERS), ("s4-r3", None)]:
                cold_restart(name)
                load(name, 30, users)
            for name, count in [("a1", 50), ("a2", 500), ("a3", 2000)]:
                load(name, count, USERS)
    except Exception as error:
        (OUT / "load-halted.json").write_text(json.dumps({"error": str(error)}, ensure_ascii=False))
        raise
