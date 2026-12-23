"""The only way a graph node can reach a tool: policy check -> signed token -> MCP call -> audit."""
from __future__ import annotations

import asyncio
import json
import os

from mcp import Client

from . import db, policy
from . import telemetry as tel
from .servers import mcp_servers as srv


class ToolError(Exception):
    pass


async def mcp_call(tool: str, args: dict, token: str) -> object:
    base = os.getenv("MCP_URL")  # not set: call the servers in this process, over the same protocol
    target = f"{base.rstrip('/')}/{srv.WHERE[tool]}/mcp" if base else srv.SERVERS[srv.WHERE[tool]]
    async with Client(target, read_timeout_seconds=30) as c:
        r = await c.call_tool(tool, args, meta={srv.META: token})
    text = "".join(getattr(b, "text", "") for b in r.content)
    if r.is_error:
        raise policy.PolicyDenied(text.split("PolicyDenied: ", 1)[1]) if "PolicyDenied: " in text else ToolError(text)
    return json.loads(text)


class Gateway:
    """One per node run, so the call limit counts per run."""

    def __init__(self, node: str, user: dict, thread: str, indexes: dict):
        self.node, self.user, self.thread, self.indexes, self.calls = node, user, thread, indexes, 0

    async def _audit(self, tool, decision, reason=""):
        tel.TOOL.labels(tel.RELEASE, self.node, tool, decision).inc()
        await asyncio.to_thread(db.rows, "INSERT INTO audit (thread_id,node,tool,principal,role,decision,reason) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                                (self.thread, self.node, tool, self.user["id"], self.user["role"], decision, reason[:300]))

    async def token(self, tool: str, approval: dict | None = None, draft: dict | None = None) -> str:
        """Checks policy and returns a signed one-tool token. Used directly when another agent makes the call for us."""
        try:
            policy.check(self.node, self.user["role"], tool, self.calls)
            policy.check_approval(tool, self.user["id"], approval, draft)
        except policy.PolicyDenied as e:
            await self._audit(tool, "denied", str(e))
            raise
        self.calls += 1
        await self._audit(tool, "allowed")
        return policy.sign(self.node, tool, self.user, self.thread, self.indexes, approval)

    async def call(self, tool: str, **args):
        tok = await self.token(tool)
        with tel.span(f"tool.{tool}", **{"plm.node": self.node}):
            return await mcp_call(tool, args, tok)
