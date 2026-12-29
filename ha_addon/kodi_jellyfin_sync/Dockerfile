# Supervisor 2026.x builds local apps straight from this Dockerfile: the base
# image is declared here (build.yaml is deprecated and no longer needed).
FROM python:3.12-slim

# tzdata is needed by Python's zoneinfo (Kodi reports lastplayed in local time)
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src ./src

# Supervisor mounts the persistent add-on data directory at /data and writes
# the add-on options to /data/options.json, which src/config.py picks up.
CMD ["python", "-m", "src.main"]
