"""折叠任务的进程入口。

聊天 worker 每次执行都是一次新的事件循环，回复返回后循环就关掉。
折叠不能留在那次循环里，所以 Celery 任务从这里单独跑。
"""

from __future__ import annotations

import asyncio
import logging

from ..db import Database

log = logging.getLogger(__name__)


def run_fold(db: Database, session_id: str, run_id: str | None, failures: int | None = None) -> None:
    asyncio.run(_guarded(db, session_id, run_id, failures))


async def _guarded(db: Database, session_id: str, run_id: str | None, failures: int | None) -> None:
    from ..llm.client import qwen_client
    from ..memory import fold_session_async

    try:
        await fold_session_async(db, qwen_client(), session_id, run_id, failures)
    except Exception as exc:
        if type(exc).__name__ == "SoftTimeLimitExceeded":
            raise
        log.exception("fold task failed session_id=%s", session_id)
