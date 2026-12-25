FROM python:3.12-slim-bookworm AS build
WORKDIR /build
COPY pyproject.toml uv.lock README.md ./
COPY packages/ ./packages/
RUN pip install --no-cache-dir uv \
    && uv export --frozen --package hecate-runner --no-dev --no-emit-workspace --output-file /tmp/runner-requirements.txt \
    && pip install --no-cache-dir -r /tmp/runner-requirements.txt \
    && pip install --no-cache-dir --no-deps ./packages/hecate-runtime ./packages/hecate-governance \
       ./packages/hecate-durable ./packages/hecate-deepagents ./packages/hecate-runner

FROM python:3.12-slim-bookworm
COPY --from=build /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/python", "-IB", "-m", "hecate_runner.isolated_harness"]
