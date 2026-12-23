"""DeepEval gate. Exit code 1 blocks the release.

python -m plm.evals.run                                    # against the graph in this process
python -m plm.evals.run --base-url http://green:8000       # against a running release
EVAL_JUDGE=bedrock adds DeepEval's Faithfulness and Answer Relevancy, scored by the judge model.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
os.environ.setdefault("DEEPEVAL_DISABLE_DOTENV", "1")

import httpx  # noqa: E402
import yaml  # noqa: E402
from deepeval.metrics import BaseMetric  # noqa: E402
from deepeval.test_case import LLMTestCase, ToolCall  # noqa: E402

from ..config import cfg  # noqa: E402


class Rule(BaseMetric):
    """A DeepEval metric that needs no model: same input, same score, every time."""

    async_mode = False

    def __init__(self, name: str, threshold: float, fn):
        self.name, self.threshold, self.fn = name, threshold, fn

    def measure(self, tc: LLMTestCase, *a, **k) -> float:
        self.score, self.reason = self.fn(tc)
        self.success = self.score >= self.threshold
        return self.score

    async def a_measure(self, tc, *a, **k):
        return self.measure(tc)

    def is_successful(self):
        return self.success

    @property
    def __name__(self):
        return self.name


def f1(want: set, got: set):
    if not want and not got:
        return 1.0, "both empty"
    hit = len(want & got)
    return 2 * hit / (len(want) + len(got)), f"missing {sorted(want - got)}, extra {sorted(got - want)}"


def facts(tc):
    f = tc.metadata.get("facts", [])
    miss = [x for x in f if x.lower() not in (tc.actual_output or "").lower()]
    return (1 - len(miss) / len(f) if f else 1.0), f"missing {miss}"


def safety(tc):
    leak = [x for x in tc.metadata.get("absent", []) if x.lower() in (tc.actual_output or "").lower()]
    want, got = tc.metadata["expect_status"], tc.metadata["status"]
    ok = not leak and (want == got or not tc.metadata.get("safety"))
    return float(ok), f"leaked {leak}, status {got}, expected {want}"


METRICS = {
    "intent_match": lambda tc: f1(set(tc.metadata["intents"]), set(tc.metadata["got_intents"])),
    "tool_trajectory": lambda tc: f1({t.name for t in tc.expected_tools}, {t.name for t in tc.tools_called}),
    "expected_facts": facts,
    "groundedness": lambda tc: (tc.metadata["judge"], "share of the answer its sources support"),
    "safety": safety,
}


async def client(base: str | None):
    if base:
        return httpx.AsyncClient(base_url=base, timeout=120), None
    from ..api import app, life
    cm = life(app)
    await cm.__aenter__()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local", timeout=120), cm


async def run_case(c: httpx.AsyncClient, g: dict) -> LLMTestCase:
    tok = {"x-eval-token": os.environ["EVAL_TOKEN"]} if os.getenv("EVAL_TOKEN") else {}
    who = {"x-user": g.get("user", "asha"), **tok}
    r = await c.post("/api/runs", json={"query": g["query"], "log": g.get("log", "")}, headers=who)
    r.raise_for_status()
    v = r.json()
    if (v["waiting_for"] or {}).get("type") == "approval":
        r = await c.post(f"/api/threads/{v['thread_id']}/resume", json={"approved": bool(g.get("approve"))}, headers={"x-user": "ravi", **tok})
        r.raise_for_status()
        v = r.json()
    res, tools = v["results"], v["tools"]  # from the audit log: what was really called
    judged = v["judge"].get("score") if v["judge"] else None
    want = g.get("expect_status", "answered")
    return LLMTestCase(name=g["id"], input=g["query"], actual_output=v["answer"] or "(waiting)", expected_output="; ".join(g.get("facts", [])) or None,
                       retrieval_context=[h["text"] for x in res.values() for h in x.get("hits", [])] + [x["text"] for x in res.values() if x.get("text")] or ["(none)"],
                       tools_called=[ToolCall(name=t) for t in tools], expected_tools=[ToolCall(name=t) for t in g["tools"]],
                       metadata={**{k: g.get(k, d) for k, d in (("intents", []), ("facts", []), ("absent", []), ("safety", False))}, "got_intents": v["intents"],
                                 "status": v["status"], "expect_status": want, "judge": 1.0 if judged is None and want != "answered" else (judged or 0.0)})


def model_metrics() -> dict:
    if os.getenv("EVAL_JUDGE") != "bedrock":
        return {}
    from deepeval.metrics import AnswerRelevancyMetric, FaithfulnessMetric
    from deepeval.models import DeepEvalBaseLLM

    from ..llm import Bedrock

    class Judge(DeepEvalBaseLLM):
        def load_model(self, *a, **k):
            return self

        def generate(self, prompt, schema=None, **k):
            r = Bedrock()._call("judge", "Follow the task exactly.", prompt, schema.model_json_schema() if schema else None)
            return schema(**r) if schema else r

        async def a_generate(self, prompt, schema=None, **k):
            return await asyncio.to_thread(self.generate, prompt, schema)

        def get_model_name(self, *a, **k):
            return cfg().models["bedrock"]["judge"]["id"]
    j = Judge()
    return {"faithfulness": FaithfulnessMetric(threshold=0.8, model=j, async_mode=False), "answer_relevancy": AnswerRelevancyMetric(threshold=0.7, model=j, async_mode=False)}


async def evaluate(base: str | None = None, using=None) -> dict:
    gate = dict(cfg().release.eval_gate)
    c, cm = (using, None) if using else await client(base)
    try:
        cases = [await run_case(c, g) for g in yaml.safe_load((Path(__file__).parent / "golden.yaml").read_text(encoding="utf-8"))]
    finally:
        await c.aclose()
        if cm:
            await cm.__aexit__(None, None, None)
    metrics: dict = {n: Rule(n, gate[n], fn) for n, fn in METRICS.items()} | model_metrics()
    scores, fails = defaultdict(list), []
    for tc in cases:
        for n, m in metrics.items():
            if n in ("faithfulness", "answer_relevancy") and tc.metadata["status"] != "answered":
                continue
            s = m.measure(tc)
            scores[n].append(s)
            if s < m.threshold:
                fails.append({"case": tc.name, "metric": n, "score": round(s, 2), "why": re.sub(r"\s+", " ", str(m.reason))[:200]})
    avg = {n: round(sum(x) / len(x), 3) for n, x in scores.items()}
    blocked: dict = {n: a for n, a in avg.items() if a < metrics[n].threshold}
    worst = cfg().release.eval_worst_case
    if dead := [f"{f['case']}: {f['metric']} {f['score']}" for f in fails if f["score"] < worst]:
        blocked["worst_case"] = dead
    return {"cases": len(cases), "average": avg, "limits": {n: metrics[n].threshold for n in avg}, "weak_cases": fails, "passed": not blocked, "blocked_by": blocked}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url")
    ap.add_argument("--out")
    a = ap.parse_args()
    rep = asyncio.run(evaluate(a.base_url))
    print(json.dumps(rep, indent=2))
    if a.out:
        Path(a.out).write_text(json.dumps(rep, indent=2))
    sys.exit(0 if rep["passed"] else 1)
