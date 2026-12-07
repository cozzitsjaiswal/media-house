FROM ghcr.io/astral-sh/uv:0.13.0 AS uv
FROM python:3.12.3-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

COPY --from=uv /uv /uvx /bin/
COPY .python-version pyproject.toml uv.lock README.md ./
COPY media_house ./media_house
COPY media_house_api ./media_house_api
COPY tests ./tests
COPY media_house_complete_documentation/media_house_starter/schemas/client_requirements.schema.json ./media_house_complete_documentation/media_house_starter/schemas/client_requirements.schema.json

RUN uv sync --locked --no-dev --no-editable \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown -R app:app /app /data

USER app
VOLUME ["/data"]
# Snapshots belong on the volume with the databases: without this the app's
# relative default would land in the container's writable layer and vanish on
# restart. This image runs uvicorn only — it schedules no backups.
ENV MEDIA_HOUSE_DB=/data/media_house.sqlite3 \
    MEDIA_HOUSE_AUTH_DB=/data/auth.sqlite3 \
    MEDIA_HOUSE_JOBS_DB=/data/jobs.sqlite3 \
    MEDIA_HOUSE_BACKUPS_DIR=/data/.media_house/backups

ENTRYPOINT ["python", "-m", "uvicorn", "media_house_api.main:create_app_for_prod", "--factory", "--host", "0.0.0.0", "--port", "8000"]
