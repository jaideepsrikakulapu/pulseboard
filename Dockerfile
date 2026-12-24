FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONFAULTHANDLER=1

WORKDIR /app

RUN groupadd --system app && useradd --system --gid app --create-home app

COPY requirements.txt ./requirements.txt
RUN python -m pip install -r requirements.txt

COPY --chown=root:root . .
RUN mkdir -p /app/instance \
    && chmod -R a-w /app \
    && chmod 0555 /app/docker-entrypoint.sh \
    && chown app:app /app/instance \
    && chmod 0750 /app/instance

USER app
EXPOSE 8000
ENTRYPOINT ["./docker-entrypoint.sh"]
