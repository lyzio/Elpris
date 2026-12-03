FROM docker.io/library/python:3.13-slim

LABEL org.opencontainers.image.title="Elpris" \
      org.opencontainers.image.description="Swedish electricity prices, weather and ENTSO-E analysis, and charging-price notifications" \
      org.opencontainers.image.source="https://github.com/lyzio/Elpris" \
      org.opencontainers.image.licenses="AGPL-3.0-only"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/data/elpris.db \
    TZ=Europe/Stockholm

WORKDIR /app
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ .

VOLUME /data
EXPOSE 8000
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--access-logfile", "-", "app:app"]
