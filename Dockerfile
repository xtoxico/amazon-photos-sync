FROM python:3.12-slim

ENV TZ=Europe/Madrid \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir httpx

WORKDIR /tmp
COPY aphotos_sync.py /app/aphotos_sync.py

ENTRYPOINT ["python3", "/app/aphotos_sync.py"]
