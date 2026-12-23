"""Long-term memory in LangGraph's PostgreSQL store, searched by meaning (pgvector).

semantic: facts a person stated, e.g. "nx-integration runs release 2312". Never taken from logs or documents.
episodic: cases this tenant already solved: error, product, what fixed it.
Both are kept per tenant.
"""
from __future__ import annotations

import datetime as dt

from langgraph.store.base import BaseStore

from .config import cfg
from .llm import embed


def index_config() -> dict:
    return {"dims": cfg().embedding["dim"], "embed": lambda texts: [list(embed(t)) for t in texts], "fields": ["text"]}


async def recall(store: BaseStore, tenant: str, query: str) -> dict:
    sem = await store.asearch((tenant, "semantic"), query=query, limit=5)
    epi = await store.asearch((tenant, "episodic"), query=query, limit=3)
    return {"semantic": [i.value for i in sem], "episodic": [{**i.value, "score": round(i.score or 0, 3)} for i in epi]}


async def learn_release(store: BaseStore, tenant: str, product: str, release: str, who: str):
    await store.aput((tenant, "semantic"), f"release:{product}", {"kind": "release", "product": product, "release": release, "stated_by": who,
                                                                  "text": f"{product} runs release {release}", "at": dt.datetime.now(dt.UTC).isoformat()})


async def learn_case(store: BaseStore, tenant: str, case: dict):
    await store.aput((tenant, "episodic"), f"case:{case['error_code']}:{case['thread_id']}", {**case, "at": dt.datetime.now(dt.UTC).isoformat()})
