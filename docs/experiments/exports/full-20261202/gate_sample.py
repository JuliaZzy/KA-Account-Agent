"""旁路记录 Redis 闸门占用，不修改闸门或实验任务。"""

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from backend.redis_store import client


parser = argparse.ArgumentParser()
parser.add_argument("--out", required=True)
parser.add_argument("--stop-file", required=True)
args = parser.parse_args()
redis = client()
with Path(args.out).open("w") as stream:
    while not Path(args.stop_file).exists():
        keys = sorted(redis.scan_iter("gate:*"))
        values = {}
        for key in keys:
            if redis.type(key) in {"zset", b"zset"}:
                name = key.decode() if isinstance(key, bytes) else key
                values[name] = redis.zcard(key)
        stream.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "gates": values}) + "\n")
        stream.flush()
        time.sleep(2)
