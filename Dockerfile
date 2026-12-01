FROM iljfrog.icicilombard.com/il-golden-docker-local/python:3.14.6

WORKDIR /app

ARG JFROG_USERNAME
ARG JFROG_PASSWORD

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CONFIG_DIR=/app/config \
    OUTPUT_DIR=/tmp/output

COPY requirements.txt pyproject.toml ./
COPY src ./src

RUN mkdir -p /root/.pip && \
    echo "[global]" > /root/.pip/pip.conf && \
    echo "index-url = https://${JFROG_USERNAME}:${JFROG_PASSWORD}@iljfrog.icicilombard.com/artifactory/api/pypi/il-central-python-virtual/simple" >> /root/.pip/pip.conf && \
    pip install --no-cache-dir -r requirements.txt && \
    pip install --no-cache-dir --no-deps . && \
    rm -rf /root/.pip

COPY config ./config

RUN (groupadd --system appuser && useradd --system --gid appuser --create-home appuser) || \
    (addgroup -S appuser && adduser -S -G appuser appuser)

RUN mkdir -p /tmp/output && chown -R appuser:appuser /app /tmp/output

USER appuser

ENTRYPOINT ["python", "-m", "cost_reporter"]
CMD ["run"]
