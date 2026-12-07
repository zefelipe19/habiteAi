ARG PYTHON_IMAGE=python:3.13-slim
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir -r requirements.txt

ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid "$APP_GID" habiteai \
    && useradd --uid "$APP_UID" --gid "$APP_GID" --create-home habiteai \
    && install -d -o habiteai -g habiteai /app/static /app/beat

COPY manage.py .
COPY apps/ apps/
COPY habiteAi/ habiteAi/
COPY templates/ templates/

USER habiteai

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--no-control-socket", "habiteAi.wsgi:application"]
