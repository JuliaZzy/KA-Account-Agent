"""评测输入和默认输出以本模块的位置为准，命令行指定的相对路径仍按工作目录解释。"""

from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = EVAL_DIR / "fixtures"
DEMO_DIR = EVAL_DIR.parent / "fixtures" / "demo"
RESULTS_DIR = EVAL_DIR / "results"


def prepare_output(path: str | Path, *inputs: str | Path | None) -> Path:
    """先排除覆盖输入的情况，再为新检出的工作区创建输出目录。"""
    target = Path(path)
    if target.is_dir():
        raise ValueError(f"输出路径指向目录，请指定文件名：{target}")
    for source in inputs:
        if source is None:
            continue
        original = Path(source)
        if target.resolve() == original.resolve() or (
            target.exists() and original.exists() and target.samefile(original)
        ):
            raise ValueError(f"输出文件不能覆盖输入文件：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target
