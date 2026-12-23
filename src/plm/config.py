"""Loads and validates everything in config/. Bad config fails here, in CI, not in production."""
from __future__ import annotations

import hashlib
import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(os.getenv("PLM_ROOT", Path(__file__).resolve().parents[2]))
SCHEMA_VERSION = 1  # bump when the index fields change


class M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Backends(M):
    llm: Literal["rules", "bedrock"]
    search: Literal["postgres", "opensearch"]
    graph: Literal["postgres", "gremlin"]
    ontology: Literal["embedded", "ontop"]


class Platform(M):
    cloud: Literal["aws"]
    mode: Literal["offline", "local", "cloud"]
    engine: Literal["python"]
    region: str
    lake_uri: str
    raw_uri: str
    database_url: str
    backends: dict[str, Backends]

    @property
    def active(self) -> Backends:
        b = self.backends[self.mode].model_copy()
        for k in ("llm", "search", "graph", "ontology"):
            if v := os.getenv(f"PLM_{k.upper()}"):
                setattr(b, k, v)
        return Backends(**b.model_dump())


class Chunking(M):
    max_words: int = Field(ge=50, le=1500)
    task: Literal["keep_steps", "split"] = "keep_steps"
    table: Literal["keep_whole", "split"] = "keep_whole"


class Family(M):
    index: str = Field(pattern=r"^[a-z0-9-]+$")
    chunking: Chunking
    groups: list[str] = Field(min_length=1)


class Product(M):
    id: str = Field(pattern=r"^[a-z0-9-]+$")
    name: str
    family: str
    releases: list[str] = Field(min_length=1)
    languages: list[str] = ["en"]
    enabled: bool = True


class Route(M):
    also_search: dict[str, float] = {}


class BookFilter(M):
    include_books: list[str] = []
    exclude_books: list[str] = []


class Cube(M):
    dimensions: list[str]
    top_k: int
    rrf_k: int
    min_hits: int
    roll_up: list[Literal["release", "product", "doc_type"]]
    slices: dict[str, list[str]]
    routing: dict[str, Route]
    filters: dict[str, BookFilter] = {}


class SilverQ(M):
    max_quarantine_pct: float
    required: list[str]


class GoldQ(M):
    min_chunks_per_product: int
    max_chunk_words: int
    min_recall_at_5: float


class Quality(M):
    silver: SilverQ
    gold: GoldQ


class NodePolicy(M):
    tools: list[str]
    max_calls: int


class Approval(M):
    approver_roles: list[str]
    humans_only: bool = True
    allow_self_approval: bool = False


class ToolPolicy(M):
    nodes: dict[str, NodePolicy]
    roles: dict[str, list[str]]
    approvals: dict[str, Approval]
    token_ttl_seconds: int


class Canary(M):
    steps: list[int]
    requests_per_step: int


class Rollback(M):
    error_rate_gt: float
    p95_ms_gt: float
    min_requests: int


class Release(M):
    eval_gate: dict[str, float]
    eval_worst_case: float
    canary: Canary
    rollback_if: Rollback
    keep_index_versions: int


class Check(M):
    ask: str
    must_contain: list[str] = Field(min_length=1)


class BuilderAgent(M):
    description: str
    instructions: str = Field(min_length=20)
    model: str = "main"
    tools: list[str] = Field(min_length=1)
    tenant: str
    groups: list[str] = Field(min_length=1)
    max_iterations: int = Field(8, ge=1, le=25)
    max_tokens: int = Field(1500, ge=100, le=8000)
    timeout_seconds: int = Field(90, ge=10, le=600)
    checks: list[Check] = Field(min_length=1)


class Config(M):
    platform: Platform
    families: dict[str, Family]
    products: list[Product]
    cube: Cube
    quality: Quality
    models: dict[str, dict[str, dict]]
    tool_policy: ToolPolicy
    release: Release
    agents: dict[str, BuilderAgent] = {}

    @model_validator(mode="after")
    def cross_check(self):
        errs = []
        ids = [p.id for p in self.products]
        errs += [f"duplicate product '{i}'" for i in sorted({i for i in ids if ids.count(i) > 1})]
        errs += [f"product '{p.id}': unknown family '{p.family}'" for p in self.products if p.family not in self.families]
        names = [f.index for f in self.families.values()]
        errs += [f"index '{n}' used by two families" for n in sorted({n for n in names if names.count(n) > 1})]
        for fam, r in self.cube.routing.items():
            for x in (fam, *r.also_search):
                if x not in self.families:
                    errs.append(f"cube routing: unknown family '{x}'")
        errs += [f"cube filters: unknown family '{f}'" for f in self.cube.filters if f not in self.families]
        known = {t for n in self.tool_policy.nodes.values() for t in n.tools}
        for role, tools in self.tool_policy.roles.items():
            errs += [f"role '{role}': unknown tool '{t}'" for t in tools if t not in known]
        for tool, a in self.tool_policy.approvals.items():
            if tool not in known:
                errs.append(f"approval for unknown tool '{tool}'")
            errs += [f"approval '{tool}': unknown role '{r}'" for r in a.approver_roles if r not in self.tool_policy.roles]
        if self.release.canary.steps[-1:] != [100]:
            errs.append("canary steps must end at 100")
        for name in ("rules", "bedrock"):
            if "embedding" not in self.models.get(name, {}):
                errs.append(f"models.{name}.embedding is missing")
        groups = {g for f in self.families.values() for g in f.groups}
        for name, a in self.agents.items():
            if name == "triage" or not re.fullmatch(r"[a-z][a-z0-9_]{0,29}", name):
                errs.append(f"agent '{name}': use a-z, 0-9 and _ (30 at most), and not triage")
            errs += [f"agent '{name}': tool '{t}' is not allowed for builder agents" for t in a.tools
                     if t not in self.tool_policy.nodes["builder_agent"].tools or t in self.tool_policy.approvals]
            errs += [f"agent '{name}': unknown group '{g}'" for g in a.groups if g not in groups]
            if a.model not in self.models["bedrock"] or a.model == "embedding":
                errs.append(f"agent '{name}': unknown model '{a.model}'")
        if errs:
            raise ValueError("; ".join(errs))
        return self

    # ---- lookups -------------------------------------------------------
    @property
    def embedding(self) -> dict:
        return self.models[self.platform.active.llm]["embedding"]

    def product(self, pid: str) -> Product | None:
        return next((p for p in self.products if p.id == pid), None)

    def enabled(self) -> list[Product]:
        return [p for p in self.products if p.enabled]

    def version(self) -> str:
        """Recorded in every release, so a rollback restores config too."""
        d = self.model_dump(exclude={"platform"})
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:12]

    def index_version(self, family: str) -> str:
        """Only things that change stored vectors or fields are in here. Routing and policy are not."""
        d = [SCHEMA_VERSION, self.families[family].chunking.model_dump(), self.embedding]
        return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:8]


def load(root: Path | None = None) -> Config:
    base = (root or ROOT) / "config"
    data = {n: yaml.safe_load((base / f"{n}.yaml").read_text(encoding="utf-8"))
            for n in ("platform", "families", "products", "cube", "quality", "models", "tool_policy", "release", "agents")}
    p = data["platform"]
    for key, env in {"cloud": "PLM_CLOUD", "mode": "PLM_MODE", "region": "AWS_REGION", "lake_uri": "LAKE_URI",
                     "raw_uri": "RAW_URI", "database_url": "DATABASE_URL"}.items():
        p[key] = os.getenv(env, p[key])
    return Config(**data)


@lru_cache
def cfg() -> Config:
    return load()


if __name__ == "__main__":
    c = load()
    print(f"config OK  version={c.version()}  families={len(c.families)}  products={len(c.enabled())}")
