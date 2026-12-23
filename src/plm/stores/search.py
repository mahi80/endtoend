"""Search indexes (PostgreSQL stand-in or OpenSearch) and CubeRAG on top."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from ..config import cfg
from ..db import pool, rows
from ..llm import embed, words

FIELDS = ["chunk_id", "family", "products", "releases", "groups", "doc_type", "language", "title", "book_titles", "error_code", "source", "text"]


def error_codes(text: str) -> list[str]:
    """Error codes are exact ids. Keyword and vector search blur NX-301 and NX-302, so they get their own ranked list."""
    return sorted({c.upper() for c in re.findall(r"\b[A-Za-z]{2,4}-\d{3,4}\b", text)})


class PgSearch:
    """Keyword (tsvector) + vector (pgvector). Fine for logic tests; its ranking is not OpenSearch's ranking."""

    def create(self, index: str, dim: int): ...

    def drop(self, index: str):
        rows("DELETE FROM chunks WHERE index_name=%s", (index,))

    def upsert(self, index: str, chunks: list[dict]):
        cols = ["index_name", *FIELDS, "embedding"]
        sql = (f"INSERT INTO chunks ({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))}) ON CONFLICT (index_name, chunk_id) DO UPDATE SET "
               + ",".join(f"{c}=EXCLUDED.{c}" for c in cols[2:]))
        with pool().connection() as c, c.cursor() as cur:
            cur.executemany(sql, [[index, *(x[f] for f in FIELDS), str(list(embed(f"{x['title']}\n{x['text']}")))] for x in chunks])

    def delete(self, index: str, ids: list[str]):
        rows("DELETE FROM chunks WHERE index_name=%s AND chunk_id = ANY(%s)", (index, ids))

    def ids(self, index: str) -> set[str]:
        return {r["chunk_id"] for r in rows("SELECT chunk_id FROM chunks WHERE index_name=%s", (index,))}

    def indexes(self) -> list[str]:
        return [r["index_name"] for r in rows("SELECT DISTINCT index_name FROM chunks ORDER BY 1")]

    def search(self, index: str, query: str, f: dict, k: int) -> list[list[dict]]:
        w, a = ["index_name=%s", "groups && %s"], [index, f["groups"]]
        for key, col in (("products", "products"), ("releases", "releases"), ("include_books", "book_titles")):
            if f.get(key):
                w.append(f"{col} && %s")
                a.append(f[key])
        if f.get("exclude_books"):
            w.append("NOT (book_titles <@ %s)")  # hidden only when every book it is in is excluded
            a.append(f["exclude_books"])
        if f.get("doc_types"):
            w.append("doc_type = ANY(%s)")
            a.append(f["doc_types"])
        where, cols = " AND ".join(w), ",".join(FIELDS)
        q = " | ".join(x.replace("'", "") for x in dict.fromkeys(words(query))) or "zzz"
        kw = rows(f"SELECT {cols} FROM chunks, to_tsquery('english', %s) q WHERE {where} AND tsv @@ q ORDER BY ts_rank_cd(tsv, q) DESC, chunk_id LIMIT %s", (q, *a, k))
        vec = rows(f"SELECT {cols} FROM chunks WHERE {where} ORDER BY embedding <=> %s::vector, chunk_id LIMIT %s", (*a, str(list(embed(query))), k))
        out = [kw, vec]
        if codes := error_codes(query):
            out.append(rows(f"SELECT {cols} FROM chunks WHERE {where} AND error_code = ANY(%s) ORDER BY chunk_id LIMIT %s", (*a, codes, k)))
        return out


class OpenSearch:
    def __init__(self):
        import os

        from opensearchpy import OpenSearch as Client
        from opensearchpy import RequestsAWSV4SignerAuth, RequestsHttpConnection
        url = os.environ["OPENSEARCH_URL"]
        kw = {}
        if cfg().platform.mode == "cloud":
            import boto3
            kw = {"http_auth": RequestsAWSV4SignerAuth(boto3.Session().get_credentials(), cfg().platform.region, "es"), "connection_class": RequestsHttpConnection}
        self.c = Client(url, timeout=30, max_retries=3, retry_on_timeout=True, **kw)

    def create(self, index: str, dim: int):
        if not self.c.indices.exists(index=index):
            kw = {"type": "keyword"}
            self.c.indices.create(index=index, body={"settings": {"index": {"knn": True}}, "mappings": {"dynamic": "strict", "properties": {
                **{f: kw for f in FIELDS if f not in ("title", "text")}, "title": {"type": "text"}, "text": {"type": "text"},
                "embedding": {"type": "knn_vector", "dimension": dim, "method": {"name": "hnsw", "engine": "lucene", "space_type": "cosinesimil"}}}}})

    def drop(self, index: str):
        self.c.indices.delete(index=index, ignore_unavailable=True)

    def upsert(self, index: str, chunks: list[dict]):
        from opensearchpy.helpers import bulk
        bulk(self.c, ({"_index": index, "_id": x["chunk_id"], **{f: x[f] for f in FIELDS}, "embedding": list(embed(f"{x['title']}\n{x['text']}"))} for x in chunks), refresh=True)

    def delete(self, index: str, ids: list[str]):
        from opensearchpy.helpers import bulk
        bulk(self.c, ({"_op_type": "delete", "_index": index, "_id": i} for i in ids), refresh=True, raise_on_error=False)

    def ids(self, index: str) -> set[str]:
        from opensearchpy.helpers import scan
        return {h["_id"] for h in scan(self.c, index=index, _source=False)}

    def indexes(self) -> list[str]:
        return sorted(self.c.indices.get_alias(index="plm-*").keys())

    @staticmethod
    def filters(f: dict) -> list[dict]:
        out = [{"terms": {"groups": f["groups"]}}]
        out += [{"terms": {col: f[k]}} for k, col in (("products", "products"), ("releases", "releases"), ("include_books", "book_titles"), ("doc_types", "doc_type")) if f.get(k)]
        if f.get("exclude_books"):  # same meaning as above: keep the chunk if any of its books is allowed
            out.append({"script": {"script": {"source": "for (b in doc['book_titles']) { if (!params.x.contains(b)) return true; } return false;", "params": {"x": f["exclude_books"]}}}})
        return out

    def search(self, index: str, query: str, f: dict, k: int) -> list[list[dict]]:
        flt = self.filters(f)
        src = {"includes": FIELDS}
        kw = {"size": k, "_source": src, "query": {"bool": {"must": [{"multi_match": {"query": query, "fields": ["title^2", "text"]}}], "filter": flt}}}
        vec = {"size": k, "_source": src, "query": {"knn": {"embedding": {"vector": list(embed(query)), "k": k, "filter": {"bool": {"filter": flt}}}}}}
        body = [{"index": index}, kw, {"index": index}, vec]
        if codes := error_codes(query):
            body += [{"index": index}, {"size": k, "_source": src, "query": {"bool": {"filter": [*flt, {"terms": {"error_code": codes}}]}}}]
        r = self.c.msearch(body=body)["responses"]
        for x in r:
            if "error" in x:
                raise RuntimeError(f"OpenSearch: {x['error']}")
        return [[h["_source"] for h in x["hits"]["hits"]] for x in r]


@lru_cache
def search() -> PgSearch | OpenSearch:
    return OpenSearch() if cfg().platform.active.search == "opensearch" else PgSearch()


# ---- CubeRAG -----------------------------------------------------------
def _cell(indexes: dict[str, str], query: str, plan: list[tuple[str, float, dict]], top_k: int) -> list[dict]:
    """Searches several indexes in parallel and merges them with weighted reciprocal rank fusion."""
    k0 = cfg().cube.rrf_k
    with ThreadPoolExecutor(max(1, len(plan))) as ex:
        found = list(ex.map(lambda p: search().search(indexes[p[0]], query, p[2], top_k * 3), plan))
    score, doc = {}, {}
    for (_, weight, _f), lists in zip(plan, found):
        for hits in lists:
            for r, h in enumerate(hits, 1):
                doc[h["chunk_id"]] = h
                score[h["chunk_id"]] = score.get(h["chunk_id"], 0) + weight / (k0 + r)
    best = sorted(score, key=lambda i: (-score[i], i))[:top_k]
    return [{**doc[i], "score": round(score[i], 5)} for i in best]


def cube_search(indexes: dict[str, str], query: str, groups: list[str], product: str | None = None, release: str | None = None,
                slice_: str | None = None, include_books: list[str] | None = None, exclude_books: list[str] | None = None) -> dict:
    """Starts in the narrowest cell (product x doc type x release) and widens it only when the cell is nearly empty."""
    c = cfg().cube
    fam = cfg().product(product).family if product and cfg().product(product) else None
    dims = {"product": product if fam else None, "release": release, "doc_type": c.slices.get(slice_ or "")}
    path = []
    for drop in [None, *c.roll_up]:
        if drop:
            if not dims.get(drop):
                continue
            dims[drop] = None

        def flt(family: str, home: bool) -> dict:
            b = c.filters.get(family)
            return {"groups": groups, "products": [dims["product"]] if home and dims["product"] else None, "releases": [dims["release"]] if dims["release"] else None,
                    "doc_types": dims["doc_type"], "include_books": include_books or (b.include_books if b else None),
                    "exclude_books": sorted({*(exclude_books or []), *(b.exclude_books if b else [])})}

        if fam:
            plan = [(fam, 1.0, flt(fam, True))] + [(o, w, flt(o, False)) for o, w in (c.routing[fam].also_search if fam in c.routing else {}).items() if o in indexes]
        else:
            plan = [(f, 1.0, flt(f, True)) for f in indexes]
        hits = _cell(indexes, query, plan, c.top_k)
        path.append({"cell": {k: v for k, v in dims.items() if v}, "hits": len(hits)})
        home = [h for h in hits if not fam or h["family"] == fam]
        if len(home) >= min(c.min_hits, 2):
            break
    return {"hits": hits, "path": path, "searched": [p[0] for p in plan]}
