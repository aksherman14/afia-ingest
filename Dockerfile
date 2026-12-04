FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY afia_ingest ./afia_ingest
COPY fixtures ./fixtures
COPY config ./config
ENV PYTHONUNBUFFERED=1
# Migrate (idempotent, advisory-locked) then run workers + scheduler.
CMD ["sh", "-c", "python -m afia_ingest migrate && python -m afia_ingest run"]
