"""Dependency graph. PostgreSQL stand-in, or Gremlin (Neptune, or TinkerPop Gremlin Server inside Floci)."""
from __future__ import annotations

import os
from functools import lru_cache

from ..config import cfg
from ..db import pool, rows


class PgGraph:
    def load(self, nodes: list[dict], edges: list[dict]):
        with pool().connection() as c, c.transaction(), c.cursor() as cur:
            cur.execute("DELETE FROM graph_nodes")
            cur.execute("DELETE FROM graph_edges")
            cur.executemany("INSERT INTO graph_nodes VALUES (%(id)s,%(label)s,%(name)s,%(family)s)", nodes)
            cur.executemany("INSERT INTO graph_edges VALUES (%(id)s,%(src)s,%(label)s,%(dst)s)", edges)

    def error(self, code: str) -> dict | None:
        r = rows("""SELECT c.id component_id, c.name component, c.family, split_part(replace(c.id,'component:',''),'/',1) product, t.name title
                    FROM graph_edges r JOIN graph_nodes c ON c.id=r.dst JOIN graph_edges d ON d.src=r.src AND d.label='documented_in' JOIN graph_nodes t ON t.id=d.dst
                    WHERE r.src=%s AND r.label='raised_by'""", (f"error:{code}",))
        return r[0] if r else None

    def impact(self, component_id: str, depth: int = 3) -> list[dict]:
        return rows("""WITH RECURSIVE w(id, hops) AS (SELECT src, 1 FROM graph_edges WHERE dst=%(c)s AND label='depends_on'
                         UNION SELECT e.src, w.hops+1 FROM graph_edges e JOIN w ON e.dst=w.id WHERE e.label='depends_on' AND w.hops < %(d)s)
                       SELECT n.name component, p.name product, replace(p.id,'product:','') product_id, min(w.hops) hops FROM w JOIN graph_nodes n ON n.id=w.id
                       JOIN graph_edges h ON h.dst=n.id AND h.label='has_component' JOIN graph_nodes p ON p.id=h.src
                       WHERE w.id<>%(c)s GROUP BY 1,2,3 ORDER BY 4,2,1""", {"c": component_id, "d": depth})


class GremlinGraph:
    """Uses the gremlinpython traversal API (bytecode), which Neptune supports. Cosmos DB would need query strings instead."""

    def __init__(self):
        from gremlin_python.driver.driver_remote_connection import DriverRemoteConnection
        from gremlin_python.process.anonymous_traversal import traversal
        url, headers = os.environ["GREMLIN_URL"], None
        if cfg().platform.mode == "cloud":
            import boto3
            from botocore.auth import SigV4Auth
            from botocore.awsrequest import AWSRequest
            req = AWSRequest("GET", url.replace("wss://", "https://"))
            SigV4Auth(boto3.Session().get_credentials(), "neptune-db", cfg().platform.region).add_auth(req)
            headers = dict(req.headers)
        self.g = traversal().with_remote(DriverRemoteConnection(url, "g", headers=headers))

    def load(self, nodes: list[dict], edges: list[dict]):
        from gremlin_python.process.graph_traversal import __
        from gremlin_python.process.traversal import T
        g = self.g
        for n in nodes:  # insert-or-keep, so a repeated load is safe
            g.V(n["id"]).fold().coalesce(__.unfold(), __.add_v(n["label"]).property(T.id, n["id"])).property("name", n["name"]).property("family", n["family"]).iterate()
        for e in edges:
            g.V(e["src"]).as_("a").V(e["dst"]).coalesce(__.in_e(e["label"]).where(__.out_v().as_("a")), __.add_e(e["label"]).from_("a")).iterate()
        want = {(e["src"], e["label"], e["dst"]) for e in edges}  # then remove what is no longer in the documents
        for x in g.E().project("s", "l", "d").by(__.out_v().id_()).by(T.label).by(__.in_v().id_()).to_list():
            if (x["s"], x["l"], x["d"]) not in want:
                g.V(x["s"]).out_e(x["l"]).where(__.in_v().has_id(x["d"])).drop().iterate()
        for i in set(g.V().id_().to_list()) - {n["id"] for n in nodes}:
            g.V(i).drop().iterate()

    def error(self, code: str) -> dict | None:
        from gremlin_python.process.graph_traversal import __
        r = (self.g.V(f"error:{code}").project("component_id", "component", "family", "title").by(__.out("raised_by").id_())
             .by(__.out("raised_by").values("name")).by("family").by(__.out("documented_in").values("name")).to_list())
        return {**r[0], "product": r[0]["component_id"].removeprefix("component:").split("/")[0]} if r else None

    def impact(self, component_id: str, depth: int = 3) -> list[dict]:
        from gremlin_python.process.graph_traversal import __
        paths = self.g.V(component_id).repeat(__.in_("depends_on").simple_path()).emit().times(depth).path().by(__.id_()).to_list()
        hops: dict[str, int] = {}
        for p in paths:
            hops[p[-1]] = min(hops.get(p[-1], 99), len(p) - 1)
        if not hops:
            return []
        info = self.g.V(*hops).project("id", "component", "p").by(__.id_()).by("name").by(__.in_("has_component").project("i", "n").by(__.id_()).by("name").fold()).to_list()
        out = [{"component": x["component"], "product": p["n"], "product_id": p["i"].removeprefix("product:"), "hops": hops[x["id"]]} for x in info for p in x["p"]]
        return sorted(out, key=lambda x: (x["hops"], x["product"], x["component"]))


@lru_cache
def graph() -> PgGraph | GremlinGraph:
    return GremlinGraph() if cfg().platform.active.graph == "gremlin" else PgGraph()
