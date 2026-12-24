FROM ghcr.io/astral-sh/uv:0.13.7-python3.12-trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 can-utils \
 && rm -rf /var/lib/apt/lists/* && useradd --system --uid 10001 cellwatch
WORKDIR /app
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 PYTHONUNBUFFERED=1 PATH=/app/.venv/bin:$PATH
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY dbc dbc
COPY src src
COPY deploy deploy
RUN uv sync --frozen --no-dev --no-editable
USER cellwatch
