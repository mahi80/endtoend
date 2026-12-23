"""HTTP API, HTMX screen, A2A endpoint, health and metrics."""
from __future__ import annotations

import logging
import os
import random
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from . import db, identity
from . import telemetry as tel
from .config import cfg
from .release.index_manager import manifest
from .runtime import Conflict, NotAllowed, runtime
from .servers import triage_agent

T = Path(__file__).parent / "templates"
log = logging.getLogger("plm")
FAULT = float(os.getenv("PLM_FAULT_RATE", "0")) if cfg().platform.mode != "cloud" else 0.0  # only for the rollback demo


@asynccontextmanager
async def life(app: FastAPI):
    manifest()  # refuse to start without a manifest: the load balancer then never sends traffic here
    async with runtime() as rt:
        app.state.rt = rt
        yield


app = FastAPI(title="PLM triage agent", lifespan=life, docs_url=None if cfg().platform.mode == "cloud" else "/docs")
for r in triage_agent.routes(lambda: app.state.rt):
    app.router.routes.append(r)
html = Jinja2Templates(directory=T)


def md(text: str) -> Markup:
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", str(escape(text)))
    t = re.sub(r"\[(\d+)\]", r"<sup>[\1]</sup>", t)
    return Markup("".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in t.split("\n\n")))  # noqa: S704 - escaped on the first line


html.env.filters["md"] = md


@app.middleware("http")
async def measure(req: Request, nxt):
    t, code = time.perf_counter(), 500
    try:
        if FAULT and req.url.path == "/api/runs" and random.random() < FAULT:
            return JSONResponse({"detail": "injected fault"}, 500)
        res = await nxt(req)
        code = res.status_code
        return res
    finally:
        route = getattr(req.scope.get("route"), "path", "other")
        route = "/api/runs" if req.url.path == "/api/runs" else route
        tel.REQS.labels(tel.RELEASE, route, str(code)).inc()
        tel.HTTP_S.labels(tel.RELEASE, route).observe(time.perf_counter() - t)


@app.exception_handler(NotAllowed)
async def _na(_, e):
    return JSONResponse({"detail": str(e)}, 403)


@app.exception_handler(Conflict)
async def _co(_, e):
    return JSONResponse({"detail": str(e)}, 409)


@app.exception_handler(identity.NotSignedIn)
async def _ns(_, e):
    return JSONResponse({"detail": str(e)}, 401)


def me(req: Request) -> dict:
    return identity.person(req.headers, req.cookies)


def from_page(req: Request):
    """Form posts must come from our own page: browsers don't let other sites add this header."""
    if req.headers.get("hx-request") != "true":
        raise HTTPException(403, "use the page")


class Ask(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    log: str = Field("", max_length=1_000_000)
    thread_id: str | None = None


class Reply(BaseModel):
    approved: bool | None = None
    text: str = Field("", max_length=1000)


class Fork(BaseModel):
    checkpoint_id: str
    values: dict = {}


# ---- JSON API ----------------------------------------------------------
@app.post("/api/runs")
async def ask(b: Ask, u=Depends(me)):
    return await app.state.rt.ask(u, b.query, b.log, b.thread_id)


@app.get("/api/threads/{tid}")
async def show(tid: str, u=Depends(me)):
    await app.state.rt._thread(tid, u)
    return await app.state.rt.view(tid)


@app.post("/api/threads/{tid}/resume")
async def resume(tid: str, b: Reply, u=Depends(me)):
    return await app.state.rt.resume(u, tid, b.model_dump())


@app.get("/api/threads/{tid}/history")
async def history(tid: str, u=Depends(me)):
    return await app.state.rt.history(u, tid)


@app.post("/api/threads/{tid}/replay")
async def replay(tid: str, b: Fork, u=Depends(me)):
    return await app.state.rt.replay(u, tid, b.checkpoint_id)


@app.post("/api/threads/{tid}/fork")
async def fork(tid: str, b: Fork, u=Depends(me)):
    return await app.state.rt.fork(u, tid, b.checkpoint_id, b.values)


@app.get("/api/release")
async def release():
    m = manifest()
    return {"release": tel.RELEASE, "config_version": m["config_version"], "running_config": cfg().version(), "topology": app.state.rt.topology, "indexes": m["indexes"]}


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    db.rows("SELECT 1")
    return {"ok": True, "release": tel.RELEASE}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---- screen ------------------------------------------------------------
def waiting(u: dict) -> list[dict]:
    if u["role"] != "support_lead":
        return []
    return db.rows("SELECT id, owner, channel FROM threads WHERE tenant=%s AND owner<>%s ORDER BY created_at DESC LIMIT 20", (u["tenant"], u["id"]))


@app.get("/", response_class=HTMLResponse)
async def home(req: Request, u=Depends(me)):
    q = []
    for t in waiting(u):
        v = await app.state.rt.view(t["id"])
        if v["waiting_for"] and v["waiting_for"]["type"] == "approval":
            q.append({**t, "title": v["waiting_for"]["draft"]["title"]})
    return html.TemplateResponse(req, "index.html", {"u": u, "users": identity.DEMO if cfg().platform.mode != "cloud" else {}, "queue": q, "release": tel.RELEASE})


@app.get("/static/htmx.min.js")
async def htmx():
    return FileResponse(T / "htmx.min.js", media_type="text/javascript")


async def card(req: Request, u: dict, v: dict):
    return html.TemplateResponse(req, "result.html", {"v": v, "u": u, "steps": await app.state.rt.history(u, v["thread_id"])})


async def guarded(req, u, work):
    try:
        return await card(req, u, await work)
    except (NotAllowed, Conflict) as e:
        return HTMLResponse(f'<p class="err" role="alert">{escape(str(e))}</p>')


@app.post("/ui/user", dependencies=[Depends(from_page)])
async def set_user(user: str = Form()):
    r = Response(headers={"HX-Refresh": "true"})
    if user in identity.DEMO:
        r.set_cookie("user", user, httponly=True, samesite="strict")
    return r


@app.post("/ui/ask", dependencies=[Depends(from_page)])
async def ui_ask(req: Request, query: str = Form(max_length=4000), log: str = Form(""), u=Depends(me)):
    return await guarded(req, u, app.state.rt.ask(u, query, log))


@app.get("/ui/threads/{tid}")
async def ui_show(req: Request, tid: str, u=Depends(me)):
    await app.state.rt._thread(tid, u)
    return await card(req, u, await app.state.rt.view(tid))


@app.post("/ui/threads/{tid}/resume", dependencies=[Depends(from_page)])
async def ui_resume(req: Request, tid: str, approved: str = Form(""), text: str = Form(""), u=Depends(me)):
    return await guarded(req, u, app.state.rt.resume(u, tid, {"approved": approved == "yes", "text": text}))


@app.post("/ui/threads/{tid}/fork", dependencies=[Depends(from_page)])
async def ui_fork(req: Request, tid: str, checkpoint_id: str = Form(), release: str = Form(""), u=Depends(me)):
    rt = app.state.rt
    return await guarded(req, u, rt.fork(u, tid, checkpoint_id, {"release": release}) if release else rt.replay(u, tid, checkpoint_id))
