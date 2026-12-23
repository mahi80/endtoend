"""The ECS deployment hook: start once, wait, then pass or fail."""
import importlib.util
from pathlib import Path


class Ecs:
    def __init__(self, exit_code):
        self.exit_code, self.started, self.polls = exit_code, [], 0

    def run_task(self, **k):
        self.started.append(k)
        return {"tasks": [{"taskArn": "t1"}], "failures": []}

    def describe_tasks(self, **k):
        self.polls += 1
        return {"tasks": [{"lastStatus": "RUNNING" if self.polls < 3 else "STOPPED", "containers": [{"exitCode": self.exit_code}]}]}


def play(monkeypatch, exit_code):
    import boto3
    for k in ("CLUSTER", "TASK", "SUBNETS", "SG", "TEST_URL"):
        monkeypatch.setenv(k, "x")
    ecs = Ecs(exit_code)
    monkeypatch.setattr(boto3, "client", lambda n: ecs)
    spec = importlib.util.spec_from_file_location("gate", Path(__file__).parents[1] / "infra/aws/gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    ev, seen = {"executionId": "e1", "lifecycleStage": "POST_TEST_TRAFFIC_SHIFT"}, []
    for _ in range(10):
        r = gate.handler(ev)
        seen.append(r["hookStatus"])
        if r["hookStatus"] != "IN_PROGRESS":
            break
        ev = {**ev, "hookDetails": r["hookDetails"]}
    assert len(ecs.started) == 1
    return seen


def test_gate(monkeypatch):
    assert play(monkeypatch, 0) == ["IN_PROGRESS"] * 3 + ["SUCCEEDED"]
    assert play(monkeypatch, 1)[-1] == "FAILED"
