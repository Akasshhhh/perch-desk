FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Build context is the repo root (docker-compose), so the app and its config are
# both available. `load_models_config` resolves the repo layout to /config.
COPY backend/pyproject.toml ./
COPY backend/app ./app

RUN pip install --no-cache-dir .

# The model routing config is data, not code: the image must carry it or every
# run dies at import time with FileNotFoundError.
COPY config /config

EXPOSE 8000

# No secrets in the image: DATABASE_URL / NETWORK / model keys arrive from the
# environment (compose env_file) at run time.
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
