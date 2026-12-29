# Linux-образ сервера: Python + Playwright + headless Chromium (Edge в Linux не используется).
#   docker build -t dtek-server .
#   docker run -d --name dtek -p 127.0.0.1:8080:8080 -v dtek-data:/data \
#     -v /etc/dtek/fcm.json:/secrets/fcm.json:ro -e DTEK_FCM_CREDENTIALS=/secrets/fcm.json --restart unless-stopped dtek-server
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DTEK_HOST=0.0.0.0 \
    DTEK_PORT=8080 \
    DTEK_BROWSER=chromium \
    DTEK_DB=/data/subscriptions.db

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && playwright install --with-deps chromium-headless-shell \
 && useradd --create-home app \
 && mkdir /data && chown app /data
COPY dtek_server ./dtek_server

USER app
VOLUME /data
EXPOSE 8080
CMD ["python", "-m", "dtek_server"]
