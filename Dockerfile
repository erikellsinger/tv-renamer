# syntax=docker/dockerfile:1
FROM --platform=$TARGETPLATFORM python:3-slim

ARG RENAMER_UID=10001
ARG RENAMER_GID=10001

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    STATE_DIR=/state \
    UMASK=002

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates ffmpeg tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${RENAMER_GID}" renamer \
    && useradd --uid "${RENAMER_UID}" --gid "${RENAMER_GID}" --no-create-home --shell /usr/sbin/nologin renamer

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY LICENSE ./
COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /state \
    && chown "${RENAMER_UID}:${RENAMER_GID}" /state

USER ${RENAMER_UID}:${RENAMER_GID}

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
CMD ["gunicorn", "--bind=[::]:8080", "--workers=1", "--threads=4", "--timeout=120", "--graceful-timeout=30", "--max-requests=1000", "--max-requests-jitter=100", "--access-logfile=-", "--error-logfile=-", "--log-level=info", "app.web:create_app()"]
