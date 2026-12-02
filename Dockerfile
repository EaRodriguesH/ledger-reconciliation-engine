FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LRE_DB_PATH=/data/ledger_reconciliation.db

WORKDIR /app

RUN groupadd --system appuser && useradd --system --gid appuser --create-home appuser \
    && mkdir -p /data && chown -R appuser:appuser /data /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir .

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "--factory", "ledger_reconciliation.api.app:create_app", "--host", "0.0.0.0", "--port", "8000"]
