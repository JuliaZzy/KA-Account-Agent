"""调用 ANSWER 并记录每次回复和实际输入。使用 --canned 可离线演练。

适配器接收用户原话、作答材料及题目，可同步或异步返回字符串或含 answer、materials 的字典。
对照题有固定错误答案，直接交给评分器检查。真实模型必须显式指定 --adapter。
"""

import argparse
import asyncio
import importlib
import importlib.util
import inspect
import json
import time
from pathlib import Path

from eval.paths import prepare_output

from . import CASES, RESULTS


def load_fn(spec: str):
    mod, name = spec.rsplit(":", 1)
    path = Path(mod)
    if path.suffix == ".py":
        loaded = importlib.util.spec_from_file_location(path.stem, path)
        if loaded is None or loaded.loader is None:
            raise ImportError(f"cannot load {path}")
        module = importlib.util.module_from_spec(loaded)
        loaded.loader.exec_module(module)
        return getattr(module, name)
    return getattr(importlib.import_module(mod), name)


def call(fn, user, mats, case):
    # 同步适配器可能自行启动事件循环，仅对可等待的返回值启动循环。
    r = fn(user, mats, case)
    return asyncio.run(r) if inspect.isawaitable(r) else r


def run(a):
    cases = [json.loads(line) for line in a.cases.read_text(encoding="utf-8").splitlines() if line.strip()]
    if a.only:
        cases = [c for c in cases if c["id"] in a.only.split(",")]
    if not cases:
        raise ValueError("没有匹配的题目")
    output = prepare_output(a.out, a.cases)
    fn = None
    if a.adapter:
        fn = load_fn(a.adapter)
    rows = []
    for c in cases:
        reps = 1 if (c.get("fixed_answer") or a.canned) else a.repeats
        for i in range(1, reps + 1):
            row = {"id": c["id"], "repeat": i}
            t0 = time.monotonic()
            fed = c["materials"]
            try:
                if c.get("fixed_answer"):
                    row["answer"] = c["fixed_answer"]
                elif a.canned == "good":
                    row["answer"] = c["canned_good"]
                elif a.canned == "bad":
                    row["answer"] = c["canned_bad"][0]["answer"]
                else:
                    ans = call(fn, c["user_message"], c["materials"], c)
                    if isinstance(ans, dict):
                        fed = str(ans.get("materials", fed))
                        ans = ans.get("answer")
                    if not isinstance(ans, str):
                        raise TypeError(f"adapter returned {type(ans).__name__}, expected str")
                    row["answer"] = ans
                row["materials"] = fed
            except Exception as exc:  # 保留调用错误并按空回复评分。
                row["answer"] = ""
                row["error"] = f"{type(exc).__name__}: {exc}"[:300]
            row["seconds"] = round(time.monotonic() - t0, 2)
            rows.append(row)
    output.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    print(f"{len(rows)} answers written to {output}; {sum(1 for r in rows if r.get('error'))} adapter errors")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--out", type=Path, default=RESULTS)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--only", help="逗号分隔的题号")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--adapter", help="真实模型适配器，如 eval.answer.adapter:answer")
    mode.add_argument("--canned", choices=["good", "bad"], help="使用题库中的正例或反例，不调用模型")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("重复次数至少为 1")
    try:
        run(args)
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
