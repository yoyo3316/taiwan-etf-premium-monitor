# 台灣 ETF 折溢價監控 v2.2 — Docker image
# Build from repo root:  docker build -f v2/Dockerfile .
# (docker-compose.yml in this directory already sets that context.)
#
# Security notes:
#   * Only the two files the app needs are copied. The previous
#     `COPY v2/ ./v2/` would have baked any stray v2/.env, DB, backup or
#     log present at build time into the image layers.
#   * Runs as a fixed non-root uid/gid (10001) so the data volume has a
#     stable owner across rebuilds.
#   * live_fetch_enabled stays false in the shipped config.json; enabling
#     formal fetching requires data-source authorisation first. Nothing in
#     this image flips it on.
#   * Base image tag floats within 3.12-slim; pin a digest in your own
#     deployment pipeline if you need bit-for-bit reproducibility
#     (no digest is hard-coded here because it could not be verified
#     against the registry from the authoring environment).
FROM python:3.12-slim

ARG GIT_COMMIT=unknown

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ETF_DATA_DIR=/data \
    ETF_CONFIG=/app/v2/config.json \
    GIT_COMMIT=${GIT_COMMIT}

RUN groupadd --gid 10001 etfmon \
 && useradd --uid 10001 --gid 10001 --system --no-create-home \
      --shell /usr/sbin/nologin etfmon \
 && mkdir -p /data \
 && chown etfmon:etfmon /data \
 && chmod 0750 /data

# Program + config only, owned by root and read-only for the service user.
COPY --chown=root:etfmon --chmod=0644 v2/server.py v2/config.json ./v2/

USER etfmon:etfmon
EXPOSE 8765
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD python3 -c "import urllib.request,json; d=json.load(urllib.request.urlopen('http://127.0.0.1:8765/health/live',timeout=8)); raise SystemExit(0 if d.get('ok') else 1)"

# Bind 0.0.0.0 *inside the container network namespace only*. This is
# required for Docker port publishing to reach the app (the proxy dials
# the container IP, not its loopback); binding 127.0.0.1 here silently
# breaks the published port. The public-exposure boundary is the host
# side: docker-compose.yml publishes "127.0.0.1:8765:8765" (host loopback
# only). Never publish this port as "8765:8765" and never run with
# --network host unless you also change this back to --host 127.0.0.1.
CMD ["python3", "v2/server.py", "--serve", "--host", "0.0.0.0", "--port", "8765"]
