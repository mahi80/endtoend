FROM python:3.13-slim AS build
WORKDIR /src
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install ".[dev]"

FROM python:3.13-slim
# DeepEval is in the image because the release gate runs from the same image it tests
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=build /install /usr/local
COPY config ./config
COPY ontology ./ontology
ENV PLM_ROOT=/app PYTHONUNBUFFERED=1 DEEPEVAL_TELEMETRY_OPT_OUT=YES
RUN mkdir -p /app/data && chown -R app /app
USER app
EXPOSE 8000
CMD ["uvicorn", "plm.api:app", "--host", "0.0.0.0", "--port", "8000"]
