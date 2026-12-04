# Cold Archive Reader - FastAPI service image.
# The archive data is bind-mounted at /data (read-only); per-request spool
# files live in /tmp/spool and are deleted as soon as the response is sent.
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Application code (tools/ and tests/ are not needed at runtime).
COPY app ./app

# Run as an unprivileged user; the bind-mounted /data only needs world-readable
# slice/manifest files (the seeders write 0644/0755 by default).
RUN groupadd --system --gid 10001 appuser \
    && useradd --system --uid 10001 --gid appuser --home /home/appuser --create-home appuser \
    && mkdir -p /tmp/spool \
    && chown -R appuser:appuser /tmp/spool

USER appuser

EXPOSE 8000

# slim images do not include curl; use the stdlib for the health check.
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
