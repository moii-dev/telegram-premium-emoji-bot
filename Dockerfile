# Wolfi uses glibc (not musl); both stages use the same pinned base and signed APK repository.
FROM cgr.dev/chainguard/wolfi-base@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc AS base
RUN apk upgrade --no-cache
FROM base AS python-deps
RUN apk add --no-cache python-3.12 py3.12-pip
RUN python3.12 -m venv --without-pip /opt/venv
COPY requirements.lock /tmp/requirements.lock
RUN python3.12 -m pip --python /opt/venv install --no-cache-dir --only-binary=:all: -r /tmp/requirements.lock \
    && python3.12 -m pip --python /opt/venv check
# Sample datasets/downloaders are not used by rembg or bot processing. Exclude the public
# sample-data JWT and demo files; user media/models are never part of this build stage.
RUN rm -rf /opt/venv/lib/python3.12/site-packages/skimage/data
FROM base AS runtime
RUN apk add --no-cache 'python-3.12>=3.12.15-r6' libgomp libstdc++ 'ffmpeg-9.0>=9.0.2-r6' 'libxml2>=2.15.4'
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 U2NET_HOME=/app/data/models OMP_NUM_THREADS=2 \
    NUMBA_CACHE_DIR=/app/data/numba-cache PATH=/opt/venv/bin:$PATH
COPY --from=python-deps /opt/venv /opt/venv
RUN addgroup -g 10001 bot && adduser -D -H -u 10001 -G bot bot \
    && mkdir -p /app/data && chown bot:bot /app/data
WORKDIR /app
COPY requirements.lock .
COPY --chown=bot:bot bot bot
COPY --chown=bot:bot config config
COPY --chown=bot:bot services services
COPY --chown=bot:bot database database
COPY --chown=bot:bot utils utils
COPY --chown=bot:bot scripts/__init__.py scripts/__init__.py
COPY --chown=bot:bot scripts/migrate_sources.py scripts/migrate_sources.py
USER 10001:10001
CMD ["python", "-m", "bot"]
