"""Runs the graph with the PostgreSQL checkpointer: start, resume, history, replay and fork."""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres.aio import AsyncPostgresStore
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from . import db, memory
from . import telemetry as tel
from .config import cfg
from .graph.build import builder, topology

FORKABLE = {"release", "query"}  # the only state a person may change when branching from an old checkpoint


class NotAllowed(Exception):
    pass


class Conflict(Exception):
    pass


class Runtime:
    def __init__(self, graph, store):
        self.graph, self.store, self.topology = graph, store, topology()

    # ---- threads and access ----
    async def _thread(self, tid: str, user: dict, resume: bool = False) -> dict:
        r = db.rows("SELECT * FROM threads WHERE id=%s", (tid,))
        lead = user["role"] == "support_lead"
        if not r or r[0]["tenant"] != user["tenant"] or (r[0]["owner"] != user["id"] and not lead):
            raise NotAllowed("thread not found")  # same message for 'missing' and 'not yours'
        if resume and r[0]["topology"] != self.topology:
            raise Conflict("this thread was paused by a release with a different graph. Start it again.")
        return r[0]

    @staticmethod
    def cfg(tid: str, checkpoint: str | None = None) -> dict:
        c = {"thread_id": tid, "checkpoint_ns": ""}
        return {"configurable": {**c, **({"checkpoint_id": checkpoint} if checkpoint else {})}, "recursion_limit": 60}

    async def _run(self, inp, config) -> dict:
        await self.graph.ainvoke(inp, config, durability="sync")  # every step is on disk before the next one starts
        return await self.view(config["configurable"]["thread_id"])

    async def view(self, tid: str) -> dict:
        s = await self.graph.aget_state(self.cfg(tid))
        v = s.values
        wait = [i.value for t in s.tasks for i in t.interrupts]
        tools = db.rows("SELECT tool, decision FROM audit WHERE thread_id=%s ORDER BY id", (tid,))
        return {"thread_id": tid, "tools": [t["tool"] for t in tools if t["decision"] == "allowed"], "denied": [t["tool"] for t in tools if t["decision"] == "denied"],
                "status": "waiting" if wait else v.get("status"), "waiting_for": wait[0] if wait else None, "answer": "" if wait else v.get("answer", ""),
                "intents": v.get("intents", []), "product": v.get("product"), "release": v.get("release"), "trail": v.get("trail", []),
                "evidence": [{k: e[k] for k in ("n", "heading", "source")} for e in v.get("evidence", [])], "judge": v.get("judge", {}),
                "results": v.get("results", {}), "app_release": tel.RELEASE, "checkpoint_id": s.config["configurable"].get("checkpoint_id")}

    # ---- actions ----
    async def ask(self, user: dict, query: str, log: str = "", thread: str | None = None, channel: str = "api") -> dict:
        if thread:
            await self._thread(thread, user)
            if (await self.graph.aget_state(self.cfg(thread))).next:
                raise Conflict("this thread is waiting for a reply or approval")
        else:
            thread = str(uuid.uuid4())
            db.rows("INSERT INTO threads (id,tenant,owner,channel,topology,release) VALUES (%s,%s,%s,%s,%s,%s)", (thread, user["tenant"], user["id"], channel, self.topology, tel.RELEASE))
        return await self._run({"query": query, "log": log, "user": user}, self.cfg(thread))

    async def resume(self, user: dict, tid: str, reply: dict) -> dict:
        await self._thread(tid, user, resume=True)
        cur = await self.view(tid)
        w = cur["waiting_for"]
        if not w:
            raise Conflict("this thread is not waiting for anything")
        if w["type"] == "approval":
            if user["type"] != "human":
                raise NotAllowed("only a person can approve this")
            rule = cfg().tool_policy.approvals[w["tool"]]
            owner = (await self.graph.aget_state(self.cfg(tid))).values["user"]["id"]
            if reply.get("approved"):
                if user["role"] not in rule.approver_roles:
                    raise NotAllowed(f"role '{user['role']}' may not approve this")
                if user["id"] == owner and not rule.allow_self_approval:
                    raise NotAllowed("you cannot approve your own request")
            # who approved is taken from the signed-in user, never from the request body
            payload = {"approved": bool(reply.get("approved")), "by": user["id"], "role": user["role"], "type": user["type"]}
        else:
            payload = {"text": str(reply.get("text", ""))}
        return await self._run(Command(resume=payload), self.cfg(tid))

    async def history(self, user: dict, tid: str) -> list[dict]:
        await self._thread(tid, user)
        out = []
        async for s in self.graph.aget_state_history(self.cfg(tid)):
            out.append({"checkpoint_id": s.config["configurable"]["checkpoint_id"], "parent": ((s.parent_config or {}).get("configurable") or {}).get("checkpoint_id"),
                        "step": s.metadata.get("step"), "source": s.metadata.get("source"), "next": list(s.next), "status": s.values.get("status"),
                        "release": s.values.get("release"), "done": sorted((s.values.get("results") or {}).keys()), "at": s.created_at})
        return out

    async def _checkpoint(self, tid: str, cid: str):
        s = await self.graph.aget_state(self.cfg(tid, cid))
        if not s.values or not s.next:
            raise Conflict("that checkpoint can't be continued")
        return s

    async def replay(self, user: dict, tid: str, cid: str) -> dict:
        """Runs again from an old checkpoint. Later steps run for real, and approvals are asked for again."""
        await self._thread(tid, user, resume=True)
        await self._checkpoint(tid, cid)
        return await self._run(None, self.cfg(tid, cid))

    async def fork(self, user: dict, tid: str, cid: str, values: dict) -> dict:
        """Branches from an old checkpoint with changed state. The original history stays as it was."""
        await self._thread(tid, user, resume=True)
        if not values or set(values) - FORKABLE:
            raise Conflict(f"only {sorted(FORKABLE)} can be changed")
        s = await self._checkpoint(tid, cid)
        if s.next != ("plan",):
            raise Conflict("fork from the checkpoint just before 'plan'")
        c = await self.graph.aupdate_state(self.cfg(tid, cid), values, as_node="classify")
        return await self._run(None, {**c, "recursion_limit": 60})


@asynccontextmanager
async def runtime():
    db.migrate()
    url = cfg().platform.database_url
    async with AsyncConnectionPool(url, min_size=1, max_size=10, open=False, kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}) as pool:
        saver, store = AsyncPostgresSaver(pool), AsyncPostgresStore(pool, index=memory.index_config())
        await saver.setup()
        await store.setup()
        yield Runtime(builder().compile(checkpointer=saver, store=store), store)
