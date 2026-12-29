FROM python:3.13.12-slim AS base
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/src
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM base AS test
COPY requirements-dev.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY src src
COPY tests tests
CMD ["sh", "-c", "ruff check . && pytest -q"]

FROM base AS app
COPY src src
USER 65532:65532
CMD ["uvicorn", "archive.receiver:app", "--host", "0.0.0.0", "--port", "4318", "--no-access-log"]
