FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 U2NET_HOME=/app/data/models OMP_NUM_THREADS=2
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libglib2.0-0 libgomp1 ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
RUN useradd --create-home --uid 10001 bot && mkdir -p /app/data && chown bot:bot /app/data
COPY --chown=bot:bot bot bot
COPY --chown=bot:bot config config
COPY --chown=bot:bot services services
COPY --chown=bot:bot database database
COPY --chown=bot:bot utils utils
COPY --chown=bot:bot scripts/__init__.py scripts/__init__.py
COPY --chown=bot:bot scripts/migrate_sources.py scripts/migrate_sources.py
USER bot
CMD ["python", "-m", "bot"]

