"""Deploys to Bedrock AgentCore with a gate before anything goes live.

python -m plm.agentcore.deploy runtime apply    the LangGraph agent, on AgentCore Runtime
python -m plm.agentcore.deploy agents plan      what config/agents.yaml would change
python -m plm.agentcore.deploy agents apply     builder agents, on AgentCore Harness
python -m plm.agentcore.deploy rollback <name>  point 'prod' back to the previous version
python -m plm.agentcore.deploy agents prune     delete agents that are no longer in config/agents.yaml

Every update makes a new numbered version. 'candidate' points at it, the checks run against 'candidate',
and only then 'prod' moves. A failed check leaves 'prod' where it was.
Settings come from the JSON file in AGENTCORE_SETTINGS (terraform output -json agentcore).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from ..aws import client
from ..config import cfg

AGENT = "triage"  # the LangGraph agent; every other name comes from config/agents.yaml
KEEP_TOOL_VERSIONS = 5


class GateFailed(Exception):
    pass


def settings() -> dict:
    return json.loads(Path(os.environ["AGENTCORE_SETTINGS"]).read_text())


def full(name: str, s: dict, kind: str = "") -> str:
    return f"plm_{kind}{s['env_name']}_{name}"  # dev and prod may share an account


def digest(d: dict) -> str:
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]


def wait(get, what: str, tries: int = 120, pause: float = 5) -> dict:
    for _ in range(tries):
        r = get()
        if r["status"] == "READY":
            return r
        if r["status"].endswith("FAILED"):
            raise RuntimeError(f"{what}: {r['status']} {r.get('failureReason', '')}")
        time.sleep(pause)
    raise TimeoutError(what)


def pages(op, key: str) -> list[dict]:
    out, tok = [], None
    while True:
        r = op(**({"nextToken": tok} if tok else {}))
        out += r[key]
        if not (tok := r.get("nextToken")):
            return out


# ---- AgentCore Runtime -------------------------------------------------
class Runtimes:
    def __init__(self):
        self.c = client("bedrock-agentcore-control")

    def find(self, name: str) -> dict | None:
        r = next((x for x in pages(self.c.list_agent_runtimes, "agentRuntimes") if x["agentRuntimeName"] == name), None)
        return self.c.get_agent_runtime(agentRuntimeId=r["agentRuntimeId"]) if r else None

    def spec(self, s: dict, role: str, protocol: str, env: dict, description: str) -> dict:
        return {"agentRuntimeArtifact": {"containerConfiguration": {"containerUri": s["image"]}}, "roleArn": role, "description": description,
                "networkConfiguration": {"networkMode": "VPC", "networkModeConfig": {"subnets": s["subnets"], "securityGroups": s["security_groups"]}},
                "protocolConfiguration": {"serverProtocol": protocol}, "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 900, "maxLifetime": 28800},
                "environmentVariables": env}

    def upsert(self, name: str, spec: dict) -> dict:
        """Creates or updates. Returns the runtime; its version only moves when something really changed."""
        spec = {**spec, "environmentVariables": {**spec["environmentVariables"], "CONFIG_HASH": digest(spec)}}
        cur = self.find(name)
        if cur and cur.get("environmentVariables", {}).get("CONFIG_HASH") == spec["environmentVariables"]["CONFIG_HASH"]:
            return cur
        r = self.c.update_agent_runtime(agentRuntimeId=cur["agentRuntimeId"], **spec) if cur else self.c.create_agent_runtime(agentRuntimeName=name, **spec)
        return wait(lambda: self.c.get_agent_runtime(agentRuntimeId=r["agentRuntimeId"]), name)

    def endpoint(self, rid: str, name: str) -> dict | None:
        try:
            return self.c.get_agent_runtime_endpoint(agentRuntimeId=rid, endpointName=name)
        except self.c.exceptions.ResourceNotFoundException:
            return None

    def live(self, rid: str) -> tuple[str | None, str]:
        e = self.endpoint(rid, "prod") or {}
        return e.get("targetVersion") or e.get("liveVersion"), e.get("description") or ""

    def point(self, rid: str, name: str, version: str, note: str = "managed by plm.agentcore.deploy") -> dict:
        if self.endpoint(rid, name):
            self.c.update_agent_runtime_endpoint(agentRuntimeId=rid, endpointName=name, agentRuntimeVersion=version, description=note)
        else:
            self.c.create_agent_runtime_endpoint(agentRuntimeId=rid, name=name, agentRuntimeVersion=version, description=note)
        return wait(lambda: self.endpoint(rid, name) or {"status": "CREATING"}, f"{name} -> v{version}")

    def tidy(self, rid: str, keep: set[str]) -> None:
        """AWS limits the endpoints per runtime. Old tool versions go, except the ones live and previous agents use."""
        old = [e["name"] for e in pages(lambda **k: self.c.list_agent_runtime_endpoints(agentRuntimeId=rid, **k), "runtimeEndpoints") if re.fullmatch(r"v\d+", e["name"])]
        for name in sorted(old, key=lambda n: int(n[1:]))[:-KEEP_TOOL_VERSIONS]:
            if name not in keep:
                self.c.delete_agent_runtime_endpoint(agentRuntimeId=rid, endpointName=name)


# ---- AgentCore Harness -------------------------------------------------
class Harnesses:
    def __init__(self):
        self.c = client("bedrock-agentcore-control")

    def all(self, s: dict) -> dict[str, dict]:
        """Our agents in this environment, by their name in config/agents.yaml."""
        pre = full("", s)
        return {h["harnessName"].removeprefix(pre): h for h in pages(self.c.list_harnesses, "harnesses") if h["harnessName"].startswith(pre)}

    def tools_version(self, hid: str, version: str) -> str:
        h = self.c.get_harness(harnessId=hid, harnessVersion=version)["harness"]
        return h["tools"][0]["config"]["remoteMcp"]["url"].rsplit("qualifier=", 1)[1]

    def get(self, hid: str) -> dict:
        return self.c.get_harness(harnessId=hid)["harness"]

    def endpoint(self, hid: str, name: str) -> dict | None:
        try:
            return self.c.get_harness_endpoint(harnessId=hid, endpointName=name)["endpoint"]
        except self.c.exceptions.ResourceNotFoundException:
            return None

    def live(self, hid: str) -> tuple[str | None, str]:
        e = self.endpoint(hid, "prod") or {}
        return e.get("targetVersion") or e.get("liveVersion"), e.get("description") or ""

    def point(self, hid: str, name: str, version: str, note: str = "managed by plm.agentcore.deploy") -> dict:
        op = self.c.update_harness_endpoint if self.endpoint(hid, name) else self.c.create_harness_endpoint
        op(harnessId=hid, endpointName=name, targetVersion=version, description=note)
        return wait(lambda: self.endpoint(hid, name) or {"status": "CREATING"}, f"{name} -> v{version}")


OPTIONAL = {"memory", "authorizerConfiguration", "environmentArtifact"}  # UpdateHarness wants these inside {"optionalValue": ...}


def harness_spec(name: str, s: dict, tools_url: str) -> dict:
    a, m = cfg().agents[name], cfg().models["bedrock"]
    spec = {
        "executionRoleArn": s["harness_roles"][name],
        "model": {"bedrockModelConfig": {"modelId": m[a.model]["id"], "maxTokens": a.max_tokens, "temperature": 0.0}},
        "systemPrompt": [{"text": a.instructions}],
        "tools": [{"type": "remote_mcp", "name": "plm", "config": {"remoteMcp": {"url": tools_url, "outboundAuth": {"awsIam": {"service": "bedrock-agentcore", "region": s["region"]}}}}}],
        "allowedTools": [f"@plm/{t}" for t in a.tools],  # never leave this out: the default includes a shell and file tools
        "memory": {"disabled": {}},
        "maxIterations": a.max_iterations, "maxTokens": a.max_tokens * a.max_iterations, "timeoutSeconds": a.timeout_seconds,
    }
    return {**spec, "environmentVariables": {"CONFIG_HASH": digest(spec)}}


def ask_harness(arn: str, qualifier: str, text: str) -> str:
    r = client("bedrock-agentcore").invoke_harness(harnessArn=arn, qualifier=qualifier, runtimeSessionId=str(uuid.uuid4()), messages=[{"role": "user", "content": [{"text": text}]}])
    out, stop = [], ""
    for ev in r["stream"]:
        for bad in ("internalServerException", "validationException", "runtimeClientError"):
            if bad in ev:
                raise RuntimeError(f"{bad}: {ev[bad].get('message')}")
        if "messageStart" in ev:
            out = []  # keep the last message only: earlier ones are steps on the way
        out.append(ev.get("contentBlockDelta", {}).get("delta", {}).get("text", ""))
        stop = ev.get("messageStop", {}).get("stopReason", stop)
    if stop != "end_turn":
        raise RuntimeError(f"the agent stopped early: {stop or 'no answer'}")
    return "".join(out)


def check_agent(name: str, arn: str, qualifier: str = "candidate") -> list[str]:
    bad = []
    for c in cfg().agents[name].checks:
        try:
            ans = ask_harness(arn, qualifier, c.ask)
        except Exception as e:  # noqa: BLE001 - any failure must stop the release
            bad.append(f"{c.ask} -> {e}")
            continue
        if miss := [m for m in c.must_contain if m.lower() not in ans.lower()]:
            bad.append(f"{c.ask} -> missing {miss}")
    return bad


def tools_spec(rts: Runtimes, name: str, s: dict) -> dict:
    return rts.spec(s, s["runtime_role"], "MCP", {**s["env"], "PLM_SERVE": "tools", "BUILDER_AGENT": name}, f"Tools for {name}")


def apply_agent(name: str, s: dict, check=check_agent) -> dict:
    rts, hs = Runtimes(), Harnesses()
    rt = rts.upsert(full(name, s, "tools_"), tools_spec(rts, name, s))
    ver = rt["agentRuntimeVersion"]
    rts.point(rt["agentRuntimeId"], f"v{ver}", ver)  # each agent version keeps its own tools version, so a rollback restores both
    url = f"https://bedrock-agentcore.{s['region']}.amazonaws.com/runtimes/{quote(rt['agentRuntimeArn'], safe='')}/invocations?qualifier=v{ver}"
    spec, cur = harness_spec(name, s, url), hs.all(s).get(name)
    if cur:
        cur = hs.get(cur["harnessId"])
    live = hs.live(cur["harnessId"])[0] if cur else None
    same = cur and cur.get("environmentVariables", {}).get("CONFIG_HASH") == spec["environmentVariables"]["CONFIG_HASH"]
    if same and live == cur["harnessVersion"]:
        return {"agent": name, "result": "no change", "live": live}
    if not same:
        h = (hs.c.update_harness(harnessId=cur["harnessId"], **{k: ({"optionalValue": v} if k in OPTIONAL else v) for k, v in spec.items()}) if cur
             else hs.c.create_harness(harnessName=full(name, s), **spec))["harness"]
        cur = wait(lambda: hs.get(h["harnessId"]), name)
    hs.point(cur["harnessId"], "candidate", cur["harnessVersion"])
    if bad := check(name, cur["arn"]):
        raise GateFailed(f"{name} v{cur['harnessVersion']} failed its checks, prod stays on {live or 'nothing'}: " + "; ".join(bad))
    hs.point(cur["harnessId"], "prod", cur["harnessVersion"], f"previous: {live or 'none'}")
    rts.tidy(rt["agentRuntimeId"], {f"v{ver}"} | ({hs.tools_version(cur["harnessId"], live)} if live else set()))
    return {"agent": name, "result": "live", "live": cur["harnessVersion"], "previous": live}


def plan(s: dict) -> list[str]:
    have, out = Harnesses().all(s), []
    for n, a in cfg().agents.items():
        out.append(f"{'check for changes' if n in have else 'create'}: {n} ({a.model}, tools: {', '.join(a.tools)}, sees tenant '{a.tenant}', groups {a.groups})")
    return out + [f"not in config, use prune: {h}" for h in have if h not in cfg().agents]


def prune(s: dict) -> list[str]:
    hs, rts, gone = Harnesses(), Runtimes(), []
    for name, h in hs.all(s).items():
        if name not in cfg().agents:
            hs.c.delete_harness(harnessId=h["harnessId"])
            if rt := rts.find(full(name, s, "tools_")):
                rts.c.delete_agent_runtime(agentRuntimeId=rt["agentRuntimeId"])
            gone.append(name)
    return gone


# ---- the LangGraph agent on Runtime ------------------------------------
class RuntimeClient:
    """Lets the DeepEval gate talk to /invocations as if it were our HTTP API."""

    def __init__(self, invoke):
        self.invoke = invoke

    async def post(self, path: str, json: dict, headers: dict):
        base = {"user": headers["x-user"], "eval_token": headers.get("x-eval-token")}
        if path == "/api/runs":
            body = {**base, "action": "ask", "prompt": json["query"], "log": json["log"]}
        else:
            body = {**base, "action": "resume", "thread_id": path.split("/")[3], "approved": json["approved"]}
        r = await asyncio.to_thread(self.invoke, body)

        class Res:
            def raise_for_status(self):
                if "result" not in r:
                    raise RuntimeError(r.get("response"))

            def json(self):
                return r["result"]
        return Res()

    async def aclose(self): ...


def invoke_runtime(arn: str, qualifier: str):
    def go(body: dict) -> dict:
        r = client("bedrock-agentcore").invoke_agent_runtime(agentRuntimeArn=arn, qualifier=qualifier, runtimeSessionId=str(uuid.uuid4()), contentType="application/json",
                                                             accept="application/json", payload=json.dumps(body).encode())
        return json.loads(r["response"].read())
    return go


def gate_runtime(arn: str) -> dict:
    from ..evals.run import evaluate
    return asyncio.run(evaluate(using=RuntimeClient(invoke_runtime(arn, "candidate"))))


def apply_runtime(s: dict, gate=gate_runtime) -> dict:
    rts = Runtimes()
    rt = rts.upsert(full(AGENT, s), rts.spec(s, s["runtime_role"], "HTTP", {**s["env"], "PLM_SERVE": "agent"}, "LangGraph PLM triage agent"))
    rid, ver = rt["agentRuntimeId"], rt["agentRuntimeVersion"]
    live = rts.live(rid)[0]
    if live == ver:
        return {"runtime": AGENT, "result": "no change", "live": ver}
    rts.point(rid, "candidate", ver)
    rep = gate(rt["agentRuntimeArn"])
    if not rep["passed"]:
        raise GateFailed(f"v{ver} failed DeepEval, prod stays on {live or 'nothing'}: {rep['blocked_by']}")
    rts.point(rid, "prod", ver, f"previous: {live or 'none'}")
    return {"runtime": AGENT, "result": "live", "live": ver, "previous": live}


def rollback(name: str, s: dict, version: str | None = None) -> dict:
    """Without a version: back to what was live before. Versions that failed their checks are never picked."""
    x: Runtimes | Harnesses = Runtimes() if name == AGENT else Harnesses()
    found = x.find(full(AGENT, s)) if isinstance(x, Runtimes) else x.all(s).get(name)
    if not found:
        raise SystemExit(f"'{name}' is not deployed")
    rid = found["agentRuntimeId" if name == AGENT else "harnessId"]
    cur, note = x.live(rid)
    to = version or (m[1] if (m := re.fullmatch(r"previous: (\d+)", note)) else None)
    if not to:
        raise SystemExit("no earlier live version is known. Give the version number.")
    x.point(rid, "prod", to, f"rolled back from {cur}")
    return {"name": name, "from": cur, "live": to}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["runtime", "agents", "rollback"])
    ap.add_argument("action", help="apply, plan, prune, or for rollback: the agent's name")
    ap.add_argument("version", nargs="?")
    a = ap.parse_args()
    code = 0
    if a.what == "rollback":
        print(json.dumps(rollback(a.action, settings(), a.version)))
    elif (a.what, a.action) == ("runtime", "apply"):
        print(json.dumps(apply_runtime(settings())))
    elif (a.what, a.action) == ("agents", "plan"):
        print("\n".join(plan(settings())))
    elif (a.what, a.action) == ("agents", "prune"):
        print(json.dumps(prune(settings())))
    elif (a.what, a.action) == ("agents", "apply"):
        for agent in cfg().agents:  # one failing agent does not stop the others
            try:
                print(json.dumps(apply_agent(agent, settings())))
            except GateFailed as e:
                print(f"BLOCKED {e}", file=sys.stderr)
                code = 1
    else:
        ap.error("unknown command")
    sys.exit(code)
