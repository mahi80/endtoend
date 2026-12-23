"""DeepEval gate, canary decision, ingestion through an AWS emulator, PDFs, Bedrock request format."""
import io
import json
import os
import time

import pytest
from conftest import TMP

from plm.evals import run as ev
from plm.release import canary


async def test_deepeval_gate(rt, monkeypatch):
    from contextlib import asynccontextmanager

    from plm import api

    @asynccontextmanager
    async def life(app):
        app.state.rt = rt
        yield
    monkeypatch.setattr(api, "life", life)
    rep = await ev.evaluate()
    assert rep["passed"], rep
    # one dead service must block the release, even though the average still looks good
    from plm.servers import mcp_servers

    def down(*a):
        raise ConnectionError("Ontop is down")
    with monkeypatch.context() as m:
        m.setattr(mcp_servers, "run_named", down)
        dead = await ev.evaluate()
    assert min(dead["average"][k] / dead["limits"][k] for k in ("expected_facts", "groundedness")) >= 1
    assert not dead["passed"] and any("sites-only" in x for x in dead["blocked_by"]["worst_case"])
    monkeypatch.setitem(ev.METRICS, "groundedness", lambda tc: (0.5, "made worse on purpose"))
    rep = await ev.evaluate()
    assert not rep["passed"] and list(rep["blocked_by"]) == ["groundedness"]


def test_canary_verdict():
    assert canary.verdict(0, 100, 500) is None
    assert "error rate" in canary.verdict(5, 100, 500)
    assert "latency" in canary.verdict(0, 100, 16000)
    assert "only 2" in canary.verdict(0, 2, 100), "no traffic is not a pass"


def test_canary_uses_only_the_new_window():
    a = {"total": 100, "errors": 50, "buckets": {0.1: 0, 1.0: 100, float("inf"): 100}}
    b = {"total": 200, "errors": 50, "buckets": {0.1: 100, 1.0: 200, float("inf"): 200}}
    assert canary.window(a, b) == (0, 100, 100.0)


class FakeBedrock:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def invoke_model(self, modelId, body):
        self.calls.append((modelId, json.loads(body)))
        return {"body": io.BytesIO(json.dumps(self.answers.pop(0)).encode())}


def test_bedrock_requests(monkeypatch):
    from plm import aws, llm
    fake = FakeBedrock({"content": [{"type": "tool_use", "input": {"intents": ["fix"]}}], "usage": {"input_tokens": 5, "output_tokens": 2}},
                       {"output": {"message": {"content": [{"toolUse": {"input": {"score": 0.9, "unsupported": []}}}]}}, "usage": {"inputTokens": 1, "outputTokens": 1}})
    monkeypatch.setattr(aws, "client", lambda n: fake)
    b = llm.Bedrock()
    assert b.classify("how to fix", "log") == ["fix"]
    assert b.judge("q", "a [1]", [{"n": 1, "text": "a", "heading": "h"}])["score"] == 0.9
    assert fake.calls[0][1]["tool_choice"] == {"type": "tool", "name": "out"} and "nova" in fake.calls[1][0]


def test_pdf_becomes_dita():
    from plm.ingest.pdf import blocks_to_dita
    from plm.lake import dita
    w = [{"Id": f"w{i}", "BlockType": "WORD", "Text": t} for i, t in enumerate(["Port", "28000", "A<B"])]
    bl = [{"Id": "l1", "BlockType": "LINE", "Text": "A<B", "Relationships": [{"Type": "CHILD", "Ids": ["w2"]}]},
          {"Id": "l2", "BlockType": "LINE", "Text": "Port", "Relationships": [{"Type": "CHILD", "Ids": ["w0"]}]},
          {"Id": "t", "BlockType": "TABLE", "Relationships": [{"Type": "CHILD", "Ids": ["c1", "c2"]}]},
          {"Id": "c1", "BlockType": "CELL", "RowIndex": 1, "ColumnIndex": 1, "Relationships": [{"Type": "CHILD", "Ids": ["w0"]}]},
          {"Id": "c2", "BlockType": "CELL", "RowIndex": 1, "ColumnIndex": 2, "Relationships": [{"Type": "CHILD", "Ids": ["w1"]}]}, *w]
    b = dita.blocks(dita.parse(blocks_to_dita(bl, "x", "T & U").encode(), "x"))
    assert b == [{"kind": "text", "text": "A<B"}, {"kind": "table", "text": "Port | 28000"}]


@pytest.mark.aws
@pytest.mark.skipif(not os.getenv("AWS_ENDPOINT_URL"), reason="start LocalEmu or Floci and set AWS_ENDPOINT_URL")
def test_file_arrives_through_events_and_queue(data, monkeypatch):
    """S3 -> EventBridge -> SQS -> worker -> live index. Then the same file again, then a poison message."""
    import uuid

    from plm import config
    from plm.aws import client
    from plm.ingest import bootstrap, worker
    from plm.lake import pipeline
    from plm.release import index_manager
    from plm.stores.search import cube_search
    bucket = queue = f"plm-{uuid.uuid4().hex[:8]}"
    url = bootstrap.bootstrap(bucket, queue, visibility=1, tries=2)
    s3, sqs = client("s3"), client("sqs")
    bootstrap.upload(TMP / "raw", bucket)
    c = config.load()
    c.platform.raw_uri, c.platform.lake_uri = f"s3://{bucket}/raw", f"s3://{bucket}/lake"
    monkeypatch.setattr(pipeline, "cfg", lambda: c)
    monkeypatch.setattr(index_manager, "cfg", lambda: c)
    assert pipeline.run()["topics"] == 617  # Delta tables on S3
    sqs.purge_queue(QueueUrl=url)
    time.sleep(1)

    def drain():
        n = 0
        while msgs := sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=3).get("Messages"):
            r = worker.handle(msgs)
            n += r["new"]
            for h in r["done"]:
                sqs.delete_message(QueueUrl=url, ReceiptHandle=h)
        return n
    drain()
    body = (TMP / "raw/nx-integration/error_1.dita").read_bytes().replace(b"Stop the Data Bridge.", b"Stop the Data Bridge first.")
    for _ in range(2):
        s3.put_object(Bucket=bucket, Key="raw/nx-integration/error_1.dita", Body=body)
    assert drain() == 1, "the second identical upload must not be processed again"
    hit = cube_search(index_manager.manifest("dev")["indexes"], "fix NX-301", ["plm-support"], "nx-integration")["hits"][0]
    assert "Stop the Data Bridge first." in hit["text"]
    s3.put_object(Bucket=bucket, Key="raw/wrong-place.pdf", Body=b"%PDF")
    dead = client("sqs").get_queue_url(QueueName=f"{queue}-dlq")["QueueUrl"]
    for _ in range(12):
        for m in sqs.receive_message(QueueUrl=url, WaitTimeSeconds=1).get("Messages", []):
            with pytest.raises(ValueError, match="PDF is not under"):
                worker.handle([m])
        time.sleep(1.1)
        if got := sqs.receive_message(QueueUrl=dead).get("Messages"):
            assert "wrong-place" in got[0]["Body"]
            return
    pytest.fail("the bad message never reached the dead-letter queue")
