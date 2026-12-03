"""等待本次领域实验全部完成后收尾，不发送模型请求，不创建定时自动化。"""

import json
import os
import subprocess
import time
from pathlib import Path


OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[3]
ENV = dict(os.environ, PATH="/Applications/Docker.app/Contents/Resources/bin:" + os.environ["PATH"])
while True:
    if (OUT / "domain-halted.json").exists():
        raise RuntimeError("领域实验中止，收尾暂不执行")
    progress = OUT / "domain-progress.json"
    rows = json.loads(progress.read_text()) if progress.exists() else []
    if (any(row["name"] == "org-w12-post-score" and row["status"] == "finished" for row in rows)
            and rows[-1]["name"] == "worker-5" and rows[-1]["status"] == "finished"):
        result = subprocess.run(["docker", "compose", "ps", "--format", "json", "worker"],
                                cwd=ROOT, env=ENV, capture_output=True, text=True, check=True)
        services = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if services and services[0].get("Health") == "healthy":
            break
    time.sleep(10)
with (OUT / "finish-suite.log").open("w") as log:
    subprocess.run(["./dev", "py", str((OUT / "finish_suite.py").relative_to(ROOT))],
                   cwd=ROOT, env=ENV, stdout=log, stderr=subprocess.STDOUT, check=True)
complete = json.loads((OUT / "completeness.json").read_text())
if not complete["complete"]:
    raise RuntimeError("样本仍不完整，不能标记完成")
subprocess.run(["python3", str(OUT / "make_canvas.py")], cwd=ROOT, env=ENV, check=True)
(OUT / "postprocess-complete.json").write_text(json.dumps(complete, ensure_ascii=False, indent=2))
print("实验与最终账本收尾完成", flush=True)
