"""按当前价格表和已记录的用量重算成本，按类别及模型汇总。"""

from __future__ import annotations

import argparse
from collections import defaultdict

from backend.llm.pricing import call_cost_cny
from eval.chat import read_rows


def main(paths: list[str] | None = None) -> None:
    if paths is None:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("paths", nargs="+", help="待重算的聊天结果 JSONL 文件，可传入多个批次")
        paths = parser.parse_args().paths
    for path in paths:
        rows = read_rows(path)
        if not rows:
            print(f"{path} 为空")
            continue
        by_cat: dict[str, list[float]] = defaultdict(list)
        by_model: dict[str, float] = defaultdict(float)
        old_total = new_total = tokens = 0.0
        # 历史批次可能只有汇总，没有逐次调用。缺明细的样本不能按零成本拉低均值。
        available = [
            row for row in rows if isinstance((row.get("ledger") or {}).get("calls"), list)
        ]
        if len(available) != len(rows):
            print(f"{path}: 缺少逐次调用记录 {len(rows) - len(available)}/{len(rows)}，未计入重算")
        if not available:
            continue
        for r in available:
            cost = 0.0
            for c in (r.get("ledger") or {}).get("calls") or []:
                one = call_cost_cny(
                    c.get("provider") or "",
                    c.get("model") or "",
                    prompt_tokens=c.get("prompt_tokens") or 0,
                    completion_tokens=c.get("completion_tokens") or 0,
                    cache_hit_tokens=c.get("cache_hit_tokens"),
                    cache_miss_tokens=c.get("cache_miss_tokens"),
                    cache_creation_tokens=c.get("cache_creation_tokens"),
                )
                cost += one
                by_model[c.get("model") or "?"] += one
                old_total += c.get("cost_cny") or 0.0
                tokens += c.get("prompt_tokens") or 0
            by_cat[r["category"]].append(cost)
            new_total += cost
        n = len(available)
        print(
            f"{path}: {n} runs  recorded ¥{old_total / n:.5f}/run  current ¥{new_total / n:.5f}/run  "
            f"prompt tokens/run {tokens / n:.0f}"
        )
        print(
            "  by category:", {k: f"¥{sum(v) / len(v):.5f} (n={len(v)})" for k, v in sorted(by_cat.items())}
        )
        print("  by model share:", {k: f"{v / new_total:.0%}" for k, v in by_model.items() if new_total})


if __name__ == "__main__":
    main()
