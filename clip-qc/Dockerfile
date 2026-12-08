FROM python:3.12-slim-bookworm

# Release channel baked at build time; the compose file can override it at
# runtime. v2 is the fixed log-pipeline release (stderr -> per-job file).
ARG RELEASE=v2
ENV QC_RELEASE=${RELEASE} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    QC_DATA_DIR=/data \
    QC_SAMPLES_DIR=/samples \
    QC_ALLOWED_ROOTS=/samples:/data \
    QC_LOG_MODE=file \
    QC_PACKAGE_MAX_BYTES=536870912 \
    QC_PACKAGE_MAX_ENTRIES=64

WORKDIR /app

# strace is included so the blocked-write investigation from the runbook can
# be performed inside the container. docker-compose.yml grants SYS_PTRACE.
RUN apt-get update \
    && apt-get install -y --no-install-recommends strace ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY app /app/app
COPY tools /app/tools
COPY samples /app/samples

# Ensure the fixtures exist in the image at the runtime sample root even when
# `docker compose` bind-mounts ./samples (the shipped ./samples already has
# them, so this mainly covers plain `docker run`).
RUN python -I /app/tools/make_fixtures.py --out /samples --only-missing

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=4s --start-period=15s --retries=30 \
    CMD python -I -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
