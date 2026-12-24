FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md cli.py ./
COPY neptune/ neptune/
# Normal bridge requests use Playwright's HTTP driver; no browser is installed.
RUN pip install --no-cache-dir '.[api,playwright]'
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-m", "neptune.healthcheck"]
CMD ["python", "-m", "uvicorn", "neptune.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log", "--no-proxy-headers"]
