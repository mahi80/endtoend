"""The real engines must give the same answers as the PostgreSQL stand-ins. Needs OPENSEARCH_URL, GREMLIN_URL and ONTOP_URL."""
import os

import pytest
from conftest import TMP

from plm.config import cfg
from plm.lake.pipeline import Lake
from plm.stores import graph as g
from plm.stores import ontology as o
from plm.stores import search as s

pytestmark = pytest.mark.live


def need(name):
    return pytest.mark.skipif(not os.getenv(name), reason=f"{name} is not set")


@need("OPENSEARCH_URL")
def test_opensearch(data, monkeypatch):
    lake, os_ = Lake(str(TMP / "lake")), s.OpenSearch()
    chunks = [c for c in lake.read("gold_chunks") if c["family"] in ("nx", "teamcenter", "capital")]
    ix = {}
    for fam in ("nx", "teamcenter", "capital"):
        ix[fam] = f"plm-live-{fam}"
        os_.drop(ix[fam])
        os_.create(ix[fam], cfg().embedding["dim"])
        os_.upsert(ix[fam], [c for c in chunks if c["family"] == fam])
    monkeypatch.setattr(s, "search", lambda: os_)
    r = s.cube_search(ix, "how to fix NX-301", ["plm-support"], "nx-integration", "2312", "fix")
    assert r["hits"][0]["error_code"] == "NX-301"
    assert s.cube_search(ix, "install", ["plm-support"], "capital-core")["hits"] == []
    book = "NX Core User Guide"
    hits = s.cube_search(ix, "install", ["plm-support"], "nx-core", exclude_books=[book])["hits"]
    assert hits and not any(h["book_titles"] == [book] for h in hits)
    one = next(iter(os_.ids(ix["nx"])))
    os_.delete(ix["nx"], [one])
    assert one not in os_.ids(ix["nx"])


@need("GREMLIN_URL")
def test_gremlin(data):
    lake, gr, pg = Lake(str(TMP / "lake")), g.GremlinGraph(), g.PgGraph()
    fam = {n["id"]: n for n in lake.read("gold_nodes") if n["family"] in ("nx", "teamcenter", "polarion", "designcenter")}
    edges = [e for e in lake.read("gold_edges") if e["src"] in fam and e["dst"] in fam]
    gr.load([*fam.values(), {"id": "component:old/Gone", "label": "component", "name": "Gone", "family": "nx"}], edges)
    gr.load(list(fam.values()), edges)  # second load removes what is gone
    assert gr.g.V("component:old/Gone").count().next() == 0
    a, b = gr.error("NX-301"), pg.error("NX-301")
    assert {k: a[k] for k in b} == b and gr.error("NX-999") is None

    def key(rows):
        return sorted((r["product_id"], r["component"], r["hops"]) for r in rows)
    assert key(gr.impact(a["component_id"])) == key(pg.impact(b["component_id"]))


@need("ONTOP_URL")
def test_ontop(data, monkeypatch):
    c = cfg()
    p = {"tenant": "demo", "product": "nx-integration", "release": "2312"}
    embedded = o.run_named("sites_running", p)
    monkeypatch.setitem(c.platform.backends, "offline", c.platform.backends["offline"].model_copy(update={"ontology": "ontop"}))
    assert o.run_named("sites_running", p) == embedded
    assert [r["release"] for r in o.run_named("product_releases", {"product": "nx-core"})] == ["2312", "2406"]
