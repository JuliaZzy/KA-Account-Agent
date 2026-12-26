"""从聊天 HTTP 请求到业务结果的端到端评测。"""

import json
from pathlib import Path

from eval.paths import EVAL_DIR, RESULTS_DIR

HERE = EVAL_DIR / "chat"
CASES = HERE / "cases.jsonl"
RESULTS = RESULTS_DIR / "chat"
PHASES = {
    "pre": ("any", "pre_contract"),
    "post": ("post_contract",),
    "ingest": ("ingest",),
    "ingest-check": ("ingest",),
}


def read_rows(path: str | Path) -> list[dict]:
    with Path(path).open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def select_cases(cases: list[dict], split: str | None, only: str | None) -> list[dict]:
    """日常回归只跑核心和开发题，显式题号也不能越过分组限制。"""
    wanted = set(split.split(",")) if split else {"core", "dev"}
    names = set(only.split(",")) if only else None
    return [
        case
        for case in cases
        if case.get("split", "core") in wanted and (names is None or case["id"] in names)
    ]
