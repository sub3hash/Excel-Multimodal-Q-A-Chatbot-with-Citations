# One image, two Cloud Run services: API (default) and ingestion worker (SERVICE=worker).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src PORT=8080
WORKDIR /app

RUN useradd --create-home --uid 10001 app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
COPY agents ./agents

USER app
EXPOSE 8080
CMD ["sh", "-c", "exec python -m excelrag.web.${SERVICE:-api}"]
