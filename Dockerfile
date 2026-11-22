FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFIG_DIR=/app/config \
    OUTPUT_DIR=/tmp/output

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml .
COPY src ./src
RUN pip install --no-cache-dir --no-deps .

COPY config ./config

RUN useradd --create-home --uid 10001 reporter
USER reporter

ENTRYPOINT ["python", "-m", "cost_reporter"]
CMD ["run"]
