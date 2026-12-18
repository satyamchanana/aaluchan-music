# syntax=docker/dockerfile:1

# ---- stage 1: fetch sockseek and verify its checksum ---------------------------------------
FROM debian:bookworm-slim AS sockseek
ARG TARGETARCH
ARG SOCKSEEK_VERSION=3.1.0
ARG SOCKSEEK_SHA256_X64=1a44d8b7d3c33497ad7e1cf71c845c16280e22b17ed549dc33658ede66ace264
RUN [ "${TARGETARCH:-amd64}" = "amd64" ] || { echo "this image supports linux/amd64 only (sockseek has no arm64 build)"; exit 1; }
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/sockseek.tgz \
      "https://github.com/fiso64/sockseek/releases/download/v${SOCKSEEK_VERSION}/sockseek_${SOCKSEEK_VERSION}_linux-x64.tar.gz" \
    && echo "${SOCKSEEK_SHA256_X64}  /tmp/sockseek.tgz" | sha256sum -c - \
    && mkdir /out && tar -xzf /tmp/sockseek.tgz -C /out && chmod +x /out/sockseek

# ---- stage 2: runtime -----------------------------------------------------------------------
FROM python:3.12-slim-bookworm
ARG SPOTDL_VERSION=4.6.0
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg tini gosu tzdata ca-certificates libicu72 libssl3 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install mutagen requests "spotdl==${SPOTDL_VERSION}"

COPY --from=sockseek /out/sockseek /usr/local/bin/sockseek
WORKDIR /app
COPY app/ /app/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh && mkdir -p /config /data /music

# Sensible container defaults; everything can still be overridden in /config/config.toml or MUSICSYNC__SECTION__KEY env vars.
ENV MUSICSYNC_CONFIG=/config/config.toml \
    MUSICSYNC__PATHS__STATE_DIR=/data \
    MUSICSYNC__PATHS__SOCKSEEK=/usr/local/bin/sockseek \
    MUSICSYNC__PATHS__SPOTDL=/usr/local/bin/spotdl \
    MUSICSYNC__WEB__HOST=0.0.0.0 \
    HOME=/data/home \
    TZ=UTC

EXPOSE 8686
VOLUME ["/data"]
HEALTHCHECK --interval=60s --timeout=5s --start-period=40s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('MUSICSYNC__WEB__PORT','8686'), timeout=3)"]

ENTRYPOINT ["tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["serve"]
