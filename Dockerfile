# NovaRetail IT Support Copilot
#   docker build -t it-copilot .
#   docker run --env-file .env -p 8000:8000 it-copilot
FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

# Dependencies first, from the lockfile only, without dev tools (better layer caching).
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# Application files only. .env is never copied (see also .dockerignore).
COPY src ./src
COPY frontend ./frontend
COPY scripts ./scripts
COPY alembic.ini ./
COPY migrations ./migrations
COPY data/sample_kb ./data/sample_kb
RUN uv sync --frozen --no-dev

# Non-root user; data/ must be writable for the SQLite audit database.
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin app \
    && chown -R app:app /app/data

USER app
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

# Migrations are a separate step: docker run --env-file .env it-copilot alembic upgrade head
# One worker: the rate limiters keep their state in memory.
# Behind a reverse proxy, set FORWARDED_ALLOW_IPS to the proxy's address so client IPs are correct.
CMD ["uvicorn", "it_copilot.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
