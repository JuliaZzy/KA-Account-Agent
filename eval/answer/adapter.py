"""只调用一次 ANSWER，返回开场白后处理前的回复，以及真正发给模型的材料。

没有任务结果时只发用户原话，评分时以本次实际输入为准。
"""

from __future__ import annotations

import asyncio

from backend.llm.calls import qwen_text_async
from backend.orchestrator.prompt import ANSWER


def answer(user_message: str, materials: str, case: dict) -> dict[str, str]:
    del case
    sent = materials if materials.strip() else user_message
    text = asyncio.run(
        qwen_text_async(
            system=ANSWER,
            messages=[{"role": "user", "content": sent}],
            on_text=lambda *_args, **_kwargs: None,
            purpose="orchestrator.answer",
        )
    )
    return {"answer": text.strip(), "materials": sent}
