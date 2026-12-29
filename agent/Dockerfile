FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
RUN useradd --system --uid 10001 mesh && mkdir /state && chown mesh /state
USER mesh

EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/internal/v1/health')"
CMD ["sh", "-c", "exec uvicorn app.main:app --host ${MESH_LISTEN_HOST:-0.0.0.0} --port ${MESH_API_PORT:-8787}"]
