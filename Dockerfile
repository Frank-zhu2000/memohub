# syntax=docker/dockerfile:1
FROM python:3.12-slim AS runtime

ARG UV_VERSION=0.12.13
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG UV_DEFAULT_INDEX=https://pypi.org/simple

ENV PYTHONUTF8=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON=/usr/local/bin/python3 \
    MEMOHUB_HOST=0.0.0.0 \
    MEMOHUB_PORT=8765 \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY src ./src

RUN python -m pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" "uv==${UV_VERSION}" \
    && if [ "${UV_DEFAULT_INDEX}" = "https://pypi.org/simple" ]; then \
         uv sync --frozen --no-dev --extra team --no-editable; \
       else \
         uv sync --no-dev --extra team --no-editable --default-index "${UV_DEFAULT_INDEX}"; \
       fi \
    && groupadd --system memohub \
    && useradd --system --gid memohub --create-home --home-dir /home/memohub memohub \
    && chown -R memohub:memohub /app

USER memohub

EXPOSE 8765

CMD ["memohub-api"]
