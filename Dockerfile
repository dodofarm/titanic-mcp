FROM ghcr.io/astral-sh/uv:python3.14-trixie-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /build

# Copy package files
COPY pyproject.toml uv.lock ./
COPY src/ ./src/

# Build the package wheel (it includes titanic.db) and export the locked dependencies
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /wheels && \
    uv export --frozen --no-dev --no-emit-project --output-file /wheels/requirements.txt

FROM python:3.14-slim-trixie

# Lambda Web Adapter runs as a Lambda extension and forwards each invocation to port 8000.
# Outside Lambda nothing starts it, so the same image also runs with `docker run`.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 /lambda-adapter /opt/extensions/lambda-adapter
ENV AWS_LWA_PORT=8000 \
    AWS_LWA_READINESS_CHECK_PATH=/ping \
    PYTHONUNBUFFERED=1

RUN useradd --create-home --uid 1000 appuser

# Install the locked dependencies, then the wheel
COPY --from=builder /wheels/ /tmp/wheels/
RUN pip install --no-cache-dir --require-hashes -r /tmp/wheels/requirements.txt && \
    pip install --no-cache-dir --no-deps /tmp/wheels/*.whl && \
    rm -rf /tmp/wheels

USER appuser
WORKDIR /app
EXPOSE 8000

CMD ["titanic-mcp"]
