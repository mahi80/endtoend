"""A separate A2A agent that owns tickets. It creates one only with a token that carries a person's approval."""
from __future__ import annotations

import os
from functools import lru_cache

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, new_data_message, new_data_part, new_task_from_user_message, new_text_message
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Role, SendMessageRequest, TaskState
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from .. import policy


class TicketExecutor(AgentExecutor):
    async def execute(self, context, event_queue):
        from ..gateway import ToolError, mcp_call
        if not context.current_task:
            await event_queue.enqueue_event(new_task_from_user_message(context.message))
        up = TaskUpdater(event_queue, context.task_id, context.context_id)
        await up.start_work()
        data = next(iter(get_data_parts(context.message.parts)), None)
        try:
            if not data or not {"draft", "key", "token"} <= set(data):
                raise ToolError("expected a data part with draft, key and token")
            d = data["draft"]
            t = await mcp_call("create_ticket", {"product": d["product"], "error_code": d["error_code"], "title": d["title"], "body": d["body"],
                                                 "idempotency_key": data["key"]}, data["token"])
        except policy.PolicyDenied as e:
            return await up.reject(new_text_message(str(e)))
        except (ToolError, KeyError) as e:
            return await up.failed(new_text_message(str(e)))
        await up.add_artifact([new_data_part(t)], name="ticket")
        await up.complete()

    async def cancel(self, context, event_queue):
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def card(url: str) -> AgentCard:
    return AgentCard(name="Ticketing agent", description="Creates approved support tickets.", version="1.0.0", capabilities=AgentCapabilities(streaming=True),
                     supported_interfaces=[AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")], default_input_modes=["application/json"],
                     default_output_modes=["application/json"],
                     skills=[AgentSkill(id="create-ticket", name="Create ticket", description="Creates one ticket from an approved draft.", tags=["ticket"])])


def app(url: str | None = None) -> Starlette:
    c = card(url or os.getenv("TICKET_AGENT_PUBLIC_URL", "http://localhost:9000/"))
    h = DefaultRequestHandler(agent_executor=TicketExecutor(), task_store=InMemoryTaskStore(), agent_card=c)
    return Starlette(routes=[Route("/healthz", lambda r: PlainTextResponse("ok")), *create_agent_card_routes(c), *create_jsonrpc_routes(h, "/")])


@lru_cache
def _local():
    return httpx.ASGITransport(app=app("http://ticket-agent/"))


async def send(draft: dict, key: str, token: str) -> dict:
    """A2A client. Without TICKET_AGENT_URL the agent runs in this process, over the same protocol."""
    url = os.getenv("TICKET_AGENT_URL")
    async with httpx.AsyncClient(transport=None if url else _local(), timeout=30) as hc:
        c = await create_client(url or "http://ticket-agent", ClientConfig(streaming=False, httpx_client=hc))
        msg = new_data_message({"draft": draft, "key": key, "token": token}, role=Role.ROLE_USER)
        task = None
        async for ev in c.send_message(SendMessageRequest(message=msg)):
            if ev.HasField("task"):
                task = ev.task
    if task is None:
        raise RuntimeError("the ticketing agent sent no task")
    if task.status.state == TaskState.TASK_STATE_COMPLETED:
        out = get_data_parts(task.artifacts[0].parts)[0]
        return {"id": int(out["id"]), "title": str(out["title"]), "approved_by": str(out["approved_by"]), "created": bool(out["created"])}
    why = "".join(p.text for p in task.status.message.parts)
    if task.status.state == TaskState.TASK_STATE_REJECTED:
        raise policy.PolicyDenied(why)
    raise RuntimeError(why or "the ticketing agent failed")
