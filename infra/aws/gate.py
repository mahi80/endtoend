"""ECS deployment hook. Runs DeepEval against green through the test listener, before any user reaches it.

ECS calls this again every 30 seconds while the answer is IN_PROGRESS and passes hookDetails back to us.
"""
import os

import boto3

ecs = boto3.client("ecs")


def handler(event, _context=None):
    d = event.get("hookDetails") or {}
    if not d.get("taskArn"):
        r = ecs.run_task(
            cluster=os.environ["CLUSTER"], taskDefinition=os.environ["TASK"], launchType="FARGATE", startedBy="deepeval-gate",
            clientToken=event.get("executionId", "")[:64],  # a repeated call can't start a second run
            networkConfiguration={"awsvpcConfiguration": {"subnets": os.environ["SUBNETS"].split(","), "securityGroups": [os.environ["SG"]], "assignPublicIp": "DISABLED"}},
            overrides={"containerOverrides": [{"name": "job", "environment": [{"name": "EVAL_JUDGE", "value": "bedrock"}],
                                               "command": ["python", "-m", "plm.evals.run", "--base-url", os.environ["TEST_URL"]]}]})
        if not r["tasks"]:
            print("could not start DeepEval:", r["failures"])
            return {"hookStatus": "FAILED"}
        return {"hookStatus": "IN_PROGRESS", "callBackDelay": 30, "hookDetails": {"taskArn": r["tasks"][0]["taskArn"], "checks": 0}}
    n = int(d.get("checks", 0)) + 1
    tasks = ecs.describe_tasks(cluster=os.environ["CLUSTER"], tasks=[d["taskArn"]])["tasks"]
    if not tasks or n > 60:  # 30 minutes
        return {"hookStatus": "FAILED"}
    if tasks[0]["lastStatus"] != "STOPPED":
        return {"hookStatus": "IN_PROGRESS", "callBackDelay": 30, "hookDetails": {"taskArn": d["taskArn"], "checks": n}}
    ok = tasks[0]["containers"][0].get("exitCode") == 0
    print("DeepEval", "passed" if ok else "failed", tasks[0].get("stoppedReason"))
    return {"hookStatus": "SUCCEEDED" if ok else "FAILED"}
