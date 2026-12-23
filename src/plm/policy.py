"""Tool policy: which graph node and which role may call which tool, and what needs approval.

The node checks first, then signs a short-lived token for one tool call. The MCP server checks the token and the
same policy again, so calling a server directly gets you nothing.
"""
from __future__ import annotations

import hashlib
import json
import os
import time

import jwt

from .config import cfg


class PolicyDenied(Exception):
    pass


def _key() -> str:
    k = os.getenv("TOOL_TOKEN_KEY")
    if not k:
        if cfg().platform.mode == "cloud":
            raise RuntimeError("TOOL_TOKEN_KEY is not set")
        k = "local-development-key-not-for-production-use"
    return k


def draft_hash(draft: dict) -> str:
    return hashlib.sha256(json.dumps({k: draft.get(k) for k in ("product", "error_code", "title", "body")}, sort_keys=True).encode()).hexdigest()


def check(node: str, role: str, tool: str, calls: int = 0) -> None:
    p = cfg().tool_policy
    if node not in p.nodes or tool not in p.nodes[node].tools:
        raise PolicyDenied(f"node '{node}' may not call '{tool}'")
    if tool not in p.roles.get(role, []):
        raise PolicyDenied(f"role '{role}' may not call '{tool}'")
    if calls >= p.nodes[node].max_calls:
        raise PolicyDenied(f"node '{node}' reached its limit of {p.nodes[node].max_calls} calls")


def check_approval(tool: str, requester: str, approval: dict | None, draft: dict | None) -> None:
    rule = cfg().tool_policy.approvals.get(tool)
    if not rule:
        return
    if not approval:
        raise PolicyDenied(f"'{tool}' needs approval")
    if rule.humans_only and approval.get("type") != "human":
        raise PolicyDenied("only a person can approve this")
    if approval.get("role") not in rule.approver_roles:
        raise PolicyDenied(f"role '{approval.get('role')}' may not approve '{tool}'")
    if approval.get("by") == requester and not rule.allow_self_approval:
        raise PolicyDenied("you cannot approve your own request")
    if draft is not None and approval.get("draft_hash") != draft_hash(draft):
        raise PolicyDenied("the draft changed after it was approved")


def sign(node: str, tool: str, user: dict, thread: str, indexes: dict, approval: dict | None = None) -> str:
    now = int(time.time())
    return jwt.encode({"iat": now, "exp": now + cfg().tool_policy.token_ttl_seconds, "aud": tool, "node": node, "sub": user["id"], "role": user["role"],
                       "tenant": user["tenant"], "groups": user["groups"], "thread": thread, "indexes": indexes, "approval": approval}, _key(), algorithm="HS256")


def verify(token: str | None, tool: str, draft: dict | None = None) -> dict:
    if not token:
        raise PolicyDenied("no tool token")
    try:
        c = jwt.decode(token, _key(), algorithms=["HS256"], audience=tool, options={"require": ["exp", "aud", "sub"]})
    except jwt.PyJWTError as e:
        raise PolicyDenied(f"bad tool token: {e}") from e
    check(c["node"], c["role"], tool)
    check_approval(tool, c["sub"], c.get("approval"), draft)
    return c
