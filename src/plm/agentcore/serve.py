"""Start command inside AgentCore. PLM_SERVE=agent runs the LangGraph agent, PLM_SERVE=tools runs one builder agent's MCP tools."""
import json
import os

import uvicorn


def load_secrets() -> None:
    """AgentCore has no secret injection and shows environment variables in its API, so only the secret's name goes there."""
    if arn := os.getenv("APP_SECRET_ARN"):
        import boto3
        for k, v in json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"]).items():
            os.environ.setdefault(k, v)


def main() -> None:
    load_secrets()  # before plm is imported: config reads the environment
    if os.getenv("PLM_SERVE", "agent") == "tools":
        from plm.servers.builder_mcp import app
        uvicorn.run(app(), host="0.0.0.0", port=8000)
    else:
        from plm.agentcore.app import app as agent
        uvicorn.run(agent, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
