FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
# The sample customers, for "Simulate customers" on /demo.
COPY evals/data ./evals/data
RUN useradd --create-home --uid 10001 appuser && chown appuser /srv
USER appuser

EXPOSE 8000
# One worker on purpose: the TMS rate limiter and per-conversation locks live in memory.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers --forwarded-allow-ips='*' --no-access-log"]
