"""Reads "file arrived" events from SQS and updates the lake and the live indexes.

S3 -> EventBridge -> SQS -> this worker -> bronze/silver/gold -> index sync. A message is deleted only after the
work is done, so a failure is retried by SQS and ends in the dead-letter queue.
"""
from __future__ import annotations

import json
import logging
import os
import signal
from urllib.parse import unquote_plus

from .. import db
from ..aws import client
from ..lake import pipeline
from ..release import index_manager
from .pdf import pdf_to_dita

log = logging.getLogger("plm.ingest")


def seen(key: str) -> bool:
    return bool(db.rows("SELECT 1 FROM ingest_seen WHERE etag_key=%s", (key,)))


def handle(messages: list[dict], prefix: str = "raw/") -> dict:
    """One batch. Returns receipt handles that may be deleted."""
    new, done = [], []
    for m in messages:
        d = json.loads(m["Body"]).get("detail", {})
        o, bucket = d.get("object", {}), d.get("bucket", {}).get("name")
        key = unquote_plus(o.get("key", ""))
        mark = f"{bucket}/{key}@{o.get('etag')}"
        done.append(m["ReceiptHandle"])
        if key.startswith(prefix) and not seen(mark) and mark not in new:  # the same event can arrive twice
            new.append(mark)
            if key.lower().endswith(".pdf"):
                pdf_to_dita(bucket, key, prefix)  # writes DITA next to it, which raises its own event
    if new:
        r = pipeline.run()
        if r["changed_files"]:
            index_manager.build(os.getenv("RELEASE_ID", "dev"))
        for k in new:
            db.rows("INSERT INTO ingest_seen (etag_key) VALUES (%s) ON CONFLICT DO NOTHING", (k,))
        log.info("processed %d files: %s", len(new), r)
    return {"new": len(new), "done": done}


def main():
    logging.basicConfig(level="INFO")
    q, url, stop = client("sqs"), os.environ["INGEST_QUEUE_URL"], []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
    db.migrate()
    while not stop:
        msgs = q.receive_message(QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=20).get("Messages", [])
        if not msgs:
            continue
        try:
            for h in handle(msgs)["done"]:
                q.delete_message(QueueUrl=url, ReceiptHandle=h)
        except Exception:
            log.exception("batch failed; SQS will retry it")


if __name__ == "__main__":
    main()
