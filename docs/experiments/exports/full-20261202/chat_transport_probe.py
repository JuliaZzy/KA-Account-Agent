"""小样本比较原始 HTTP 与 SDK 的真实聊天连接，不改变应用配置和熔断。"""

import asyncio
import json
import time
from pathlib import Path

import httpx

from backend.config import vendor_endpoint
from backend.llm.client import QwenClient


async def main():
    endpoint = vendor_endpoint("qwen")
    results = []
    messages = [{"role": "user", "content": "请只回复：确认"}]
    for transport in ["httpx", "sdk"]:
        for attempt in range(3):
            start = time.monotonic()
            row = {"transport": transport, "attempt": attempt + 1}
            try:
                if transport == "httpx":
                    async with httpx.AsyncClient(timeout=30) as client:
                        response = await client.post(endpoint.base_url.rstrip("/") + "/chat/completions",
                                                     headers={"Authorization": "Bearer " + endpoint.api_key},
                                                     json={"model": "qwen3.7-flash", "messages": messages,
                                                           "max_tokens": 8, "enable_thinking": False})
                        row["status"] = response.status_code
                else:
                    client = QwenClient()
                    try:
                        await asyncio.wait_for(client.chat_completion(model="qwen3.7-flash", messages=messages,
                                                                       extra_body={"enable_thinking": False}), 30)
                        row["status"] = 200
                    finally:
                        await client._client.close()
            except Exception as error:
                chain = []
                while error is not None and len(chain) < 6:
                    chain.append({"type": type(error).__module__ + "." + type(error).__name__,
                                  "message": str(error)[:160]})
                    error = error.__cause__
                row["errors"] = chain
            row["seconds"] = round(time.monotonic() - start, 3)
            results.append(row)
    Path(__file__).with_suffix(".json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(json.dumps(results, ensure_ascii=False))


asyncio.run(main())
