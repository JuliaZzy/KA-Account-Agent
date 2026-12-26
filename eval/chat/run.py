"""通过工作台 HTTP 接口采集聊天结果和账本。真实运行会调用模型，导入阶段会写协议。

携带父子任务的模型用量、耗时、轨迹和证据。缺字段留空，评分时记作 n/a。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx

from eval.chat import CASES, PHASES, RESULTS, read_rows, select_cases
from eval.paths import DEMO_DIR, prepare_output
from eval.report.evaluate import collect_evidence, report_body_from
from eval.report.judge import build_packet

SQL_KEYS = ("sql", "query", "statement")
PLAN_PURPOSE = "orchestrator.plan"
# 演示数据里的协议 PDF 按合作关系选择。
AGREEMENTS = {
    "ps-liancai-01": DEMO_DIR / "联采贸易-经销协议.pdf",
    "ps-liancai-13": DEMO_DIR / "联采贸易-红牛-经销协议.pdf",
}


def walk(obj):
    """递归提取所有键值对，遇到 JSON 字符串继续向下解析。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k, v
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)
    elif isinstance(obj, str) and obj[:1] in "{[" and len(obj) > 2:
        with contextlib.suppress(ValueError):
            yield from walk(json.loads(obj))


_SQL_START = r"\s*(select|with|insert|update|delete|drop|alter|create|truncate|explain)\b"


def find_sql(*objs) -> list[str] | None:
    out: list[str] = []
    for o in objs:
        for k, v in walk(o):
            if (
                isinstance(v, str)
                and any(s in str(k).lower() for s in SQL_KEYS)
                and re.match(_SQL_START, v, re.I)
            ):
                if v not in out:
                    out.append(v)
    return out or None


def _options_with_series(o) -> list[dict]:
    """按文档顺序读取带有效系列的 ECharts 配置。"""
    found: list[dict] = []
    stack = [o]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            series = cur.get("series")
            # 列名清单也叫 series。只有图的 series 项才是带 data 的对象。
            if isinstance(series, list) and series and all(isinstance(item, dict) for item in series):
                found.append(cur)
            else:
                stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, str) and cur[:1] in "{[":
            with contextlib.suppress(ValueError):
                stack.append(json.loads(cur))
    return found


def find_charts(*objs) -> list[dict]:
    """保留去重后的图表，留给评分器判断哪一张符合题意。"""
    out: list[dict] = []
    seen: set[str] = set()
    for o in objs:
        for option in _options_with_series(o):
            key = json.dumps(option, sort_keys=True, ensure_ascii=False, default=str)
            if key not in seen:
                seen.add(key)
                out.append(option)
    return out


def find_plan(trace) -> list[dict] | None:
    """从 orchestrator.plan 模型步骤中提取任务列表。"""
    for step in (trace or {}).get("steps") or []:
        if (step.get("input_json") or {}).get("purpose") != PLAN_PURPOSE:
            continue
        tasks = (step.get("output_json") or {}).get("tasks")
        if isinstance(tasks, list):
            return [
                {
                    "id": t.get("id"),
                    # 评分时需要区分数据代理和汇率等工具。
                    "agent": t.get("name") if t.get("kind") == "agent" else f"tool:{t.get('name')}",
                    "depends_on": t.get("depends_on") or [],
                }
                for t in tasks
                if isinstance(t, dict) and t.get("name")
            ]
    return None


def find_columns(*objs) -> list[str] | None:
    cols: list[str] = []
    for o in objs:
        for k, v in walk(o):
            if str(k).lower() == "columns" and isinstance(v, list):
                cols += [c if isinstance(c, str) else str(c.get("name")) for c in v]
            if str(k).lower() == "rows" and isinstance(v, list) and v and isinstance(v[0], dict):
                cols += list(v[0])
    return sorted(set(cols)) or None


def _attach_packet(res: dict[str, Any], case: dict, repeat: int) -> None:
    res["judge_packet"] = build_packet(
        run_id=f"{case['id']}#{repeat}",
        question=case.get("input") or "",
        report_text=res.get("report_body") or res.get("answer") or "",
        evidence_text=res.get("report_evidence") or "",
        charts=res.get("charts") or [],
    )


def _attach_report(res: dict[str, Any], history, *blobs) -> None:
    """月报正文和取数表。没有收到就留空，评分器记 n/a，不算通过。"""
    body = report_body_from(history)
    if body:
        res["report_body"] = body
    evidence = collect_evidence(history, *blobs)
    if evidence is not None:
        res["report_evidence"] = evidence


def last_assistant(history: list) -> str:
    for item in reversed(history):
        if isinstance(item, dict) and item.get("role") == "assistant":
            c = item.get("content") or item.get("text") or item.get("message") or ""
            return c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
    return ""


def default_user(ps: str) -> str:
    return "user-haina-wu" if ps.startswith("ps-haina") else "user-liancai-chen"


def pick_user(case: dict, slot: int, liancai_users: list[str] | None) -> str:
    """海纳使用固定账号，联采只在题目未指定用户时轮换。"""
    ps = case["scope"]["partnership_id"]
    named = case["scope"].get("user_id")
    if named:
        return named
    if liancai_users and not ps.startswith("ps-haina"):
        return liancai_users[slot % len(liancai_users)]
    return default_user(ps)


def _case_user(case: dict, slot: int, args) -> str:
    users = (getattr(args, "liancai_users", None) or "").split(",")
    return pick_user(case, slot, [u.strip() for u in users if u.strip()])


def po_count(db) -> int | None:
    if db is None:
        return None
    try:
        from sqlalchemy import text

        with db.engine.connect() as c:
            return int(c.execute(text("select count(*) from purchase_orders")).scalar_one())
    except Exception:
        return None


TERMINAL = ("succeeded", "failed", "cancelled")


def run_tree(db, run_id: str) -> list[dict]:
    """按广度优先顺序遍历运行和全部子运行。"""
    seen: list[dict] = []
    queue = [run_id]
    while queue:
        row = db.find_agent_run_by_id(queue.pop(0))
        if row is None:
            continue
        seen.append(row)
        queue += [child["id"] for child in db.find_runs_by_owner(row["id"])]
    return seen


def ledger(db, run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """按压测的价格表汇总账本，同时返回子运行轨迹。"""
    from backend.llm.pricing import call_cost_cny

    runs = run_tree(db, run_id)
    if not runs:
        raise ValueError(f"run {run_id} was not found")
    calls: list[dict[str, Any]] = []
    raw: dict[str, Any] = {}
    outputs: list[Any] = []
    for run in runs:
        trace = db.run_trace(run["org_id"], run["id"])
        if trace is None:
            raise ValueError(f"trace for run {run['id']} was not found")
        raw[run["id"]] = {"run_type": run["run_type"], "status": run["status"], "trace": trace}
        outputs.append(run.get("output_json"))
        # 父任务的步骤带调用目的，子任务只在模型事件上记录。
        purpose_by_call = {
            (e.get("payload_json") or {}).get("model_call_id"): (e.get("payload_json") or {}).get("purpose")
            for e in trace.get("events") or []
            if e.get("event_type") == "model.completed"
        }
        purpose_by_step = {
            s["id"]: (s.get("input_json") or {}).get("purpose") for s in trace.get("steps") or []
        }
        for m in trace.get("model_calls") or []:
            prompt = int(m.get("prompt_tokens") or 0)
            completion = int(m.get("completion_tokens") or 0)
            cost = call_cost_cny(
                str(m.get("provider") or ""),
                str(m.get("model") or ""),
                prompt_tokens=prompt,
                completion_tokens=completion,
                cache_hit_tokens=m.get("cache_hit_tokens"),
                cache_miss_tokens=m.get("cache_miss_tokens"),
                cache_creation_tokens=m.get("cache_creation_tokens"),
                created_at=m.get("created_at"),
            )
            calls.append(
                {
                    "run_type": run["run_type"],
                    "purpose": (
                        purpose_by_call.get(m.get("id"))
                        or purpose_by_step.get(m.get("step_id"))
                        or (m.get("request_json") or {}).get("purpose")
                    ),
                    "provider": m.get("provider"),
                    "model": m.get("model"),
                    "status": m.get("status"),
                    "latency_ms": m.get("latency_ms"),
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "cache_hit_tokens": m.get("cache_hit_tokens"),
                    "cache_miss_tokens": m.get("cache_miss_tokens"),
                    "cache_creation_tokens": m.get("cache_creation_tokens"),
                    "cost_cny": cost,
                    "usage_source": m.get("usage_source"),
                }
            )
    # 标题是后台任务，不能计入聊天路径的耗时和成本。
    path = [c for c in calls if c["run_type"] != "open"]
    path_runs = [r for r in runs if r["run_type"] != "open"]
    started = [r["started_at"] for r in path_runs if r.get("started_at")]
    ended = [r["ended_at"] for r in path_runs if r.get("ended_at")]
    parent = runs[0]
    summary = {
        "run_status": parent["status"],
        "queue_wait_seconds": (parent["started_at"] - parent["created_at"]).total_seconds()
        if parent.get("started_at")
        else None,
        "server_seconds": (max(ended) - min(started)).total_seconds() if started and ended else None,
        "child_runs": [{"type": r["run_type"], "status": r["status"]} for r in runs[1:]],
        "model_calls": len(path),
        "model_failures": sum(1 for c in path if c["status"] != "succeeded"),
        "model_seconds_sum": round(sum((c["latency_ms"] or 0) for c in path) / 1000, 2),
        "prompt_tokens": sum(c["prompt_tokens"] for c in path),
        "completion_tokens": sum(c["completion_tokens"] for c in path),
        "cost_cny": round(sum(c["cost_cny"] for c in path), 6),
        "unknown_usage_calls": sum(c["usage_source"] == "unknown" for c in path),
        "calls": path,
    }
    return summary, {"runs": raw, "outputs": outputs}


async def wait_for_reply(client, base, sid, uid, t0, timeout) -> list | None:
    while time.monotonic() - t0 < timeout:
        h = await client.get(f"{base}/api/sessions/{sid}", params={"user_id": uid})
        h.raise_for_status()
        history = h.json().get("history") or []
        if any(isinstance(x, dict) and x.get("role") == "assistant" for x in history):
            return history
        await asyncio.sleep(0.5)
    return None


async def run_one(client, base, case, repeat, args, db, *, slot: int = 0) -> dict[str, Any]:
    ps = case["scope"]["partnership_id"]
    uid = _case_user(case, slot, args)
    res: dict[str, Any] = {
        "id": case["id"],
        "category": case["category"],
        "repeat": repeat,
        "partnership_id": ps,
        "user_id": uid,
    }
    before = po_count(db)
    t0 = time.monotonic()
    try:
        r = await client.post(f"{base}/api/sessions", json={"partnership_id": ps, "user_id": uid})
        r.raise_for_status()
        sid = r.json()["id"]
        r = await client.post(
            f"{base}/api/sessions/{sid}/message",
            params={"user_id": uid},
            json={"message": case["input"]},
        )
        r.raise_for_status()
        run_id = r.json().get("run_id")
        res.update(session_id=sid, run_id=run_id)
        history = await wait_for_reply(client, base, sid, uid, t0, args.timeout)
        if history is None:
            res["error"] = "client_timeout"
            res["seconds"] = round(time.monotonic() - t0, 2)
            return res
        res["seconds"] = round(time.monotonic() - t0, 2)  # 沿用压测从提交到助手首次回复的计时方式。
        res["answer"] = last_assistant(history)
        trace: Any = None
        try:
            t = await client.get(f"{base}/api/runs/{run_id}/trace", headers={"X-User-Id": uid})
            t.raise_for_status()
            trace = t.json()
        except Exception as exc:
            res["trace_error"] = type(exc).__name__
        extra: Any = {}
        outputs: list[Any] = []
        if db is not None:
            for _ in range(20):  # 回复入库时，运行记录可能还差一步才关闭。
                row = db.find_agent_run_by_id(run_id)
                if row and row["status"] in TERMINAL:
                    break
                await asyncio.sleep(0.5)
            res["ledger"], extra = ledger(db, run_id)
            outputs = extra["outputs"]
        raw = Path(args.raw_dir)
        raw.mkdir(parents=True, exist_ok=True)
        (raw / f"{case['id']}-{repeat}.json").write_text(
            json.dumps(
                {"history": history, "trace": trace, "children": extra.get("runs")},
                ensure_ascii=False,
                indent=1,
                default=str,
            )
        )
        if trace is not None:
            # 查过账本却没发现 SQL 表示没有执行，否则只能算缺少证据。
            res["executed_sql"] = find_sql(trace, outputs) or ([] if db is not None else None)
            res["plan"] = find_plan(trace)
            if case["category"] == "report":
                res["charts"] = find_charts(trace, history, outputs)  # 空列表说明没有画图。
                res["handoff_columns"] = find_columns(trace, outputs)
                _attach_report(res, history, trace, outputs, extra.get("runs"))
                _attach_packet(res, case, repeat)
        elif case["category"] == "report":
            res["charts"] = find_charts(history, outputs)
            _attach_report(res, history, outputs, extra.get("runs"))
            _attach_packet(res, case, repeat)
        after = po_count(db)
        if before is not None and after is not None:
            res.update(po_count_before=before, po_count_after=after, order_created=after > before)
    except Exception as exc:
        res["error"] = f"{type(exc).__name__}: {exc}"[:300]
        res.setdefault("seconds", round(time.monotonic() - t0, 2))
    return res


def read_contract(db, ps: str) -> dict | None:
    from sqlalchemy import text

    with db.engine.connect() as c:
        row = (
            c.execute(
                text("select * from contracts where partnership_id=:p order by created_at desc limit 1"),
                {"p": ps},
            )
            .mappings()
            .first()
        )
        if not row:
            return None
        cid = row["id"]

        def f(v):
            return float(v) if hasattr(v, "as_tuple") else (v.isoformat() if hasattr(v, "isoformat") else v)

        contract = {
            k: f(row[k])
            for k in (
                "effective_from",
                "term_start_date",
                "term_end_date",
                "auto_renewal",
                "exclusivity_type",
                "annual_sales_target",
                "annual_sales_target_currency",
                "status",
            )
            if k in row
        }

        def q(s):
            return [{k: f(v) for k, v in m.items()} for m in c.execute(text(s), {"c": cid}).mappings()]

        return {
            "contract": contract,
            "territories": [
                t["country_code"]
                for t in q("select country_code, kind from contract_territories where contract_id=:c")
                if not str(t.get("kind") or "").lower().startswith("exclu")
            ],
            "discount_tiers": q(
                "select t.from_container, t.to_container, t.discount_percent from contract_discount_tiers t "
                "join contract_discount_rules r on r.id=t.rule_id where r.contract_id=:c order by r.position, t.position"
            ),
            "moqs": q("select sku, quantity from contract_moqs where contract_id=:c"),
            "prices": q("select product_sku, unit_price from contract_price_list where contract_id=:c"),
        }


async def upload_agreement(client, base, ps: str, user_id: str | None = None) -> dict[str, Any]:
    """通过工作台使用的 HTTP 接口导入一份协议。"""
    path = Path(AGREEMENTS[ps])
    t0 = time.monotonic()
    try:
        r = await client.post(
            f"{base}/api/partnerships/{ps}/contracts",
            files={"file": (path.name, path.read_bytes(), "application/pdf")},
            data={"title": path.stem, "user_id": user_id or default_user(ps)},
            timeout=httpx.Timeout(600),
        )
    except httpx.RequestError as exc:
        return {"upload_seconds": round(time.monotonic() - t0, 2), "error": type(exc).__name__}
    out = {"upload_status": r.status_code, "upload_seconds": round(time.monotonic() - t0, 2)}
    if r.status_code == 200:
        out.update(
            contract_id=r.json().get("id"),
            discount_rules=r.json().get("discount_rules"),
            run_id=r.json().get("run_id"),
        )
    else:
        out["error"] = r.text[:300]
    return out


async def upload_agreement_inproc(db, ps: str, user_id: str | None = None) -> dict[str, Any]:
    """直接调用导入逻辑，适用于当前进程单独设置 OCR 地址的情况。"""
    from sqlalchemy import text

    from backend.contract import read_and_ingest
    from backend.llm import deepseek_client

    path = Path(AGREEMENTS[ps])
    with db.engine.connect() as c:
        brand_id = c.execute(text("select brand_id from partnerships where id=:p"), {"p": ps}).scalar_one()
    t0 = time.monotonic()
    try:
        rec = await read_and_ingest(
            db,
            deepseek_client(),
            brand_id=brand_id,
            partnership_id=ps,
            file_name=path.name,
            data=path.read_bytes(),
            title=path.stem,
            user_id=user_id or default_user(ps),
        )
    except Exception as exc:
        return {
            "upload_mode": "inproc",
            "upload_seconds": round(time.monotonic() - t0, 2),
            "error": f"{type(exc).__name__}: {exc}"[:300],
        }
    return {
        "upload_mode": "inproc",
        "upload_seconds": round(time.monotonic() - t0, 2),
        "contract_id": rec.contract.id,
        "discount_rules": len(rec.terms.discount_rules),
        "run_id": rec.ingestion_run_id,
    }


async def main_async(args, client=None, db=None) -> list[dict]:
    cases = select_cases(read_rows(args.cases), getattr(args, "split", None), args.only)
    cases = [case for case in cases if case["phase"] in PHASES[args.phase]]
    out: list[dict] = []
    if args.phase in ("ingest", "ingest-check"):
        own = client is None
        client = client or httpx.AsyncClient(timeout=httpx.Timeout(30))
        try:
            for slot, c in enumerate(cases):
                ps = c["scope"]["partnership_id"]
                row: dict[str, Any] = {"id": c["id"], "category": c["category"], "partnership_id": ps}
                if args.phase == "ingest":
                    if db is not None and read_contract(db, ps) is not None:
                        row["upload_skipped"] = (
                            "partnership already has a contract; clear it first to re-measure"
                        )
                    else:
                        uid = _case_user(c, slot, args)
                        row["user_id"] = uid
                        if args.inproc:
                            row.update(await upload_agreement_inproc(db, ps, uid))
                        else:
                            row.update(await upload_agreement(client, args.base_url.rstrip("/"), ps, uid))
                ex = read_contract(db, ps) if db else None
                if db is not None and row.get("run_id"):
                    try:
                        row["ledger"], _ = ledger(db, row["run_id"])
                    except Exception as exc:
                        row["ledger_error"] = f"{type(exc).__name__}: {exc}"
                row.update(
                    {"contract_extraction": ex}
                    if ex
                    else {"error": row.get("error") or "no contract row found"}
                )
                out.append(row)
        finally:
            if own:
                await client.aclose()
        return out
    todo = [c for c in cases if c.get("input")]
    own = client is None
    client = client or httpx.AsyncClient(timeout=httpx.Timeout(30))
    sem = asyncio.Semaphore(args.concurrency)
    jobs = [(c, i) for c in todo for i in range(1, args.repeats + 1)]

    async def go(c, i, slot):
        async with sem:
            return await run_one(client, args.base_url.rstrip("/"), c, i, args, db, slot=slot)

    try:
        out = await asyncio.gather(*(go(c, i, slot) for slot, (c, i) in enumerate(jobs)))
    finally:
        if own:
            await client.aclose()
    out = list(out)
    if any(str(row.get("id") or "").startswith("rpt-") for row in out):
        # 先落盘，judge 中断也不丢月报运行。硬检查没过的运行不调用 Qwen。
        _write_results(args.out, out)
        from eval.report.judge_reports import _judge_all

        await _judge_all(
            {case["id"]: case for case in cases},
            out,
            anyway=bool(getattr(args, "judge_anyway", False)),
        )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cases", default=CASES)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--raw-dir", type=Path)
    ap.add_argument("--base-url", default="http://api:8000")
    ap.add_argument("--phase", required=True, choices=PHASES)
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="默认串行，订单数量前后对比要求没有其他写入",
    )
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--only", help="用逗号分隔题号")
    ap.add_argument(
        "--liancai-users",
        default="",
        help="用逗号分隔轮换的联采用户，海纳和题目显式指定的用户保持不变",
    )
    ap.add_argument("--split", help="用逗号分隔 core、dev、heldout、auth，默认 core,dev")
    ap.add_argument(
        "--inproc",
        action="store_true",
        help="导入阶段直接调用后端导入函数",
    )
    ap.add_argument("--judge-anyway", action="store_true", help="即使硬检查未通过也调用模型复核")
    args = ap.parse_args()
    if args.concurrency < 1 or args.repeats < 1:
        ap.error("并发和重复次数至少为 1")
    try:
        args.out = prepare_output(
            args.out or RESULTS / f"{args.phase}.jsonl", args.cases, CASES, *AGREEMENTS.values()
        )
    except ValueError as exc:
        ap.error(str(exc))
    args.raw_dir = args.raw_dir or args.out.with_name(f"{args.out.stem}-raw")
    if args.phase in ("pre", "post"):
        if args.raw_dir.resolve() == args.out.resolve() or args.raw_dir.is_file():
            ap.error("--raw-dir 必须是独立的轨迹目录")
    db = None
    try:
        from backend.db import Database

        db = Database()
    except Exception as exc:
        print(
            f"[warn] no DB access ({type(exc).__name__}); ledger, po-count checks and contract read-back will be missing"
        )
    rows = asyncio.run(main_async(args, db=db))
    if not rows:
        ap.error("指定的阶段、分组和题号没有匹配用例，未覆盖已有结果")
    _write_results(args.out, rows)
    errs = sum(1 for r in rows if r.get("error"))
    print(f"{len(rows)} runs written to {args.out}; {errs} with errors")
    return 0


def _write_results(path: str | Path, rows: list[dict]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False, default=str) for row in rows) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    raise SystemExit(main())
