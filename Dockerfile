# One image for every Arlo process: the query service + UI (`arlo serve`),
# the sync job (`arlo sync`) and the MCP server (`arlo mcp`).
# Configuration and secrets come only from environment variables.
#
# The weekly sync runs inside `arlo serve` (ARLO_SYNC_SCHEDULE) or as a job
# (deploy/k8s/arlo-sync.yaml). Either way it needs no volume: it restores the corpus
# from the database and runs the latest code from GitHub (`python -m arlo.bootstrap sync`),
# falling back to the code in this image.
# Build for the cluster (amd64) and local testing (arm64):
#   docker buildx build --platform linux/amd64,linux/arm64 -t <registry>/arlo:1.1.0 --push .
FROM python:3.12-slim

# git: the git connector clones the doc repositories.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 arlo
WORKDIR /app

# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml README.md ./
COPY src/arlo/__init__.py src/arlo/__init__.py
RUN pip install --no-cache-dir ".[gdrive]" && pip uninstall -y arlo

COPY src ./src
COPY config ./config
RUN pip install --no-cache-dir --no-deps ".[gdrive]"

# Port 8000 and the weekly sync (Saturday 08:00 UTC (midnight Pacific)) are what the platform's Container
# Manager expects of a long-running service (deploy/byoc/). ARLO_SYNC_SCHEDULE="" turns it off.
ENV ARLO_DATA_DIR=/data \
    ARLO_SOURCES_FILE=/app/config/sources.yaml \
    ARLO_SYNC_SCHEDULE="0 8 * * 6" \
    PYTHONUNBUFFERED=1
RUN mkdir -p /data && chown arlo:arlo /data
USER arlo
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)" || exit 1

LABEL org.opencontainers.image.source="https://github.com/arango-solutions-org/arlo" \
      org.opencontainers.image.title="arlo"
ENTRYPOINT ["arlo"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000"]
