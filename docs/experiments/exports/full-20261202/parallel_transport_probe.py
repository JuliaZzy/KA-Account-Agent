"""用并发 5 的十个最短 SDK 请求隔离流式连接问题，不经过应用路由或熔断。"""

import asyncio
import json
import time
from pathlib import Path

from backend.llm.client import QwenClient


async def main():
    semaphore = asyncio.Semaphore(5)

    async def probe(index):
        async with semaphore:
            start = time.monotonic()
            row = {"index": index, "stream": bool(index % 2)}
            client = QwenClient()
            try:
                async def invoke():
                    result = await client.chat_completion(model="qwen3.7-flash",
                        messages=[{"role": "user", "content": "请只回复：确认"}],
                        extra_body={"enable_thinking": False}, stream=row["stream"])
                    if row["stream"]:
                        async for _ in result:
                            pass
                await asyncio.wait_for(invoke(), 30)
                row["status"] = 200
            except Exception as error:
                chain = []
                while error is not None and len(chain) < 6:
                    chain.append({"type": type(error).__module__ + "." + type(error).__name__,
                                  "message": str(error)[:160]})
                    error = error.__cause__
                row["errors"] = chain
            finally:
                await client.aclose()
            row["seconds"] = round(time.monotonic() - start, 3)
            return row

    rows = await asyncio.gather(*(probe(index) for index in range(10)))
    Path(__file__).with_suffix(".json").write_text(json.dumps(rows, ensure_ascii=False, indent=2))
    print(json.dumps(rows, ensure_ascii=False))


asyncio.run(main())
