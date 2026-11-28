# Remote API server only (no desktop window in the image).
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    COOPAGENTS_HOME=/data \
    COOPAGENTS_HOST=0.0.0.0 \
    COOPAGENTS_PORT=8765

COPY coopagents /app/coopagents
COPY README.md /app/README.md

VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)"

CMD ["python", "-m", "coopagents", "serve", "--host", "0.0.0.0", "--port", "8765"]
