"""Local blue/green canary: starts two real copies of the app, shifts traffic step by step, reads green's own metrics,
and promotes or rolls back. In AWS, ECS does the shifting and CloudWatch alarms do the checking (see infra/aws).

python -m plm.release.canary                 # good release -> promoted
python -m plm.release.canary --bad           # 30% errors    -> rolled back
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
import time

import httpx

from ..config import cfg
from . import index_manager


def verdict(errors: int, total: int, p95_ms: float) -> str | None:
    """Returns the reason to roll back, or None."""
    r = cfg().release.rollback_if
    if total < r.min_requests:
        return f"only {total} requests reached green; need {r.min_requests} to judge it"
    if errors / total > r.error_rate_gt:
        return f"error rate {errors / total:.1%} is above {r.error_rate_gt:.1%}"
    if p95_ms > r.p95_ms_gt:
        return f"p95 latency {p95_ms:.0f} ms is above {r.p95_ms_gt:.0f} ms"
    return None


def scrape(base: str) -> dict:
    """Totals for /api/runs from the app's own Prometheus metrics."""
    out = {"total": 0, "errors": 0, "buckets": {}}
    for ln in httpx.get(f"{base}/metrics", timeout=10).text.splitlines():
        if 'route="/api/runs"' not in ln:
            continue
        val = float(ln.rsplit(" ", 1)[1])
        if ln.startswith("plm_http_requests_total"):
            out["total"] += val
            out["errors"] += val if 'code="5' in ln else 0
        elif ln.startswith("plm_http_seconds_bucket"):
            le = re.search(r'le="([^"]+)"', ln)[1]
            out["buckets"][float(le)] = val
    return out


def window(a: dict, b: dict) -> tuple[int, int, float]:
    total, errors = int(b["total"] - a["total"]), int(b["errors"] - a["errors"])
    d = {k: v - a["buckets"].get(k, 0) for k, v in b["buckets"].items()}
    n = d.get(float("inf"), 0)
    p95 = next((k for k in sorted(d) if n and d[k] >= 0.95 * n), 0.0)
    return errors, total, p95 * 1000


def start(rid: str, port: int, **env) -> tuple[subprocess.Popen, str]:
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "plm.api:app", "--port", str(port), "--log-level", "warning"],
                         env={**os.environ, "RELEASE_ID": rid, "OTEL_SERVICE_NAME": f"plm-{rid}", **env})
    base = f"http://127.0.0.1:{port}"
    for _ in range(80):
        try:
            if httpx.get(f"{base}/readyz", timeout=2).status_code == 200:
                return p, base
        except httpx.HTTPError:
            pass
        if p.poll() is not None:
            break
        time.sleep(0.5)
    p.terminate()
    raise RuntimeError(f"release {rid} did not start")


def run(bad: bool = False, skip_eval: bool = False) -> dict:
    c = cfg().release.canary
    index_manager.build("blue")
    index_manager.build("green")
    procs, steps, live, why = [], [], "blue", None
    try:
        b, blue = start("blue", 8101)
        procs.append(b)
        g, green = start("green", 8102, **({"PLM_FAULT_RATE": "0.3"} if bad else {}))
        procs.append(g)
        if not skip_eval:  # DeepEval against green while it has no user traffic
            e = subprocess.run([sys.executable, "-m", "plm.evals.run", "--base-url", green], capture_output=True, text=True)
            steps.append({"step": "deepeval on green, 0% traffic", "passed": e.returncode == 0})
            why = None if e.returncode == 0 else "DeepEval gate failed on green"
        for pct in [] if why else c.steps:
            before, sent = scrape(green), {"blue": 0, "green": 0}
            need = cfg().release.rollback_if.min_requests
            while sum(sent.values()) < c.requests_per_step or (sent["green"] < need and sum(sent.values()) < 10 * c.requests_per_step):
                to = "green" if random.random() * 100 < pct else "blue"
                sent[to] += 1
                httpx.post(f"{green if to == 'green' else blue}/api/runs", json={"query": "How do I fix NX-302?"}, timeout=60)
            errors, total, p95 = window(before, scrape(green))
            why = verdict(errors, total, p95)
            steps.append({"step": f"{pct}% to green", "sent": sent, "green_errors": errors, "green_p95_ms_at_most": p95, "decision": why or "continue"})
            if why:
                break
        live = "blue" if why else "green"
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(20)
    return {"result": "rolled back" if why else "promoted", "live": live, "reason": why, "steps": steps}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--bad", action="store_true")
    ap.add_argument("--skip-eval", action="store_true")
    a = ap.parse_args()
    r = run(a.bad, a.skip_eval)
    print(json.dumps(r, indent=2))
    sys.exit(0 if r["live"] == "green" else 1)
