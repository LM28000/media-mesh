FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY gateway/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY gateway/app ./app
COPY web ./web
RUN useradd --system --uid 10001 mesh && mkdir /data && chown mesh /data
USER mesh

EXPOSE 8788
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8788/healthz')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8788", "--proxy-headers"]
