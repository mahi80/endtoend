"""AgentCore: the runtime contract, builder agents, and a deployment that only goes live after its checks."""
import copy
import json
import time

import boto3
import httpx
import jwt
import pytest
from botocore.validate import validate_parameters
from conftest import HERO, LOG
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client

from plm import identity
from plm.agentcore import deploy
from plm.config import Config, cfg

S = {"env_name": "dev", "region": "us-east-1", "image": "1.dkr.ecr/plm@sha256:1", "subnets": ["subnet-0123456789"], "security_groups": ["sg-0123456789"],
     "runtime_role": "arn:aws:iam::123456789012:role/rt", "harness_roles": {n: f"arn:aws:iam::123456789012:role/{n}" for n in ("docs_helper", "impact_analyst")},
     "env": {"RELEASE_ID": "r1", "PLM_MODE": "cloud"}}


@pytest.fixture
async def core(rt):
    from plm.agentcore.app import app
    app.state.rt = rt
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentcore") as c:
        async def call(**b):
            r = await c.post("/invocations", json=b)
            assert r.status_code == 200
            return r.json()
        call.http = c
        yield call


async def test_runtime_contract(core):
    assert (await core.http.get("/ping")).json() == {"status": "Healthy"}
    a = await core(prompt=HERO, log=LOG)
    tid = a["result"]["thread_id"]
    assert a["status"] == "waiting" and a["result"]["waiting_for"]["type"] == "approval"
    assert (await core(action="resume", thread_id=tid, approved=True))["error"] == "NotAllowed"  # asha can't approve her own
    b = await core(action="resume", thread_id=tid, approved=True, user="ravi")
    assert b["status"] == "answered" and "Approved by ravi" in b["response"]
    before_plan = next(s for s in (await core(action="history", thread_id=tid))["result"]["steps"] if s["next"] == ["plan"])
    f = await core(action="fork", thread_id=tid, checkpoint_id=before_plan["checkpoint_id"], values={"release": "2406"})
    assert f["result"]["release"] == "2406"
    assert (await core(action="show", thread_id=tid, user="neha"))["error"] == "NotAllowed"
    assert (await core(prompt=" "))["status"] == "error"


async def test_person_comes_from_the_cognito_token(core, monkeypatch):
    key, other, iss = rsa.generate_private_key(65537, 2048), rsa.generate_private_key(65537, 2048), "https://cognito/pool"
    monkeypatch.setenv("COGNITO_ISSUER", iss)
    monkeypatch.setenv("COGNITO_CLIENT_ID", "web")
    monkeypatch.setattr(identity, "_jwks", lambda i: type("J", (), {"get_signing_key_from_jwt": lambda s, t: type("K", (), {"key": key.public_key()})()})())
    monkeypatch.setattr(cfg().platform, "mode", "cloud")
    good = {"iss": iss, "aud": "web", "exp": time.time() + 60, "sub": "1", "email": "a@x.com", "token_use": "id", "custom:plm_role": "viewer", "custom:tenant": "demo"}
    assert identity.from_id_token(jwt.encode(good, key, "RS256"))["role"] == "viewer"
    bad = [jwt.encode(good, other, "RS256"), jwt.encode({**good, "aud": "x"}, key, "RS256"), jwt.encode({**good, "iss": "x"}, key, "RS256"), jwt.encode({**good, "exp": 1}, key, "RS256"),
           jwt.encode({**good, "token_use": "access"}, key, "RS256"), jwt.encode({**good, "custom:tenant": ""}, key, "RS256"), "", None]
    for t in bad:
        assert (await core(prompt="hi", user_token=t, user="ravi"))["error"] == "NotSignedIn"


async def test_builder_tools_are_read_only_and_scoped(rt):
    from plm.servers.builder_mcp import build
    async with Client(build("impact_analyst")) as c:
        assert {t.name for t in (await c.list_tools()).tools} == {"lookup_error", "impact_of", "run_named_query"}
        err = json.loads((await c.call_tool("lookup_error", {"code": "NX-301"})).content[0].text)
        text = str(json.loads((await c.call_tool("impact_of", {"component_id": err["component_id"]})).content[0].text)) + str(
            json.loads((await c.call_tool("run_named_query", {"name": "sites_running", "product": "nx-integration"})).content[0].text))
        want = cfg().agents["impact_analyst"].checks[0].must_contain
        assert all(w in text for w in want), text
        assert (await c.call_tool("search_docs", {"query": "x"})).is_error
    async with Client(build("docs_helper")) as c:
        for k in cfg().agents["docs_helper"].checks:
            text = (await c.call_tool("search_docs", {"query": k.ask})).content[0].text.lower()
            assert all(w.lower() in text for w in k.must_contain)


@pytest.mark.parametrize("change", [{"tools": ["create_ticket"]}, {"tools": ["draft_ticket"]}, {"groups": ["admins"]}, {"model": "embedding"}, {"model": "gpt"}])
def test_builder_config_is_checked(change):
    d = cfg().model_dump()
    d["agents"]["docs_helper"] |= change
    with pytest.raises(ValueError):
        Config.model_validate(d)


class FakeAWS:
    """AgentCore's control plane in memory. Every request is checked against the real AWS API model."""

    def __init__(self):
        self.rt, self.hs, self.ep, self.log = {}, {}, {}, []
        self.model = boto3.client("bedrock-agentcore-control", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x").meta.service_model
        self.exceptions = type("E", (), {"ResourceNotFoundException": KeyError})

    def __getattr__(self, op):
        fn = object.__getattribute__(self, "_" + op)

        def call(**k):
            name = next(n for n in self.model.operation_names if n.lower() == op.replace("_", ""))
            validate_parameters(k, self.model.operation_model(name).input_shape)
            self.log.append(op)
            return copy.deepcopy(fn(**k))
        return call

    def _list_agent_runtimes(self):
        return {"agentRuntimes": [v[-1] for v in self.rt.values()]}

    def _get_agent_runtime(self, agentRuntimeId):
        return self.rt[agentRuntimeId][-1]

    def _save(self, store, key, rec):
        store.setdefault(key, []).append(rec)
        return rec

    def _create_agent_runtime(self, agentRuntimeName, **k):
        i = f"{agentRuntimeName}-abcdefghij"
        return self._save(self.rt, i, {**k, "agentRuntimeName": agentRuntimeName, "agentRuntimeId": i, "agentRuntimeVersion": "1", "status": "READY",
                                       "agentRuntimeArn": f"arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/{i}"})

    def _update_agent_runtime(self, agentRuntimeId, **k):
        return self._save(self.rt, agentRuntimeId, {**self.rt[agentRuntimeId][-1], **k, "agentRuntimeVersion": str(len(self.rt[agentRuntimeId]) + 1)})

    def _get_agent_runtime_endpoint(self, agentRuntimeId, endpointName):
        return self.ep[agentRuntimeId, endpointName]

    def _create_agent_runtime_endpoint(self, agentRuntimeId, name, agentRuntimeVersion, description):
        self.ep[agentRuntimeId, name] = {"name": name, "status": "READY", "liveVersion": agentRuntimeVersion, "description": description}
        return {}

    def _update_agent_runtime_endpoint(self, endpointName, **k):
        return self._create_agent_runtime_endpoint(name=endpointName, **k)

    def _list_agent_runtime_endpoints(self, agentRuntimeId):
        return {"runtimeEndpoints": [e for (r, _), e in self.ep.items() if r == agentRuntimeId]}

    def _delete_agent_runtime_endpoint(self, agentRuntimeId, endpointName):
        return self.ep.pop((agentRuntimeId, endpointName))

    def _list_harnesses(self):
        return {"harnesses": [v[-1] for v in self.hs.values()]}

    def _get_harness(self, harnessId, harnessVersion=None):
        return {"harness": self.hs[harnessId][int(harnessVersion or 0) - 1]}

    def _create_harness(self, harnessName, **k):
        i = f"{harnessName}-abcdefghij"
        return {"harness": self._save(self.hs, i, {**k, "harnessName": harnessName, "harnessId": i, "harnessVersion": "1", "status": "READY",
                                                   "arn": f"arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/{i}"})}

    def _update_harness(self, harnessId, **k):
        k = {a: b["optionalValue"] if a in deploy.OPTIONAL else b for a, b in k.items()}
        return {"harness": self._save(self.hs, harnessId, {**self.hs[harnessId][-1], **k, "harnessVersion": str(len(self.hs[harnessId]) + 1)})}

    def _get_harness_endpoint(self, harnessId, endpointName):
        return {"endpoint": self.ep[harnessId, endpointName]}

    def _create_harness_endpoint(self, harnessId, endpointName, targetVersion, description):
        self.ep[harnessId, endpointName] = {"status": "READY", "targetVersion": targetVersion, "description": description}
        return {}

    _update_harness_endpoint = _create_harness_endpoint

    def _delete_harness(self, harnessId):
        return self.hs.pop(harnessId)

    def _delete_agent_runtime(self, agentRuntimeId):
        return self.rt.pop(agentRuntimeId)


@pytest.fixture
def aws(monkeypatch):
    f = FakeAWS()
    monkeypatch.setattr(deploy, "client", lambda name: f)
    return f


def release(n):
    return {**S, "env": {**S["env"], "RELEASE_ID": f"r{n}"}}


def test_builder_goes_live_only_after_its_checks(aws):
    good, bad = lambda n, arn: [], lambda n, arn: ["wrong answer"]

    def live():
        return deploy.Harnesses().live("plm_dev_docs_helper-abcdefghij")[0]
    with pytest.raises(deploy.GateFailed):  # the very first version can fail too
        deploy.apply_agent("docs_helper", S, bad)
    assert live() is None
    assert deploy.apply_agent("docs_helper", S, good)["live"] == "1"
    n = len(aws.log)
    assert deploy.apply_agent("docs_helper", S, good)["result"] == "no change"
    assert not [x for x in aws.log[n:] if x.startswith(("create", "update_harness", "update_agent_runtime")) and not x.endswith("endpoint")]
    with pytest.raises(deploy.GateFailed, match="prod stays on 1"):
        deploy.apply_agent("docs_helper", release(2), bad)
    assert live() == "1"
    assert deploy.apply_agent("docs_helper", release(3), good)["live"] == "3"
    assert deploy.rollback("docs_helper", S)["live"] == "1"  # not 2, which failed
    with pytest.raises(SystemExit):
        deploy.rollback("docs_helper", S)
    h = aws.hs["plm_dev_docs_helper-abcdefghij"]
    assert h[0]["allowedTools"] == ["@plm/search_docs", "@plm/get_topic", "@plm/lookup_error"]  # no shell, no files
    assert [x["tools"][0]["config"]["remoteMcp"]["url"][-2:] for x in h] == ["v1", "v2", "v3"]
    assert "PLM_SERVE" not in str(h) and deploy.plan(S)[1].startswith("create: impact_analyst")
    for i in range(4, 12):
        deploy.apply_agent("docs_helper", release(i), good)
    assert sum(k[1].startswith("v") for k in aws.ep) == deploy.KEEP_TOOL_VERSIONS


def test_prune_only_touches_this_environment(aws):
    deploy.apply_agent("docs_helper", S, lambda n, a: [])
    aws._create_harness("plm_dev_old_one")
    aws._create_harness("plm_prod_old_one")
    assert deploy.prune(S) == ["old_one"]
    assert set(aws.hs) == {"plm_dev_docs_helper-abcdefghij", "plm_prod_old_one-abcdefghij"}


def test_reading_a_harness_answer(monkeypatch):
    ev = [{"messageStart": {}}, {"contentBlockDelta": {"delta": {"text": "Let me look."}}}, {"messageStop": {"stopReason": "tool_use"}},
          {"messageStart": {}}, {"contentBlockDelta": {"delta": {"text": "Import the certificate into the trust store."}}}, {"messageStop": {"stopReason": "end_turn"}}]
    sent = {}
    monkeypatch.setattr(deploy, "client", lambda n: type("C", (), {"invoke_harness": lambda s, **k: sent.update(k) or {"stream": ev}})())
    arn = "arn:aws:bedrock-agentcore:us-east-1:123456789012:harness/x-abcdefghij"
    assert deploy.ask_harness(arn, "prod", "hi") == "Import the certificate into the trust store."
    m = boto3.client("bedrock-agentcore", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x").meta.service_model
    validate_parameters(sent, m.operation_model("InvokeHarness").input_shape)
    ev[-1] = {"messageStop": {"stopReason": "max_iterations_exceeded"}}
    assert len(deploy.check_agent("docs_helper", arn)) == 2


async def test_deepeval_gate_runs_through_invocations(core, aws, monkeypatch):
    """The same DeepEval gate as on ECS, but every question goes through AgentCore's request format."""
    from plm.evals.run import evaluate

    class Direct(deploy.RuntimeClient):
        async def post(self, path, json, headers):
            hit = {}

            def keep(body):
                hit.update(body)
                raise StopAsyncIteration
            self.invoke = keep
            try:
                await super().post(path, json, headers)
            except (StopAsyncIteration, RuntimeError):
                pass
            r = await core(**hit)
            self.invoke = lambda body: r
            return await super().post(path, json, headers)
    rep = await evaluate(using=Direct(None))
    assert rep["passed"], rep
    with pytest.raises(deploy.GateFailed):
        deploy.apply_runtime(S, lambda arn: {**rep, "passed": False, "blocked_by": "x"})
    assert deploy.apply_runtime(S, lambda arn: rep)["live"] == "1"
    assert deploy.apply_runtime(release(2), lambda arn: rep) == {"runtime": "triage", "result": "live", "live": "2", "previous": "1"}
    assert deploy.rollback("triage", S)["live"] == "1"


def test_secrets_are_loaded_by_name(monkeypatch):
    import os

    from plm.agentcore import serve
    monkeypatch.setenv("APP_SECRET_ARN", "arn:x")
    monkeypatch.setenv("KEEP_ME", "a")
    monkeypatch.delenv("NEW_ONE", raising=False)
    monkeypatch.setattr(boto3, "client", lambda n: type("C", (), {"get_secret_value": lambda s, SecretId: {"SecretString": json.dumps({"KEEP_ME": "b", "NEW_ONE": "c"})}})())
    serve.load_secrets()
    assert (os.environ["KEEP_ME"], os.environ.pop("NEW_ONE")) == ("a", "c")
