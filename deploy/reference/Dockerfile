FROM python:3.12-slim-bookworm AS python
FROM postgres:16

COPY --from=python /usr/local/ /usr/local/
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libexpat1 libsqlite3-0 \
    && rm -rf /var/lib/apt/lists/*
RUN python -m pip install --no-cache-dir uv==0.13.10

WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never UV_PYTHON=/usr/local/bin/python \
    UV_LINK_MODE=copy PATH="/app/.venv/bin:$PATH"
COPY pyproject.toml uv.lock README.md ./
COPY packages/ packages/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-default-groups --no-install-workspace --extra scheduling --extra observability
COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-default-groups --extra scheduling --extra observability
COPY alembic.ini ./
COPY alembic/ alembic/
COPY deploy/reference/start.py deploy/reference/seed.py deploy/reference/dispatch_probe.py deploy/reference/

ENTRYPOINT []
CMD ["uvicorn", "hecate.main:app", "--host", "0.0.0.0", "--port", "8000"]
