"""Starts both AgentCore start commands inside the running stack and calls them over HTTP, as AgentCore would.
docker compose exec -T app python - < infra/smoke_agentcore.py"""
import asyncio
import os
import subprocess
import sys
import time

import httpx
from mcp import Client

run = [subprocess.Popen([sys.executable, "-m", "plm.agentcore.serve"], env={**os.environ, "PLM_SERVE": "agent"})]


def up(url):
    for _ in range(60):
        try:
            return httpx.get(url, timeout=5)
        except httpx.HTTPError:
            time.sleep(1)
    raise SystemExit(f"{url} did not start")


async def tools():
    async with Client("http://127.0.0.1:8001/mcp", read_timeout_seconds=30) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        r = await c.call_tool("lookup_error", {"code": "NX-301"})
        return names, r.content[0].text


try:
    assert up("http://127.0.0.1:8080/ping").json() == {"status": "Healthy"}
    r = httpx.post("http://127.0.0.1:8080/invocations", json={"prompt": "How do I fix NX-301?"}, timeout=120).json()
    assert r["status"] == "answered" and "trust store" in r["response"], r
    # port 8000 is taken by the app here, so the tool server gets 8001; in AgentCore it is 8000
    run.append(subprocess.Popen([sys.executable, "-c", "import uvicorn; from plm.servers.builder_mcp import app; uvicorn.run(app('impact_analyst'), host='0.0.0.0', port=8001)"]))
    up("http://127.0.0.1:8001/mcp")
    names, text = asyncio.run(tools())
    assert names == {"lookup_error", "impact_of", "run_named_query"} and "Data Bridge" in text, (names, text)
    print("AgentCore smoke test passed")
finally:
    for p in run:
        p.terminate()
