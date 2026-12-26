# API 镜像内包含迁移、测试、目录构建与评测工具。
# Compose 挂载源码后会覆盖镜像的包信息，PYTHONPATH 仍让模块从 /app 导入。
# 构建时可在 Compose 中设置基础镜像与软件包源。
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY pyproject.toml README.md alembic.ini ./
COPY backend ./backend
COPY scripts ./scripts
COPY eval ./eval
COPY fixtures/demo/*.md ./fixtures/demo/
COPY tests ./tests

ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" -e ".[contract,dev,catalog]"

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8000"]
