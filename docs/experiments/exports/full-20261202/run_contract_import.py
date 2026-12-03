"""在独立品牌、经销商和产品副本上测试真实 PDF 导入，保护已有合同与商品设置。"""

import asyncio
import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

from backend.db import Database


OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[3]
spec = importlib.util.spec_from_file_location("golden_runner", ROOT / "docs/experiments/golden_set/run_golden.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
db = Database()
distributor = "dist-exp-20261202"
user = "user-exp-20261202"
db.upsert_distributor(distributor, "2026-12-02 合同导入实验", "CN")
db.upsert_user(user, distributor, "合同导入实验")
cases = [json.loads(line) for line in (ROOT / "docs/experiments/golden_set/golden_v2.jsonl").read_text().splitlines()]
cases = [case for case in cases if case["phase"] == "ingest"]
mapping = {}
for case in cases:
    original = db.partnership(case["scope"]["partnership_id"])
    brand_id = "exp-20261202-" + original.brand_id
    partnership_id = "exp-20261202-" + original.id
    experiment_name = {"ps-liancai-01": "KAEXPZALPHA20261202", "ps-liancai-13": "KAEXPZBETA20261202"}[original.id]
    copy = original.model_copy(update={"id": partnership_id, "brand_id": brand_id, "brand_name": experiment_name,
                                       "distributor_id": distributor,
                                       "distributor_name": "2026-12-02 合同导入实验"})
    db.upsert_partnership(copy)
    db.upsert_products(brand_id, [product.model_copy(update={"id": "exp-20261202-" + product.id})
                                 for product in db.products(original.brand_id)])
    mapping[partnership_id] = runner.AGREEMENTS[original.id]
    case["scope"] = {"partnership_id": partnership_id, "user_id": user}
    case["experiment_original_partnership_id"] = original.id
(OUT / "contract-import-cases.jsonl").write_text("\n".join(json.dumps(case, ensure_ascii=False) for case in cases))


async def upload(client, base, partnership_id):
    path = ROOT / mapping[partnership_id]
    start = time.monotonic()
    response = await client.post(f"{base}/api/partnerships/{partnership_id}/contracts",
                                 files={"file": (path.name, path.read_bytes(), "application/pdf")},
                                 data={"title": path.stem, "user_id": user}, timeout=httpx.Timeout(600))
    result = {"upload_status": response.status_code, "upload_seconds": round(time.monotonic() - start, 2)}
    if response.status_code == 200:
        body = response.json()
        result.update(contract_id=body.get("id"), run_id=body.get("run_id"), discount_rules=body.get("discount_rules"))
    else:
        result["error"] = response.text[:300]
    return result


runner.upload_agreement = upload
args = SimpleNamespace(cases=str(OUT / "contract-import-cases.jsonl"), only=None, split="core",
                       phase="ingest", base_url="http://api:8000", inproc=False)
rows = asyncio.run(runner.main_async(args, db=db))
(OUT / "contract-import.jsonl").write_text("\n".join(json.dumps(row, ensure_ascii=False, default=str) for row in rows))
print(json.dumps({"imports": len(rows), "errors": sum(bool(row.get("error")) for row in rows)}, ensure_ascii=False))
