# SPDX-License-Identifier: Apache-2.0
# The official PostgreSQL 16 image with two hardening changes:
#   * Alpine security updates applied at build time
#   * gosu removed: it is only used to drop from root to "postgres", and this image is
#     always started directly as the postgres user (uid 70, see docker-compose.yml)
FROM postgres:19-alpine

RUN apk upgrade --no-cache \
 && rm -f /usr/local/bin/gosu

USER 70:70

HEALTHCHECK --interval=10s --timeout=5s --start-period=20s \
  CMD pg_isready -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-postgres}" || exit 1
