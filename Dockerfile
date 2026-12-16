FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OAE_FRONTEND_DIR=/app/frontend \
    PORT=8000
WORKDIR /app

# Locked runtime dependencies first (better layer caching), then the
# package itself as a regular (non-editable) install so the image runs
# exactly what a wheel install would run.
COPY pyproject.toml requirements.lock.txt README.md LICENSE ./
COPY src ./src
RUN pip install --require-hashes -r requirements.lock.txt \
    && pip install --no-deps .

COPY frontend ./frontend
COPY migrations ./migrations

RUN useradd --create-home --uid 10001 oae \
    && mkdir -p /app/data \
    && chown -R oae:oae /app
USER oae

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('PORT', '8000')}/health\", timeout=3).read()"

# Respect $PORT when the platform injects one (Enzonic/Render/Fly/Cloud Run);
# defaults to 8000 for plain `docker run` / compose.
CMD ["sh", "-c", "exec uvicorn oae.api.app:app --host 0.0.0.0 --port ${PORT:-8000}"]
