FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY public/ ./public/

RUN groupadd --gid 10001 repartos && useradd --uid 10001 --gid repartos --no-create-home repartos && mkdir -p /data && chown repartos:repartos /data

ENV PORT=4568 DATA_DIR=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 ENABLE_TELEGRAM=1 TZ=America/Argentina/Cordoba
USER repartos

EXPOSE 4568
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4568/health/ready', timeout=3)"

CMD ["python", "server.py"]
