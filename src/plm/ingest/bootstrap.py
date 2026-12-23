"""Creates the bucket, event rule, queue and dead-letter queue on a local emulator. In AWS, Terraform does this."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from ..aws import client


def bootstrap(bucket: str = "plm-lake", queue: str = "plm-ingest", visibility: int = 300, tries: int = 3) -> str:
    if not os.getenv("AWS_ENDPOINT_URL"):
        raise SystemExit("AWS_ENDPOINT_URL is not set. This script is only for a local emulator.")
    s3, sqs, ev = client("s3"), client("sqs"), client("events")
    s3.create_bucket(Bucket=bucket)

    def arn(u):
        return sqs.get_queue_attributes(QueueUrl=u, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    dlq = sqs.create_queue(QueueName=f"{queue}-dlq")["QueueUrl"]
    url = sqs.create_queue(QueueName=queue, Attributes={"VisibilityTimeout": str(visibility),
                                                        "RedrivePolicy": json.dumps({"deadLetterTargetArn": arn(dlq), "maxReceiveCount": tries})})["QueueUrl"]
    s3.put_bucket_notification_configuration(Bucket=bucket, NotificationConfiguration={"EventBridgeConfiguration": {}})
    rule = ev.put_rule(Name=queue, EventPattern=json.dumps({"source": ["aws.s3"], "detail-type": ["Object Created"],
                                                     "detail": {"bucket": {"name": [bucket]}, "object": {"key": [{"prefix": "raw/"}]}}}))["RuleArn"]
    # without this permission EventBridge drops the events silently, as real AWS does (Terraform sets the same policy)
    sqs.set_queue_attributes(QueueUrl=url, Attributes={"Policy": json.dumps({"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "sqs:SendMessage", "Resource": arn(url), "Condition": {"ArnEquals": {"aws:SourceArn": rule}}}]})})
    ev.put_targets(Rule=queue, Targets=[{"Id": "sqs", "Arn": arn(url)}])
    return url


def upload(folder: Path, bucket: str = "plm-lake") -> int:
    from concurrent.futures import ThreadPoolExecutor
    files = [p for p in folder.rglob("*") if p.is_file()]
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda p: client("s3").put_object(Bucket=bucket, Key=f"raw/{p.relative_to(folder).as_posix()}", Body=p.read_bytes()), files))
    return len(files)


if __name__ == "__main__":
    print(bootstrap())
    if "--upload" in sys.argv:
        from ..config import ROOT
        print(f"uploaded {upload(ROOT / 'data/raw')} files")
