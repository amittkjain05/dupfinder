# SPDX-License-Identifier: Apache-2.0
# Two stages:
#   1. "build" installs the Python dependencies into /opt/deps.
#   2. The final image gets only those dependencies and the app code, on a small Alpine base
#      with the latest security updates. pip and setuptools are removed (not needed to run),
#      and the server runs as an unprivileged user (uid 10001) with a read-only filesystem.

# ---------------------------------------------------------------- build stage
FROM python:3.13-alpine AS build

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.txt /tmp/requirements.txt
RUN pip install --target /opt/deps -r /tmp/requirements.txt

# ---------------------------------------------------------------- runtime stage
FROM python:3.13-alpine

LABEL org.opencontainers.image.title="DupFinder server" \
      org.opencontainers.image.source="https://github.com/amittkjain05/dupfinder" \
      org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/deps

# Security updates, remove pip/setuptools, add the unprivileged user the server runs as.
RUN apk upgrade --no-cache \
 && python -m pip uninstall -y pip setuptools wheel \
 && addgroup -S -g 10001 dupfinder \
 && adduser -S -D -H -u 10001 -G dupfinder -h /nonexistent -s /sbin/nologin dupfinder

# Dependencies and code belong to root and are read-only for the app user, so a bug can't change them.
COPY --from=build --chown=root:root /opt/deps /opt/deps
WORKDIR /srv
COPY --chown=root:root --chmod=a=rX app ./app

USER 10001:10001

# Port 8080 is above 1024, so no NET_BIND_SERVICE capability is needed.
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"]

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-server-header"]
