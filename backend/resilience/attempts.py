"""统一次数口径：max_attempts 包含首次，三次尝试只允许两次重试。"""

MAX_ATTEMPTS = 3
MAX_RETRIES = MAX_ATTEMPTS - 1
