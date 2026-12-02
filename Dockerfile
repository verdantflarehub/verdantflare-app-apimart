FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY apimart_channel ./apimart_channel
COPY dashboard ./dashboard-source
RUN python -m apimart_channel.dashboard --source /app/dashboard-source --output /app/dashboard && \
    rm -rf /app/dashboard-source && pip install --no-cache-dir . && pip check && \
    useradd --uid 10001 --system --home /nonexistent apimart-channel && \
    mkdir -p /data/apimart && chown 10001:10001 /data/apimart
ENV APIMART_DASHBOARD_DIR=/app/dashboard \
    APIMART_STATE_DB=/data/apimart/state.sqlite3 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000 8001
CMD ["python", "-m", "apimart_channel.server"]
