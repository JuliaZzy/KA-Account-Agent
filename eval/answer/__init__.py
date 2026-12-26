"""只评测统一作答步骤，题目自带上游结果，无需重放工具调用。"""

from eval.paths import EVAL_DIR, RESULTS_DIR

CASES = EVAL_DIR / "answer" / "cases.jsonl"
RESULTS = RESULTS_DIR / "answer" / "answers.jsonl"
