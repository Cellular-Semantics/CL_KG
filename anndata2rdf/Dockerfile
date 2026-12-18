# syntax=docker/dockerfile:1
# Every dependency in uv.lock installs from a wheel (or is pure Python), so the
# slim base needs no compiler or system packages.
FROM python:3.12-slim

SHELL ["/bin/bash", "-c"]

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# uv and its download cache are mounted for this step only, so neither ends up
# in the image.
COPY pyproject.toml uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.0,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

RUN mkdir -p src/config src/curated_data src/dataset src/graph src/bitmaps

COPY src/csv_parser.py ./src
COPY src/bitmap_builder.py ./src
COPY src/pull_anndata.py ./src
COPY src/generate_rdf.py ./src
COPY src/process.py ./src

ENV PATH="/app/.venv/bin:$PATH"

CMD ["python", "src/process.py"]
