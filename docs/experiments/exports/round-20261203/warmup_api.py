"""打一次建会话，让 API 先单独跑完迁移，再进入并发实验。"""

import time

import httpx


def main() -> None:
    last = "no response"
    for _ in range(8):
        try:
            response = httpx.post(
                "http://api:8000/api/sessions",
                json={"partnership_id": "ps-liancai-01", "user_id": "user-liancai-chen"},
                timeout=30,
            )
            last = str(response.status_code)
            if response.status_code < 500:
                print(last)
                return
        except Exception as error:
            last = type(error).__name__
        time.sleep(2)
    raise SystemExit(last)


if __name__ == "__main__":
    main()
