"""The LangGraph agent behind AgentCore Runtime's HTTP contract: POST /invocations and GET /ping on port 8080.

Same graph, checkpointer, memory and policy as on ECS. Two checks on every call: AWS IAM decides which application may
call the runtime, and the person's Cognito ID token inside the request decides what they may do.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, Field

from .. import identity
from ..config import cfg
from ..release.index_manager import manifest
from ..runtime import Conflict, NotAllowed, runtime


@asynccontextmanager
async def life(app: FastAPI):
    manifest()
    async with runtime() as rt:
        app.state.rt = rt
        yield


app = FastAPI(lifespan=life, docs_url=None, openapi_url=None)


class Invocation(BaseModel):
    action: Literal["ask", "show", "resume", "history", "replay", "fork"] = "ask"
    prompt: str = Field("", max_length=4000)
    log: str = Field("", max_length=1_000_000)
    thread_id: str | None = None
    checkpoint_id: str | None = None
    values: dict = {}
    approved: bool | None = None
    text: str = Field("", max_length=1000)
    user_token: str | None = None
    eval_token: str | None = None
    user: str | None = None


def who(b: Invocation) -> dict:
    if cfg().platform.mode == "cloud":
        return identity.eval_user(b.eval_token, b.user) or identity.from_id_token(b.user_token or "")
    return identity.person({"x-user": b.user or "asha"}, {})


@app.post("/invocations")
async def invocations(b: Invocation):
    """Expected problems come back as status 'error' with HTTP 200, because AgentCore hides the body of any 4xx."""
    rt = app.state.rt
    try:
        u = who(b)
        if b.action != "ask" and not b.thread_id:
            raise Conflict("thread_id is missing")
        if b.action in ("replay", "fork") and not b.checkpoint_id:
            raise Conflict("checkpoint_id is missing")
        if b.action == "ask":
            if not b.prompt.strip():
                raise Conflict("prompt is missing")
            r = await rt.ask(u, b.prompt, b.log, b.thread_id, channel="agentcore")
        elif b.action == "show":
            await rt._thread(b.thread_id, u)
            r = await rt.view(b.thread_id)
        elif b.action == "resume":
            r = await rt.resume(u, b.thread_id, {"approved": b.approved, "text": b.text})
        elif b.action == "history":
            r = {"steps": await rt.history(u, b.thread_id)}
        elif b.action == "replay":
            r = await rt.replay(u, b.thread_id, b.checkpoint_id)
        else:
            r = await rt.fork(u, b.thread_id, b.checkpoint_id, b.values)
    except (identity.NotSignedIn, NotAllowed, Conflict) as e:
        return {"status": "error", "error": type(e).__name__, "response": str(e)}
    return {"response": r.get("answer", ""), "status": r.get("status", "success"), "result": r}


@app.get("/ping")
async def ping():
    return {"status": "Healthy"}
