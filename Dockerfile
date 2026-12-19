# Charon production image: bot + API + scheduler in one process.
#   docker compose --profile app up -d          (with the bundled Postgres)
#   docker run --env-file .env -p 8000:8000 charon   (with Neon or another Postgres)

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv

WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project

COPY alembic.ini main.py ./
COPY migrations ./migrations
COPY charon ./charon
COPY config/charon.example.toml ./config/charon.example.toml

# Run as an unprivileged user; uploads wait in data/ until they're transcribed.
RUN useradd --create-home --uid 10001 charon \
    && mkdir -p /app/data/uploads \
    && chown -R charon:charon /app/data
USER charon

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status == 200 else 1)"

# Apply migrations, then start. `exec` makes Charon PID 1 so it receives SIGTERM
# and shuts down cleanly on `docker stop`.
CMD ["sh", "-c", "alembic upgrade head && exec python main.py"]
