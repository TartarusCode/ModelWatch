FROM python:3.12-slim

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY modelwatch ./modelwatch

RUN pip install --no-cache-dir .

WORKDIR /workspace
ENTRYPOINT ["modelwatch"]
CMD ["--help"]
