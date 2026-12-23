"""OpenTelemetry traces and Prometheus metrics. Every metric carries the release, so blue and green can be compared."""
from __future__ import annotations

import os
import time
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import Counter, Histogram

RELEASE = os.getenv("RELEASE_ID", "dev")
_p = TracerProvider(resource=Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME", "plm-triage"), "service.version": RELEASE}))
if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    _p.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
provider = _p
tracer = _p.get_tracer("plm")

B = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8, 16, 32)
REQS = Counter("plm_http_requests_total", "HTTP requests", ["release", "route", "code"])
HTTP_S = Histogram("plm_http_seconds", "HTTP latency", ["release", "route"], buckets=B)
NODE_S = Histogram("plm_node_seconds", "Graph node latency", ["release", "node"], buckets=B)
NODE_ERR = Counter("plm_node_errors_total", "Graph node errors", ["release", "node"])
TOOL = Counter("plm_tool_calls_total", "Tool calls by decision", ["release", "node", "tool", "decision"])
TOKENS = Counter("plm_tokens_total", "Model tokens", ["release", "model", "kind"])
GROUND = Histogram("plm_groundedness", "Judge score", ["release"], buckets=(0, .25, .5, .6, .7, .8, .9, .95, 1))
RUNS = Counter("plm_runs_total", "Finished runs", ["release", "status"])


@contextmanager
def span(name: str, **attrs):
    with tracer.start_as_current_span(name) as s:
        for k, v in attrs.items():
            s.set_attribute(k, v)
        yield s


@contextmanager
def node(name: str, thread: str):
    t = time.perf_counter()
    with span(f"node.{name}", **{"plm.thread_id": thread, "plm.release": RELEASE}) as s:
        try:
            yield s
        finally:
            NODE_S.labels(RELEASE, name).observe(time.perf_counter() - t)


def tokens(model: str, inp: int, out: int):
    TOKENS.labels(RELEASE, model, "input").inc(inp)
    TOKENS.labels(RELEASE, model, "output").inc(out)
    sp = trace.get_current_span()
    sp.set_attribute(f"plm.tokens.{model}.input", inp)
    sp.set_attribute(f"plm.tokens.{model}.output", out)
