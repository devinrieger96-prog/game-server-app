FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/config SERVERS_DIR=/servers BACKUPS_DIR=/backups PORT=8098 \
    PUID=99 PGID=100 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
# tzdata so times on the page follow Unraid's time zone (TZ).
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN chmod +x /app/entrypoint.sh
VOLUME /config
EXPOSE 8098
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8098/healthz')" || exit 1
ENTRYPOINT ["/app/entrypoint.sh"]
# One worker: the server checks and the "what's running" state live in this process.
CMD ["sh", "-c", "gunicorn -w 1 --threads 16 --timeout 300 -b 0.0.0.0:${PORT} app:app"]
