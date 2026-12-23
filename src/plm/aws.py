"""One place that creates AWS clients, so AWS_ENDPOINT_URL (LocalEmu / Floci) works everywhere."""
import os
from functools import lru_cache

import boto3
from botocore.config import Config as Boto


@lru_cache
def client(name: str):
    return boto3.client(name, region_name=os.getenv("AWS_REGION", "us-east-1"), endpoint_url=os.getenv("AWS_ENDPOINT_URL") or None,
                        config=Boto(retries={"max_attempts": 4, "mode": "adaptive"}, connect_timeout=5, read_timeout=90))
