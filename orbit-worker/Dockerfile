FROM docker.io/library/python:3.12-alpine

LABEL org.opencontainers.image.title="alpha-orbit-worker" \
      org.opencontainers.image.description="Lean download validation, Arr import, request expiry, and retention worker for Alpha Orbit" \
      org.opencontainers.image.source="https://github.com/siddhantdeshwal1/alpha-orbit"

RUN apk add --no-cache ffmpeg tzdata \
    && addgroup -g 1000 orbit \
    && adduser -D -u 1000 -G orbit orbit

WORKDIR /app
COPY orbit_worker /app/orbit_worker

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    HEALTH_HOST=0.0.0.0 \
    HEALTH_PORT=8099

USER 1000:1000

EXPOSE 8099

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python3", "-m", "orbit_worker", "healthcheck"]

ENTRYPOINT ["python3", "-m", "orbit_worker"]
CMD ["run"]
