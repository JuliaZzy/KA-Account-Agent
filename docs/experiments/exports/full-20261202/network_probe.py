"""只读探测配置中的模型服务，不发送聊天、不输出凭据或响应正文。"""

import asyncio
import importlib.metadata
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from backend.config import vendor_endpoint


async def main():
    endpoint = vendor_endpoint("qwen")
    output = {"host": urlsplit(endpoint.base_url).hostname,
              "proxy_configured": {key: bool(os.environ.get(key)) for key in
                                   ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"]},
              "packages": {}, "probes": []}
    for package in ["openai", "httpx", "httpx2", "httpcore2"]:
        try:
            output["packages"][package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            pass
    for trust_env in [True, False]:
        for attempt in range(3):
            start = time.monotonic()
            row = {"trust_env": trust_env, "attempt": attempt + 1}
            try:
                async with httpx.AsyncClient(timeout=15, trust_env=trust_env) as client:
                    response = await client.get(endpoint.base_url.rstrip("/") + "/models",
                                                headers={"Authorization": "Bearer " + endpoint.api_key})
                    row["status"] = response.status_code
            except Exception as error:
                chain = []
                while error is not None and len(chain) < 6:
                    chain.append({"type": type(error).__module__ + "." + type(error).__name__,
                                  "message": str(error)[:160]})
                    error = error.__cause__
                row["errors"] = chain
            row["seconds"] = round(time.monotonic() - start, 3)
            output["probes"].append(row)
    Path(__file__).with_suffix(".json").write_text(json.dumps(output, ensure_ascii=False, indent=2))
    print(json.dumps(output, ensure_ascii=False))


asyncio.run(main())
