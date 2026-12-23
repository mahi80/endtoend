"""Which AWS calls this project makes does an emulator answer? Usage: AWS_ENDPOINT_URL=... python infra/probe_emulator.py"""
import json
import uuid

import boto3
from botocore.config import Config

N = f"p{uuid.uuid4().hex[:8]}"
ROLE = "arn:aws:iam::123456789012:role/x"


def c(name):
    return boto3.client(name, region_name="us-east-1", config=Config(retries={"max_attempts": 1}, read_timeout=30))


def body(model, b):
    return json.loads(c("bedrock-runtime").invoke_model(modelId=model, body=json.dumps(b))["body"].read())


CLAUDE = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
MSG = {"anthropic_version": "bedrock-2023-05-31", "max_tokens": 20, "messages": [{"role": "user", "content": "hi"}]}
CALLS = {
    "s3.create_bucket": lambda: c("s3").create_bucket(Bucket=N),
    "s3.put_object": lambda: c("s3").put_object(Bucket=N, Key="a.pdf", Body=b"%PDF-1.4"),
    "sqs.create_queue": lambda: c("sqs").create_queue(QueueName=N),
    "events.put_rule": lambda: c("events").put_rule(Name=N, EventPattern='{"source":["aws.s3"]}'),
    "stepfunctions.create_state_machine": lambda: c("stepfunctions").create_state_machine(
        name=N, roleArn=ROLE, definition='{"StartAt":"A","States":{"A":{"Type":"Pass","End":true}}}'),
    "secretsmanager.create_secret": lambda: c("secretsmanager").create_secret(Name=N, SecretString="x"),
    "ecs.create_cluster": lambda: c("ecs").create_cluster(clusterName=N),
    "elbv2.describe_load_balancers": lambda: c("elbv2").describe_load_balancers(),
    "cognito.create_user_pool": lambda: c("cognito-idp").create_user_pool(PoolName=N),
    "opensearch.create_domain": lambda: c("opensearch").create_domain(DomainName=N),
    "neptune.create_db_cluster": lambda: c("neptune").create_db_cluster(DBClusterIdentifier=N, Engine="neptune"),
    "rds.create_db_instance": lambda: c("rds").create_db_instance(DBInstanceIdentifier=N, Engine="postgres", DBInstanceClass="db.t4g.micro", AllocatedStorage=20,
                                                                  MasterUsername="plm", MasterUserPassword=uuid.uuid4().hex),
    "textract.start_document_analysis": lambda: c("textract").start_document_analysis(DocumentLocation={"S3Object": {"Bucket": N, "Name": "a.pdf"}}, FeatureTypes=["TABLES"]),
    "bedrock.invoke_model (Claude)": lambda: body(CLAUDE, MSG),
    "bedrock.invoke_model (Titan embedding)": lambda: len(body("amazon.titan-embed-text-v2:0", {"inputText": "hi", "dimensions": 1024})["embedding"]),
    "bedrock.converse": lambda: c("bedrock-runtime").converse(modelId=CLAUDE, messages=[{"role": "user", "content": [{"text": "hi"}]}])["output"],
    "agentcore.list_agent_runtimes": lambda: c("bedrock-agentcore-control").list_agent_runtimes(),
    "agentcore.create_agent_runtime": lambda: c("bedrock-agentcore-control").create_agent_runtime(
        agentRuntimeName=N, roleArn=ROLE, networkConfiguration={"networkMode": "PUBLIC"},
        agentRuntimeArtifact={"containerConfiguration": {"containerUri": "123456789012.dkr.ecr.us-east-1.amazonaws.com/plm:1"}}),
    "agentcore.list_harnesses": lambda: c("bedrock-agentcore-control").list_harnesses(),
    "agentcore.create_harness": lambda: c("bedrock-agentcore-control").create_harness(harnessName=N, executionRoleArn=ROLE),
}
for name, call in CALLS.items():
    try:
        r = call()
        print(f"OK    {name:42} {json.dumps(r, default=str)[:140] if 'bedrock' in name else ''}")
    except Exception as e:  # noqa: BLE001 - the point is to list them all
        print(f"FAIL  {name:42} {type(e).__name__}: {str(e)[:170]}")
