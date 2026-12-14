FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8086

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY firmware_core.py web_app.py /app/
COPY templates/index.html /app/templates/index.html
COPY static/workbench.css static/workbench.js /app/static/

RUN mkdir -p /app/config /app/firmware /app/logs /app/data/tsr /app/data/state

EXPOSE 8086

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.getenv('APP_PORT', '8086'), timeout=3).read()" || exit 1

CMD ["sh", "-c", "gunicorn --workers 1 --threads 8 --timeout 120 --bind ${APP_HOST:-0.0.0.0}:${APP_PORT:-8086} web_app:app"]
