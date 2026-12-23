"""Saved SPARQL queries over the PostgreSQL tables.

ontop:    sends the query to a real Ontop server (virtual graph, no copy of the data).
embedded: reads the SAME .obda mapping file, runs its SQL, and answers the SAME query with rdflib. For tests and demos only.
"""
from __future__ import annotations

import os
import re

import httpx
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import RDF

from ..config import ROOT, cfg
from ..db import rows

DIR = ROOT / "ontology"
QUERIES = {"sites_running": ["tenant", "product", "release"], "product_releases": ["product"]}  # query name -> allowed parameters


def render(name: str, params: dict) -> str:
    if name not in QUERIES:
        raise ValueError(f"unknown query '{name}'")
    sparql = (DIR / "queries" / f"{name}.rq").read_text(encoding="utf-8")
    for p in QUERIES[name]:
        v = params.get(p) or ""
        if not re.fullmatch(r"[A-Za-z0-9 ._-]{0,60}", v):  # values are checked, so a query can't be changed from outside
            raise ValueError(f"bad value for '{p}'")
        sparql = sparql.replace(f"$${p}$$", v)
    return sparql


def parse_obda(text: str) -> tuple[dict, list[dict]]:
    prefixes = dict(re.findall(r"^([\w-]*):\s+(\S+)\s*$", text.split("[MappingDeclaration]")[0].split("[PrefixDeclaration]")[1], re.M))
    maps = [{"id": i.strip(), "target": t.strip(), "source": " ".join(s.split())}
            for i, t, s in re.findall(r"mappingId\s+(.+?)\n\s*target\s+(.+?)\n\s*source\s+(.+?)(?=\n\s*\n|\n\]\])", text, re.S)]
    return prefixes, maps


def materialise() -> Graph:
    prefixes, maps = parse_obda((DIR / "plm.obda").read_text(encoding="utf-8"))
    g = Graph()

    def term(tok: str, row: dict):
        if tok == "a":
            return RDF.type
        if m := re.fullmatch(r"\{(\w+)\}(?:\^\^xsd:string)?", tok):
            return Literal(str(row[m[1]]))
        pre, _, local = tok.strip("<>").partition(":")
        local = re.sub(r"\{(\w+)\}", lambda m: str(row[m[1]]).replace(" ", "%20"), local)
        return URIRef(prefixes[pre] + local)

    for m in maps:
        for row in rows(m["source"]):
            subj = None
            for part in re.split(r"\s+;\s+|\s+\.\s*$", m["target"]):
                t = part.split()
                if not t:
                    continue
                if subj is None:
                    subj, t = term(t[0], row), t[1:]
                g.add((subj, term(t[0], row), term(t[1], row)))
    return g


def run_named(name: str, params: dict) -> list[dict]:
    q = render(name, params)
    if cfg().platform.active.ontology == "ontop":
        r = httpx.post(os.environ["ONTOP_URL"], content=q, timeout=20, headers={"content-type": "application/sparql-query", "accept": "application/sparql-results+json"})
        r.raise_for_status()
        return [{k: v["value"] for k, v in b.items()} for b in r.json()["results"]["bindings"]]
    return [{str(k): str(v) for k, v in b.asdict().items()} for b in materialise().query(q)]


