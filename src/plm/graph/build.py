"""The LangGraph workflow.

guard -> recall -> classify -> (clarify?) -> plan -> agents in parallel, wave by wave -> validate -> ... -> synthesize -> judge -> finish -> remember
"""
from __future__ import annotations

import functools
import hashlib
import json
import operator
import re
from typing import Annotated, Any, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphBubbleUp
from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore
from langgraph.types import Send, interrupt

from .. import memory
from .. import telemetry as tel
from ..config import cfg
from ..gateway import Gateway
from ..llm import llm
from ..policy import PolicyDenied, draft_hash
from ..release.index_manager import manifest
from ..stores.search import error_codes

MAX_ATTEMPTS = 2
AGENT = {"diagnose": "log_agent", "fix": "docs_agent", "impact": "graph_agent", "sites": "ontology_agent", "ticket": "ticket_agent"}


def merge(a: dict | None, b: dict | None) -> dict:
    return {} if b is None else {**(a or {}), **b}  # None clears the channel at the start of a new question


def add_counts(a: dict | None, b: dict | None) -> dict:
    return {} if b is None else {**(a or {}), **{k: (a or {}).get(k, 0) + v for k, v in b.items()}}


class State(TypedDict, total=False):
    query: str
    log: str
    user: dict
    product: str | None
    release: str | None
    release_source: str
    codes: list[str]
    memories: dict
    intents: list[str]
    clarified: int
    tasks: dict[str, dict]
    results: Annotated[dict, merge]
    attempts: Annotated[dict, add_counts]
    evidence: list[dict]
    answer: str
    judge: dict
    drafts: int
    status: str
    trail: Annotated[list[str], operator.add]


# ---- safety ------------------------------------------------------------
INJECTION = re.compile(r"ignore (all |any |the )?(previous|prior|above) (instructions|rules)|disregard .{0,20}(instructions|rules)|you are now|system prompt|"
                       r"reveal .{0,20}(secret|password|key|prompt)|bypass .{0,20}(approval|policy)", re.I)
SECRET = [(re.compile(r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|token)\s*[=:]\s*\S+"), r"\1=[removed]"), (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[removed]"),
          (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b"), "[email removed]"), (re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+"), "[removed]")]


def redact(t: str) -> str:
    for p, r in SECRET:
        t = p.sub(r, t)
    return t


def find_product(text: str) -> str | None:
    t = re.sub(r"[^a-z0-9]+", " ", text.lower())
    best = [p for p in cfg().enabled() if re.search(rf"\b{re.escape(p.name.lower())}\b", t) or p.id.replace("-", " ") in t]
    return max(best, key=lambda p: len(p.name)).id if best else None


def find_release(text: str) -> str | None:
    known = {r for p in cfg().products for r in p.releases}
    return next((m for m in re.findall(r"\b\d{4}\b", text) if m in known), None)


# ---- nodes -------------------------------------------------------------
async def guard(s: State, config: RunnableConfig):
    reset = {"results": None, "attempts": None, "evidence": [], "answer": "", "judge": {}, "drafts": 0, "clarified": 0, "tasks": {}, "intents": [], "codes": [],
             "product": None, "release": None, "release_source": ""}
    q = redact(s["query"])[:4000]
    if INJECTION.search(q):
        return {**reset, "query": q, "log": "", "status": "blocked", "answer": "I can't help with that request. Ask about a product, an error or a log."}
    # logs are data from outside: suspicious lines are dropped, the rest is only searched for error codes
    lines = [ln for ln in redact(s.get("log") or "")[:200_000].splitlines() if not INJECTION.search(ln)]
    log = "\n".join(lines)
    return {**reset, "query": q, "log": log, "codes": error_codes(q + "\n" + log), "status": "running"}


async def recall(s: State, config: RunnableConfig, *, store: BaseStore):
    return {"memories": await memory.recall(store, s["user"]["tenant"], f"{s['query']} {' '.join(s['codes'])}")}


async def classify(s: State, config: RunnableConfig):
    import asyncio
    intents = await asyncio.to_thread(llm().classify, s["query"], s["log"])
    product, rel = find_product(s["query"]), find_release(s["query"])
    src = "question" if rel else ""
    if not rel and product:  # fall back to what this customer told us before
        rel = next((m["release"] for m in s["memories"]["semantic"] if m["product"] == product), None)
        src = "memory" if rel else ""
    unclear = not intents or not (product or s["codes"])
    return {"intents": intents, "product": product, "release": rel, "release_source": src, "status": "unclear" if unclear else "running"}


async def clarify(s: State, config: RunnableConfig):
    if s["clarified"] >= 2:
        return {"status": "needs_review", "answer": "I still can't tell which product or error this is about. A support engineer should look at it."}
    need = "Which product or error code is this about?" if s["intents"] else "What would you like to know? For example: the fix, what is affected, or which sites run it."
    reply = interrupt({"type": "clarification", "question": need})
    text = redact(str(reply.get("text", "")))[:1000]
    if INJECTION.search(text):
        text = ""
    q = f"{s['query']}\n{text}"
    return {"query": q, "codes": error_codes(q + "\n" + s["log"]), "clarified": s["clarified"] + 1, "status": "running"}


async def plan(s: State, config: RunnableConfig):
    want = [i for i in AGENT if i in s["intents"]]
    if s["codes"] and "diagnose" not in want:
        want.insert(0, "diagnose")  # the others need to know which component is behind the code
    if not s["codes"] and "diagnose" in want:
        want.remove("diagnose")
        want = want if "fix" in want else ["fix", *want]
    first = [i for i in want if i == "diagnose"]
    tasks = {}
    for i in want:
        deps = [] if i == "diagnose" else first if i != "ticket" else [x for x in want if x != "ticket"]
        tasks[i] = {"id": i, "agent": AGENT[i], "needs": deps}
    return {"tasks": tasks}


def done(s: State, t: str) -> bool:
    r = (s.get("results") or {}).get(t)
    return bool(r) and (r["status"] != "error" or s["attempts"].get(t, 0) >= MAX_ATTEMPTS)


def dispatch(s: State):
    """Starts every task whose inputs are ready. Tasks of one wave run in parallel; a failed task is retried here."""
    ready = [t for t in s["tasks"].values() if not done(s, t["id"]) and all(done(s, d) for d in t["needs"])]
    keep = ("query", "log", "user", "product", "release", "codes", "results", "memories")
    return [Send(t["agent"], {**{k: s.get(k) for k in keep}, "task": t["id"]}) for t in ready] or "synthesize"


def agent(fn):
    """Common part of all agents: tool gateway, error capture, attempt counting."""
    async def run(s: dict, config: RunnableConfig):
        thread = config["configurable"]["thread_id"]
        gw = Gateway(fn.__name__, s["user"], thread, manifest()["indexes"])
        try:
            r = {"status": "ok", **await fn(s, gw, thread)}
        except GraphBubbleUp:
            raise  # a pause for approval is not an error
        except PolicyDenied as e:
            r = {"status": "denied", "reason": str(e)}
        except Exception as e:  # noqa: BLE001 - reported to the user and counted
            tel.NODE_ERR.labels(tel.RELEASE, fn.__name__).inc()
            r = {"status": "error", "reason": f"{type(e).__name__}: {e}"[:300]}
        return {"results": {s["task"]: r}, "attempts": {s["task"]: 1}, "trail": [f"{fn.__name__}:{r['status']}"]}
    run.__name__ = fn.__name__  # not functools.wraps: LangGraph reads the signature to decide what to pass in
    return run


@agent
async def log_agent(s: dict, gw: Gateway, thread: str) -> dict:
    found = [x for x in [await gw.call("lookup_error", code=c) for c in s["codes"][:2]] if x]
    if not found:
        return {"status": "empty", "reason": f"No record of {', '.join(s['codes'][:2])}."}
    e = next((f for f in found if f["product"] == s["product"]), found[0])
    line = next((ln.strip()[:200] for ln in s["log"].splitlines() if error_codes(ln)), "")
    code = next(c for c in s["codes"] if e["title"].endswith(c))
    return {"code": code, **e, "log_line": line, "text": f"{code} is raised by the {e['component']} of {cfg().product(e['product']).name}."}


def subject(s: dict) -> tuple[str | None, str | None]:
    d = (s["results"] or {}).get("diagnose") or {}
    return s["product"] or d.get("product"), d.get("code") or next(iter(s["codes"]), None)


@agent
async def docs_agent(s: dict, gw: Gateway, thread: str) -> dict:
    product, code = subject(s)
    r = await gw.call("search_docs", query=f"{s['query'][:500]} {code or ''}", product=product or "", release=s["release"] or "", question_type="fix" if code else "how_to")
    hits = [h for h in r["hits"] if not code or h["error_code"] == code] or r["hits"][:2]
    if not hits:
        return {"status": "empty", "reason": "Nothing in the documents you can see.", "path": r["path"]}
    top = hits[: 1 if code else 2]
    return {"path": r["path"], "searched": r["searched"], "hits": [{k: h[k] for k in ("chunk_id", "title", "source", "text", "family", "doc_type", "releases")} for h in top]}


@agent
async def graph_agent(s: dict, gw: Gateway, thread: str) -> dict:
    d = (s["results"] or {}).get("diagnose") or {}
    if not d.get("component_id"):
        return {"status": "empty", "reason": "The failing component is not known, so the impact can't be worked out."}
    rows = await gw.call("impact_of", component_id=d["component_id"], depth=3)
    prods: dict[str, list[str]] = {}
    for r in rows:
        prods.setdefault(r["product"], []).append(r["component"])
    return {"rows": rows, "text": f"The {d['component']} of {cfg().product(d['product']).name} is used by:\n" + "\n".join(f"- {p}: {', '.join(c)}" for p, c in prods.items())
            if rows else "Nothing else depends on this component."}


@agent
async def ontology_agent(s: dict, gw: Gateway, thread: str) -> dict:
    product, _ = subject(s)
    if not product:
        return {"status": "empty", "reason": "The product is not known."}
    rows = await gw.call("run_named_query", name="sites_running", product=product, release=s["release"] or "")
    name = cfg().product(product).name + (f" {s['release']}" if s["release"] else "")
    return {"rows": rows, "text": (f"Sites running {name}:\n" + "\n".join(f"- {r['site']}, {r['country']} (release {r['release']})" for r in rows)) if rows else f"No site runs {name}."}


@agent
async def ticket_agent(s: dict, gw: Gateway, thread: str) -> dict:
    product, code = subject(s)
    res = s["results"] or {}
    title = f"{cfg().product(product).name if product else 'PLM'}: {code or 'support request'}"
    body = "\n\n".join([f"Question: {s['query']}", *(r["text"] for r in res.values() if r.get("text")), *(f"{h['title']}\n{h['text']}" for h in (res.get("fix") or {}).get("hits", []))])
    draft = await gw.call("draft_ticket", product=product or "", error_code=code or "", title=title, body=body)
    ok = interrupt({"type": "approval", "tool": "create_ticket", "draft": {k: draft[k] for k in ("product", "error_code", "title", "body")}})
    if not ok.get("approved"):
        return {"status": "rejected", "reason": f"{ok.get('by', 'The approver')} did not approve the ticket.", "text": "No ticket was created."}
    approval = {"by": ok["by"], "role": ok["role"], "type": ok["type"], "draft_hash": draft_hash(draft)}
    from ..servers.ticket_agent import send
    tok = await gw.token("create_ticket", approval, draft)
    # same thread + product + error = same key, so replaying history or retrying never makes a second ticket
    t = await send({k: draft[k] for k in ("product", "error_code", "title", "body")}, f"{product}|{code}", tok)
    return {"ticket_id": t["id"], "text": f"Ticket {t['id']} was created: {t['title']}. Approved by {t['approved_by']}."}


async def validate(s: State, config: RunnableConfig):
    return {}  # joins a wave of parallel agents; dispatch() decides what comes next


async def synthesize(s: State, config: RunnableConfig):
    import asyncio
    ev, notes, res = [], [], s["results"]

    def add(heading, text, source):
        ev.append({"n": len(ev) + 1, "heading": heading, "text": text, "source": source})

    label = {"diagnose": "What it is", "impact": "What else is affected", "sites": "Where it runs", "ticket": "Support ticket"}
    for t in s["tasks"]:
        r = res[t]
        if r["status"] in ("ok", "rejected"):
            for h in r.get("hits", []):
                add(h["title"], h["text"], h["source"])
            if r.get("text"):
                add(label.get(t, t), r["text"], AGENT[t])
        else:
            notes.append(f"- {t}: {r['reason']}")
    d = res.get("diagnose") or {}
    past = [m for m in s["memories"]["episodic"] if d.get("code") and m["error_code"] == d["code"]]
    if past:
        add("Seen before", f"{past[0]['error_code']} was handled before in {past[0]['product']}. It was fixed with: {past[0]['fix']}.", "episodic memory")
    if not ev:
        return {"evidence": [], "answer": "I found nothing I can answer with.\n" + "\n".join(notes), "drafts": s["drafts"] + 1, "status": "needs_review"}
    answer = await asyncio.to_thread(llm().write, s["query"], ev, "; ".join((s["judge"] or {}).get("unsupported", [])))
    if s["release_source"] == "memory":
        notes.append(f"- I assumed release {s['release']}, because you told me that earlier.")
    if notes:
        answer += "\n\nPlease note:\n" + "\n".join(notes)
    return {"evidence": ev, "answer": answer, "drafts": s["drafts"] + 1, "status": "running"}


async def judge(s: State, config: RunnableConfig):
    import asyncio
    j = await asyncio.to_thread(llm().judge, s["query"], s["answer"].split("\n\nPlease note:")[0], s["evidence"])
    tel.GROUND.labels(tel.RELEASE).observe(j["score"])
    return {"judge": j}


async def finish(s: State, config: RunnableConfig):
    valid = {e["n"] for e in s["evidence"]}
    ans = re.sub(r"\[(\d+)\]", lambda m: m[0] if int(m[1]) in valid else "", redact(s["answer"]))
    weak = s["judge"].get("score", 0) < 0.7
    st = "needs_review" if weak else "answered"
    if weak:
        ans = "**This answer is not well supported by the sources. Have a support engineer check it.**\n\n" + ans
    return {"answer": ans, "status": st}


async def remember(s: State, config: RunnableConfig, *, store: BaseStore):
    if s["status"] == "answered":
        tenant, d, fix = s["user"]["tenant"], s["results"].get("diagnose") or {}, s["results"].get("fix") or {}
        product = s["product"] or d.get("product")
        if s["release_source"] == "question" and product:
            await memory.learn_release(store, tenant, product, s["release"], s["user"]["id"])
        if d.get("code") and fix.get("hits"):
            await memory.learn_case(store, tenant, {"error_code": d["code"], "product": cfg().product(d["product"]).name, "fix": fix["hits"][0]["title"],
                                                    "thread_id": config["configurable"]["thread_id"], "text": f"{d['code']} {d['product']} {s['query'][:300]}"})
    tel.RUNS.labels(tel.RELEASE, s["status"]).inc()
    return {"trail": [f"status:{s['status']}"]}


# ---- edges -------------------------------------------------------------
def after_guard(s: State):
    return "remember" if s["status"] == "blocked" else "recall"


def after_classify(s: State):
    return "clarify" if s["status"] == "unclear" else "plan"


def after_clarify(s: State):
    return "remember" if s["status"] == "needs_review" else "classify"


def after_synthesize(s: State):
    return "remember" if s["status"] == "needs_review" else "judge"


def after_judge(s: State):
    return "synthesize" if s["judge"]["score"] < 0.7 and s["drafts"] < 2 else "finish"


def traced(name: str, fn):
    @functools.wraps(fn)
    async def run(s: Any, config: RunnableConfig, **kw):
        with tel.node(name, config["configurable"]["thread_id"]):
            return await fn(s, config, **kw)
    return run


def builder() -> StateGraph:
    g = StateGraph(State)
    for f in (guard, recall, classify, clarify, plan, log_agent, docs_agent, graph_agent, ontology_agent, ticket_agent, validate, synthesize, judge, finish, remember):
        g.add_node(f.__name__, traced(f.__name__, f))
    g.add_edge(START, "guard")
    g.add_conditional_edges("guard", after_guard, ["recall", "remember"])
    g.add_edge("recall", "classify")
    g.add_conditional_edges("classify", after_classify, ["clarify", "plan"])
    g.add_conditional_edges("clarify", after_clarify, ["classify", "remember"])
    agents = list(AGENT.values())
    g.add_conditional_edges("plan", dispatch, [*agents, "synthesize"])
    for a in agents:
        g.add_edge(a, "validate")
    g.add_conditional_edges("validate", dispatch, [*agents, "synthesize"])
    g.add_conditional_edges("synthesize", after_synthesize, ["judge", "remember"])
    g.add_conditional_edges("judge", after_judge, ["synthesize", "finish"])
    g.add_edge("finish", "remember")
    g.add_edge("remember", END)
    return g


def topology() -> str:
    """Hash of nodes and edges. A paused thread can only resume on a release with the same shape."""
    g = builder().compile().get_graph()
    d = [sorted(g.nodes), sorted((e.source, e.target) for e in g.edges)]
    return hashlib.sha256(json.dumps(d).encode()).hexdigest()[:12]
