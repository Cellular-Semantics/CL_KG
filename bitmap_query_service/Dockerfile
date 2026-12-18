# syntax=docker/dockerfile:1
FROM python:3.13-slim

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# Install locked runtime dependencies first so this layer is cached
# until pyproject.toml or uv.lock change. uv and its download cache are
# mounted for the sync steps only, so neither ends up in the image.
COPY pyproject.toml uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.0,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.0,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

ENV PATH="/app/.venv/bin:$PATH"
ENV BITMAP_DIR=/app/bitmaps
ENV PORT=8000

CMD ["uvicorn", "bitmap_query_service.main:app", "--host", "0.0.0.0", "--port", "8000"]
