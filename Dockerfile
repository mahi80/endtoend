FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install ".[dev]"

FROM python:3.13-slim AS base
# DeepEval is in the image because the release gate runs from the same image it tests
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=build /install /usr/local
COPY config ./config
COPY ontology ./ontology
ENV PLM_ROOT=/app PYTHONUNBUFFERED=1 DEEPEVAL_TELEMETRY_OPT_OUT=YES
RUN mkdir -p /app/data && chown -R app /app
USER app

# For Bedrock AgentCore, which can't override the start command: PLM_SERVE picks what runs. Build for linux/arm64.
FROM base AS agentcore
EXPOSE 8080 8000
CMD ["python", "-m", "plm.agentcore.serve"]

FROM base AS app
EXPOSE 8000
CMD ["uvicorn", "plm.api:app", "--host", "0.0.0.0", "--port", "8000"]
