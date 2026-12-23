"""Our agent as an A2A server. An A2A context is a LangGraph thread; a pause becomes INPUT_REQUIRED."""
from __future__ import annotations

import os

from a2a.helpers import get_data_parts, get_message_text, new_data_part, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, HTTPAuthSecurityScheme, SecurityScheme

from .. import db
from ..identity import NotSignedIn, agent
from ..runtime import Conflict, NotAllowed

WAIT = "A support lead must approve the ticket in the PLM triage app. Send any message on this task afterwards to get the result."


class TriageExecutor(AgentExecutor):
    def __init__(self, get_runtime):
        self.rt = get_runtime

    async def execute(self, context, event_queue):
        if not context.current_task:
            await event_queue.enqueue_event(new_task_from_user_message(context.message))
        up = TaskUpdater(event_queue, context.task_id, context.context_id)
        try:
            user = agent(context.call_context.state.get("headers", {}))
        except NotSignedIn as e:
            return await up.reject(new_text_message(str(e)))
        await up.start_work()
        rt, text = self.rt(), get_message_text(context.message)
        log = next((str(d.get("log", "")) for d in get_data_parts(context.message.parts) if hasattr(d, "get")), "")
        tid = f"a2a-{user['id']}-{context.context_id}"  # the caller's id is part of the key: one agent can't reach another's thread
        try:
            if not db.rows("SELECT 1 FROM threads WHERE id=%s", (tid,)):
                db.rows("INSERT INTO threads (id,tenant,owner,channel,topology,release) VALUES (%s,%s,%s,'a2a',%s,%s)", (tid, user["tenant"], user["id"], rt.topology, "a2a"))
                v = await rt.ask(user, text, log, thread=tid)
            else:
                v = await rt.view(tid)
                if v["waiting_for"] and v["waiting_for"]["type"] == "clarification":
                    v = await rt.resume(user, tid, {"text": text})
                elif not v["waiting_for"] and not context.current_task:
                    v = await rt.ask(user, text, log, thread=tid)  # new question in the same conversation
        except (NotAllowed, Conflict) as e:
            return await up.failed(new_text_message(str(e)))
        w = v["waiting_for"]
        if w:
            return await up.requires_input(new_text_message(w["question"] if w["type"] == "clarification" else WAIT))
        await up.add_artifact([new_text_part(v["answer"]), new_data_part({"status": v["status"], "sources": [e["source"] for e in v["evidence"]]})], name="answer")
        await up.complete()

    async def cancel(self, context, event_queue):
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()


def routes(get_runtime) -> list:
    url = os.getenv("PUBLIC_URL", "http://localhost:8000").rstrip("/") + "/a2a"
    card = AgentCard(name="PLM triage agent", description="Explains PLM errors and logs, finds the fix, the impact and the affected sites.", version="1.0.0",
                     capabilities=AgentCapabilities(streaming=True), default_input_modes=["text/plain", "application/json"], default_output_modes=["text/plain", "application/json"],
                     supported_interfaces=[AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")],
                     security_schemes={"bearer": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="bearer"))},
                     skills=[AgentSkill(id="triage", name="Triage a PLM problem", description="Send a question as text; optionally a data part {\"log\": \"...\"}.",
                                        tags=["plm", "support", "logs"], examples=["NX Integration 2312 stops with NX-301. What is the fix and what else is affected?"])])
    h = DefaultRequestHandler(agent_executor=TriageExecutor(get_runtime), task_store=InMemoryTaskStore(), agent_card=card)
    return [*create_agent_card_routes(card), *create_jsonrpc_routes(h, "/a2a")]
