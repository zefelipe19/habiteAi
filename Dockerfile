FROM docker.io/library/python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir -r requirements.txt

ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid "$APP_GID" habiteai \
    && useradd --uid "$APP_UID" --gid "$APP_GID" --create-home habiteai \
    && install -d -o habiteai -g habiteai /app/media /app/static

COPY --chown=habiteai:habiteai manage.py .
COPY --chown=habiteai:habiteai apps/ apps/
COPY --chown=habiteai:habiteai habiteAi/ habiteAi/
COPY --chown=habiteai:habiteai templates/ templates/
COPY --chown=habiteai:habiteai deploy/start.sh deploy/healthcheck.py /app/

USER habiteai
CMD ["/bin/sh", "/app/start.sh"]
