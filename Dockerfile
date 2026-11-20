FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY collector.py service.py api.py ./

# Output: /data/letterboxd.db and /data/exports/*.csv
VOLUME /data
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
EXPOSE 8098
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s CMD python -c "import os,sys,urllib.request; p=os.environ.get('API_PORT','8098') or '8098'; sys.exit(0) if p=='0' else urllib.request.urlopen('http://127.0.0.1:%s/health' % p, timeout=4)"

# Default: weekly Jellyfin-driven collection + JSON API (see service.py).
ENTRYPOINT ["python", "/app/service.py"]
CMD ["daemon"]
