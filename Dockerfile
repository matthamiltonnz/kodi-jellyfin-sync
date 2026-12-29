FROM python:3.12-slim

# tzdata is required for zoneinfo (Kodi reports lastplayed in local time)
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Pacific/Auckland

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src

RUN useradd --create-home --uid 1000 sync \
    && mkdir -p /data /config \
    && chown -R sync:sync /data /config /app
USER sync

VOLUME ["/data"]

# --config is optional: without it the service is configured from env vars
ENTRYPOINT ["python", "-m", "src.main"]
CMD ["--config", "/config/config.yaml"]
