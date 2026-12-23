"""Four MCP servers. Tenant, groups and index names come from the signed token, never from tool arguments."""
from __future__ import annotations

import contextlib
import hashlib
import json

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .. import db, policy
from ..stores.graph import graph
from ..stores.ontology import run_named
from ..stores.search import cube_search

META = "plm/token"
knowledge = MCPServer("plm-knowledge", version="1.0.0", log_level="WARNING", instructions="Read-only search over product documentation.")
graph_srv = MCPServer("plm-graph", version="1.0.0", log_level="WARNING", instructions="Read-only dependency graph.")
ontology = MCPServer("plm-ontology", version="1.0.0", log_level="WARNING", instructions="Read-only saved SPARQL queries.")
ticket = MCPServer("plm-ticket", version="1.0.0", log_level="WARNING", instructions="Ticket drafts and tickets. Creating a ticket needs a person's approval.")
SERVERS = {"knowledge": knowledge, "graph": graph_srv, "ontology": ontology, "ticket": ticket}
WHERE = {"search_docs": "knowledge", "get_topic": "knowledge", "lookup_error": "graph", "impact_of": "graph", "run_named_query": "ontology",
         "draft_ticket": "ticket", "create_ticket": "ticket"}


def _claims(ctx: Context, tool: str, draft: dict | None = None) -> dict:
    meta = ctx.request_context.meta or {}
    token = meta.get(META) if hasattr(meta, "get") else getattr(meta, "model_extra", {}).get(META)
    try:
        return policy.verify(token, tool, draft)
    except policy.PolicyDenied as e:
        raise ToolError(f"PolicyDenied: {e}") from e  # MCP hides the text of any other exception


@knowledge.tool()
def search_docs(ctx: Context, query: str, product: str = "", release: str = "", question_type: str = "", exclude_books: list[str] | None = None) -> str:
    """Search product documentation. question_type is one of: fix, how_to, fact."""
    c = _claims(ctx, "search_docs")
    r = cube_search(c["indexes"], query[:1000], c["groups"], product or None, release or None, question_type or None, exclude_books=exclude_books)
    keep = ("chunk_id", "family", "products", "releases", "doc_type", "title", "error_code", "source", "text", "score")
    return json.dumps({**r, "hits": [{k: h[k] for k in keep} for h in r["hits"]]})


@knowledge.tool()
def get_topic(ctx: Context, chunk_id: str) -> str:
    """Read one documentation chunk by id."""
    c = _claims(ctx, "get_topic")
    r = db.rows("SELECT title, text, source FROM chunks WHERE chunk_id=%s AND index_name = ANY(%s) AND groups && %s", (chunk_id, list(c["indexes"].values()), c["groups"]))
    return json.dumps(r[0] if r else None)


@graph_srv.tool()
def lookup_error(ctx: Context, code: str) -> str:
    """Find the component and product behind an error code."""
    _claims(ctx, "lookup_error")
    return json.dumps(graph().error(code.upper()[:20]))


@graph_srv.tool()
def impact_of(ctx: Context, component_id: str, depth: int = 3) -> str:
    """List components that depend, directly or indirectly, on a component."""
    _claims(ctx, "impact_of")
    return json.dumps(graph().impact(component_id[:200], max(1, min(depth, 4))))


@ontology.tool()
def run_named_query(ctx: Context, name: str, product: str, release: str = "") -> str:
    """Run a saved query: sites_running or product_releases."""
    c = _claims(ctx, "run_named_query")
    return json.dumps(run_named(name, {"tenant": c["tenant"], "product": product, "release": release}))


@ticket.tool()
def draft_ticket(ctx: Context, product: str, error_code: str, title: str, body: str) -> str:
    """Prepare a ticket. Nothing is saved."""
    _claims(ctx, "draft_ticket")
    d = {"product": product, "error_code": error_code, "title": title[:200], "body": body[:4000]}
    return json.dumps({**d, "draft_hash": policy.draft_hash(d)})


@ticket.tool()
def create_ticket(ctx: Context, product: str, error_code: str, title: str, body: str, idempotency_key: str) -> str:
    """Create an approved ticket. Repeating the same idempotency_key returns the first ticket."""
    d = {"product": product, "error_code": error_code, "title": title, "body": body}
    c = _claims(ctx, "create_ticket", d)
    key = hashlib.sha256(f"{c['tenant']}|{c['thread']}|{idempotency_key}".encode()).hexdigest()
    new = db.rows("""INSERT INTO tickets (idempotency_key, tenant, product, error_code, title, body, requested_by, approved_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                     ON CONFLICT (idempotency_key) DO NOTHING RETURNING id, title, approved_by""",
                  (key, c["tenant"], product, error_code, title, body, c["sub"], c["approval"]["by"]))
    row = new or db.rows("SELECT id, title, approved_by FROM tickets WHERE idempotency_key=%s", (key,))
    return json.dumps({**row[0], "created": bool(new)})


def app():
    """All four servers in one web app: /knowledge/mcp, /graph/mcp, /ontology/mcp, /ticket/mcp (stateless)."""
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Mount, Route
    sec = TransportSecuritySettings(enable_dns_rebinding_protection=False)  # private network; every call needs a signed token
    apps = {n: s.streamable_http_app(stateless_http=True, json_response=True, transport_security=sec) for n, s in SERVERS.items()}

    @contextlib.asynccontextmanager
    async def life(_):
        async with contextlib.AsyncExitStack() as st:
            for s in SERVERS.values():
                await st.enter_async_context(s.session_manager.run())
            yield
    return Starlette(routes=[Route("/healthz", lambda r: PlainTextResponse("ok")), *(Mount(f"/{n}", a) for n, a in apps.items())], lifespan=life)
