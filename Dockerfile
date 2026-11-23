FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    POLYGATE_PORT=8000 \
    POLYGATE_LOG_FORMAT=json

RUN groupadd --system --gid 10001 polygate \
    && useradd --system --uid 10001 --gid polygate --create-home polygate

WORKDIR /app

COPY requirements.lock.txt ./
RUN python -m pip install --no-cache-dir -r requirements.lock.txt

COPY --chown=polygate:polygate . /app
RUN mkdir -p /app/data \
    && chown -R polygate:polygate /app/data

USER 10001:10001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()"]

CMD ["python", "run.py"]
