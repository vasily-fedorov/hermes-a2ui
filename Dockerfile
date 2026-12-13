# Сборка клиента, затем установка пакета. Один контейнер отдаёт и /awp, и UI.
FROM node:22-alpine AS web
WORKDIR /src
COPY web/package.json web/package-lock.json ./web/
RUN cd web && npm ci
COPY web ./web
COPY hermes_a2ui/web ./hermes_a2ui/web
RUN cd web && npm run build

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    A2UI_STATE_DIR=/data/state
WORKDIR /app

COPY pyproject.toml README.md ./
COPY hermes_a2ui ./hermes_a2ui
COPY --from=web /src/hermes_a2ui/web/dist ./hermes_a2ui/web/dist
RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data/state /config \
    && chown -R app:app /data /config /app
USER app

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/health', timeout=3).status==200 else 1)"

CMD ["hermes-a2ui", "serve", "--host", "0.0.0.0", "--port", "8090", "--agents-file", "/config/agents.yaml"]
