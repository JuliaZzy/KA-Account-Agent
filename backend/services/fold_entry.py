"""折叠任务的进程入口。

聊天 worker 每次执行都是一次新的事件循环，回复返回后循环就关掉。
折叠不能留在那次循环里，所以 Celery 任务从这里单独跑。
"""

from __future__ import annotations

import asyncio
import logging
import time

from celery.exceptions import SoftTimeLimitExceeded

from ..db import Database

log = logging.getLogger(__name__)


def run_fold(
    db: Database, session_id: str, run_id: str | None, failures: int | None = None, *,
    started: float | None = None,
) -> None:
    started = time.monotonic() if started is None else started
    asyncio.run(_guarded(db, session_id, run_id, failures, started))


async def _guarded(db: Database, session_id: str, run_id: str | None, failures: int | None, started: float) -> None:
    from ..memory import fold_session_async

    try:
        # 路由在真正调用时才打开 qwen_client()，并在当前事件循环关闭它。
        await fold_session_async(db, None, session_id, run_id, failures, started=started)
    except SoftTimeLimitExceeded:
        raise
    except Exception:
        log.exception("fold task failed session_id=%s", session_id)
