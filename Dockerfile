FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tenant_client/ ./tenant_client/

RUN useradd --system --create-home --uid 10002 rekha \
    && mkdir -p /data && chown -R rekha:rekha /data /app
USER rekha

ENV STATE_FILE=/data/tenant_cursor.json \
    DOWNLOAD_DIR=/data/alerts \
    SINK_JSONL_PATH=/data/alerts.jsonl \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8080

ENTRYPOINT ["python", "-m", "tenant_client.web"]
