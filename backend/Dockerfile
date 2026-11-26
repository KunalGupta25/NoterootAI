FROM python:3.12-slim

WORKDIR /app

# Trust X-Forwarded-For only from private-network peers (Dokploy's Traefik reaches the container over the
# Docker network). The real visitor IP then drives rate limiting, and a client hitting a published port
# directly cannot spoof it.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    FORWARDED_ALLOW_IPS="127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ .

RUN useradd --create-home appuser && chown -R appuser /app
USER appuser

EXPOSE 8000

CMD ["sh", "-c", "exec gunicorn --workers 1 --timeout 120 --graceful-timeout 20 --keep-alive 30 --worker-tmp-dir /dev/shm --worker-class uvicorn.workers.UvicornWorker --bind 0.0.0.0:${PORT:-8000} main:app"]

