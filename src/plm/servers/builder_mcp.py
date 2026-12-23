"""MCP server for one agent from config/agents.yaml. It runs on AgentCore Runtime, one runtime per agent.

The agent's identity is fixed by BUILDER_AGENT when it is deployed, and only that agent's IAM role may call the runtime.
Every call still goes through the same gateway: policy, signed token, audit and metrics.
"""
from __future__ import annotations

import json
import os

from mcp.server import MCPServer

from ..config import cfg
from ..gateway import Gateway
from ..release.index_manager import manifest


def build(name: str) -> MCPServer:
    a = cfg().agents[name]
    user = {"id": f"agent:{name}", "role": "builder", "tenant": a.tenant, "groups": a.groups, "type": "agent"}
    s = MCPServer(f"plm-{name}", version="1.0.0", log_level="WARNING", instructions=a.description)

    async def call(tool: str, **args) -> str:
        return json.dumps(await Gateway("builder_agent", user, f"harness:{name}", manifest()["indexes"]).call(tool, **args))

    async def lookup_error(code: str) -> str:
        """Find the component and product behind an error code. Returns component_id and product."""
        return await call("lookup_error", code=code)

    async def search_docs(query: str, product: str = "", release: str = "", question_type: str = "") -> str:
        """Search product documentation. product is an id like nx-integration; question_type is one of: fix, how_to, fact."""
        return await call("search_docs", query=query, product=product, release=release, question_type=question_type)

    async def get_topic(chunk_id: str) -> str:
        """Read one documentation chunk by its chunk_id."""
        return await call("get_topic", chunk_id=chunk_id)

    async def impact_of(component_id: str, depth: int = 3) -> str:
        """List components that depend, directly or indirectly, on a component_id from lookup_error."""
        return await call("impact_of", component_id=component_id, depth=depth)

    async def run_named_query(name: str, product: str, release: str = "") -> str:
        """Run a saved query. name is sites_running or product_releases; product is an id like nx-integration."""
        return await call("run_named_query", name=name, product=product, release=release)

    for f in (lookup_error, search_docs, get_topic, impact_of, run_named_query):
        if f.__name__ in a.tools:
            s.tool()(f)
    return s


def app(name: str | None = None):
    from mcp.server.transport_security import TransportSecuritySettings
    return build(name or os.environ["BUILDER_AGENT"]).streamable_http_app(
        stateless_http=True, json_response=True, host="0.0.0.0", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
