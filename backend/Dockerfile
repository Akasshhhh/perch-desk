FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first (the app itself is installed in editable-free form below).
COPY pyproject.toml ./
COPY app ./app

RUN pip install --no-cache-dir .

EXPOSE 8000

# No secrets in the image: DATABASE_URL / NETWORK / model keys arrive from the
# environment (compose env_file) at run time.
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
