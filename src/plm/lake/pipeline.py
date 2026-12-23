"""Bronze -> silver -> gold on Delta tables.

bronze_files      every raw file seen, with hash
silver_topics     one row per unique resolved topic (a topic shared by 10 products is stored once per family)
silver_refs       which product/release/book uses which topic
silver_deps       which files each product depends on -> tells us what to rebuild
silver_quarantine broken topics, with the reason
gold_chunks, gold_nodes, gold_edges, gold_products
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pyarrow as pa
from deltalake import DeltaTable, write_deltalake

from ..config import Config, Product, cfg
from . import dita

S = pa.string()
SCHEMAS = {
    "bronze_files": pa.schema([("path", S), ("product", S), ("sha256", S), ("bytes", pa.int64()), ("ingested_at", S)]),
    "silver_topics": pa.schema([("topic_key", S), ("family", S), ("source", S), ("doc_type", S), ("title", S), ("language", S), ("blocks", S),
                                ("error_code", S), ("component", S), ("dependencies", S), ("content_hash", S)]),
    "silver_refs": pa.schema([("product", S), ("family", S), ("topic_key", S), ("release", S), ("book_title", S), ("breadcrumb", S)]),
    "silver_deps": pa.schema([("product", S), ("path", S)]),
    "silver_quarantine": pa.schema([("product", S), ("source", S), ("release", S), ("reason", S), ("seen_at", S)]),
    "gold_chunks": pa.schema([("chunk_id", S), ("family", S), ("products", pa.list_(S)), ("releases", pa.list_(S)), ("groups", pa.list_(S)), ("doc_type", S),
                              ("language", S), ("title", S), ("book_titles", pa.list_(S)), ("error_code", S), ("source", S), ("text", S)]),
    "gold_nodes": pa.schema([("id", S), ("label", S), ("name", S), ("family", S)]),
    "gold_edges": pa.schema([("id", S), ("src", S), ("label", S), ("dst", S)]),
    "gold_products": pa.schema([("product", S), ("name", S), ("family", S), ("release", S)]),
}


class QualityGateError(Exception):
    pass


# ---- storage -----------------------------------------------------------
class Raw:
    """Raw files from a local folder or S3."""

    def __init__(self, uri: str):
        self.uri = uri
        if uri.startswith("s3://"):
            from ..aws import client
            self.s3 = client("s3")
            self.bucket, _, self.prefix = uri[5:].partition("/")
            self.prefix = self.prefix.strip("/") + "/" if self.prefix.strip("/") else ""
        self._cache: dict[str, bytes] = {}

    def list(self) -> list[str]:
        if self.uri.startswith("s3://"):
            pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix)
            return sorted(o["Key"][len(self.prefix):] for p in pages for o in p.get("Contents", []))
        base = Path(self.uri)
        return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file())

    def read(self, path: str) -> bytes:
        if path not in self._cache:
            if self.uri.startswith("s3://"):
                try:
                    self._cache[path] = self.s3.get_object(Bucket=self.bucket, Key=self.prefix + path)["Body"].read()
                except self.s3.exceptions.NoSuchKey as e:
                    raise dita.DitaError(f"file not found: {path}") from e
            else:
                try:
                    self._cache[path] = (Path(self.uri) / path).read_bytes()
                except FileNotFoundError as e:
                    raise dita.DitaError(f"file not found: {path}") from e
        return self._cache[path]


def storage_options() -> dict | None:
    if ep := os.getenv("AWS_ENDPOINT_URL"):
        import boto3
        k = boto3.Session().get_credentials().get_frozen_credentials()  # emulators may keep keys in their own file, which delta-rs would not find
        out = {"AWS_ENDPOINT_URL": ep, "AWS_ALLOW_HTTP": "true", "AWS_S3_ALLOW_UNSAFE_RENAME": "true", "AWS_REGION": os.getenv("AWS_REGION", "us-east-1"),
               "AWS_ACCESS_KEY_ID": k.access_key, "AWS_SECRET_ACCESS_KEY": k.secret_key, **({"AWS_SESSION_TOKEN": k.token} if k.token else {})}
        if re.match(r"https://(127\.0\.0\.1|localhost)(:|/|$)", ep):
            out["AWS_ALLOW_INVALID_CERTIFICATES"] = "true"  # AWS Emulator signs its own certificate; only ever accepted for this machine
        return out
    return {"AWS_CONDITIONAL_PUT": "etag"}  # safe concurrent commits on real S3


class Lake:
    def __init__(self, uri: str):
        self.uri = uri.rstrip("/")
        self.opts = storage_options() if uri.startswith("s3://") else None

    def _p(self, t):
        return f"{self.uri}/{t}"

    def exists(self, t):
        return DeltaTable.is_deltatable(self._p(t), storage_options=self.opts)

    def read(self, t: str) -> list[dict]:
        return DeltaTable(self._p(t), storage_options=self.opts).to_pyarrow_table().to_pylist() if self.exists(t) else []

    def write(self, t: str, rows: list[dict], replace: tuple[str, set[str]] | None = None):
        """Overwrites the table, or only the rows where column `replace[0]` is in `replace[1]`."""
        data = pa.Table.from_pylist(rows, schema=SCHEMAS[t])
        pred = None
        if replace and self.exists(t):
            col, vals = replace
            if not vals:
                return
            pred = f"{col} IN ({', '.join(chr(39) + v.replace(chr(39), chr(39) * 2) + chr(39) for v in sorted(vals))})"
        write_deltalake(self._p(t), data, mode="overwrite", predicate=pred, storage_options=self.opts)

    def version(self, t: str) -> int:
        return DeltaTable(self._p(t), storage_options=self.opts).version()


def now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


# ---- bronze ------------------------------------------------------------
def bronze(raw: Raw, lake: Lake) -> set[str]:
    """Registers raw files. Returns the paths that are new, changed or deleted since the last run."""
    old = {r["path"]: r for r in lake.read("bronze_files")}
    paths = [p for p in raw.list() if p.endswith((".dita", ".ditamap", ".ditaval"))]
    with ThreadPoolExecutor(16) as ex:
        data = dict(zip(paths, ex.map(raw.read, paths)))
    rows, changed = [], set(old) - set(paths)
    for p in paths:
        h = hashlib.sha256(data[p]).hexdigest()
        if p in old and old[p]["sha256"] == h:
            rows.append(old[p])
        else:
            changed.add(p)
            rows.append({"path": p, "product": p.split("/")[0], "sha256": h, "bytes": len(data[p]), "ingested_at": now()})
    if changed or not old:
        lake.write("bronze_files", rows)
    return changed


# ---- silver ------------------------------------------------------------
def silver_product(p: Product, raw: Raw, files: list[str], required: list[str]):
    topics, refs, bad, deps = {}, [], [], set()
    for path in (f for f in files if f.startswith(p.id + "/") and f.endswith(".ditamap")):
        deps.add(path)
        try:
            m = dita.read_map(path, raw.read)
        except dita.DitaError as e:
            bad.append({"product": p.id, "source": path, "release": "", "reason": str(e), "seen_at": now()})
            continue
        if m.release not in p.releases:
            continue
        val = f"{p.id}/{p.id}.ditaval"
        if val in files:
            deps.add(val)
            m.filters = dita.read_ditaval(val, raw.read)
        for src, crumb in m.topics:
            deps.add(src)
            try:
                root, d = dita.resolve(src, m, raw.read)
                deps |= d
                row = dita.topic_row(root, src, m)
                full = {**row, "release": m.release, "language": "en", "book_title": m.title}
                if miss := [c for c in required if not full.get(c)]:
                    raise dita.DitaError(f"missing metadata {miss} in {src}")
                key = hashlib.sha256(f"{p.family}|{src}|{row['content_hash']}|en".encode()).hexdigest()[:20]
                topics[key] = {"topic_key": key, "family": p.family, "language": "en", **row, "blocks": json.dumps(row["blocks"], ensure_ascii=False),
                               "dependencies": json.dumps(row["dependencies"])}
                refs.append({"product": p.id, "family": p.family, "topic_key": key, "release": m.release, "book_title": m.title, "breadcrumb": " > ".join(crumb)})
            except dita.DitaError as e:
                bad.append({"product": p.id, "source": src, "release": m.release, "reason": str(e), "seen_at": now()})
    return topics, refs, bad, deps


def silver(c: Config, raw: Raw, lake: Lake, changed: set[str], force: bool = False) -> dict:
    enabled = {p.id: p for p in c.enabled()}
    files = [r["path"] for r in lake.read("bronze_files")]
    old_deps: dict[str, set[str]] = {}
    for r in lake.read("silver_deps"):
        old_deps.setdefault(r["product"], set()).add(r["path"])
    # a product is rebuilt when any file it depends on changed - including shared ones
    todo = {pid for pid in enabled if force or pid not in old_deps or old_deps[pid] & changed or any(f.startswith(pid + "/") for f in changed)}
    removed = set(old_deps) - set(enabled)
    with ThreadPoolExecutor(8) as ex:  # one bad product never stops the others
        res = dict(zip(sorted(todo), ex.map(lambda pid: silver_product(enabled[pid], raw, files, c.quality.silver.required), sorted(todo))))
    touched = todo | removed
    lake.write("silver_refs", [r for t in res.values() for r in t[1]], ("product", touched))
    lake.write("silver_deps", [{"product": k, "path": d} for k, t in res.items() for d in sorted(t[3])], ("product", touched))
    lake.write("silver_quarantine", [b for t in res.values() for b in t[2]], ("product", touched))
    all_topics = {r["topic_key"]: r for r in lake.read("silver_topics")}
    for t in res.values():
        all_topics.update(t[0])
    refs = lake.read("silver_refs")
    live = {r["topic_key"] for r in refs}
    if touched:
        lake.write("silver_topics", [r for k, r in sorted(all_topics.items()) if k in live])
    bad = lake.read("silver_quarantine")
    pct = 100 * len(bad) / max(1, len(refs) + len(bad))
    out = {"rebuilt": len(todo), "removed": len(removed), "topics": len(live), "refs": len(refs), "quarantined": len(bad), "quarantine_pct": round(pct, 2)}
    if pct > c.quality.silver.max_quarantine_pct:
        raise QualityGateError(f"silver gate: {pct:.2f}% of topics are broken (limit {c.quality.silver.max_quarantine_pct}%)")
    return out


# ---- gold --------------------------------------------------------------
def chunk_text(blocks: list[dict], max_words: int, task: str, table: str) -> list[str]:
    parts: list[tuple[str, bool]] = []  # (text, keep whole)
    for b in blocks:
        whole = (b["kind"] == "steps" and task == "keep_steps") or (b["kind"] == "table" and table == "keep_whole")
        if whole or len(b["text"].split()) <= max_words:
            parts.append((b["text"], whole))
        else:
            w = b["text"].split()
            parts += [(" ".join(w[i:i + max_words]), False) for i in range(0, len(w), max_words)]
    out, cur, n = [], [], 0
    for text, _ in parts:
        k = len(text.split())
        if cur and n + k > max_words:
            out.append("\n".join(cur))
            cur, n = [], 0
        cur.append(text)
        n += k
    return out + (["\n".join(cur)] if cur else [])


def gold(c: Config, lake: Lake) -> dict:
    topics = {r["topic_key"]: r for r in lake.read("silver_topics")}
    use: dict[str, list[dict]] = {}
    for r in lake.read("silver_refs"):
        use.setdefault(r["topic_key"], []).append(r)
    chunks, nodes, edges = [], {}, {}

    def node(label, key, name, fam):
        nodes[f"{label}:{key}"] = {"id": f"{label}:{key}", "label": label, "name": name, "family": fam}
        return f"{label}:{key}"

    def edge(a, label, b):
        edges[f"{a}|{label}|{b}"] = {"id": f"{a}|{label}|{b}", "src": a, "label": label, "dst": b}

    for p in c.enabled():
        node("product", p.id, p.name, p.family)
    for key, t in topics.items():
        rs = use[key]
        prods = sorted({r["product"] for r in rs})
        ch = c.families[t["family"]].chunking
        for i, text in enumerate(chunk_text(json.loads(t["blocks"]), ch.max_words, ch.task, ch.table)):
            chunks.append({"chunk_id": f"{key}-{i}", "family": t["family"], "products": prods, "releases": sorted({r["release"] for r in rs}),
                           "groups": c.families[t["family"]].groups, "doc_type": t["doc_type"], "language": t["language"], "title": t["title"],
                           "book_titles": sorted({r["book_title"] for r in rs}), "error_code": t["error_code"], "source": t["source"], "text": text})
        if len(prods) != 1:
            continue  # shared topics carry no product-specific graph facts
        pid = f"product:{prods[0]}"
        if t["error_code"]:
            e, comp = node("error", t["error_code"], t["error_code"], t["family"]), node("component", f"{prods[0]}/{t['component']}", t["component"], t["family"])
            edge(e, "raised_by", comp)
            edge(pid, "has_component", comp)
            edge(e, "documented_in", node("topic", key, t["title"], t["family"]))
        for a, b in json.loads(t["dependencies"]):
            na, nb = (node("component", f"{prods[0]}/{x}", x, t["family"]) for x in (a, b))
            edge(na, "depends_on", nb)
            edge(pid, "has_component", na)
            edge(pid, "has_component", nb)
    # families that exchange data: their Data Bridge components depend on each other
    for a, r in c.cube.routing.items():
        for b in r.also_search:
            x, y = f"component:{a}-integration/Data Bridge", f"component:{b}-integration/Data Bridge"
            if x in nodes:
                nodes.setdefault(y, {"id": y, "label": "component", "name": "Data Bridge", "family": b})
                if f"product:{b}-integration" in nodes:
                    edge(f"product:{b}-integration", "has_component", y)
                    edge(y, "depends_on", x)
    per = {p.id: 0 for p in c.enabled()}
    for ch in chunks:
        for p in ch["products"]:
            per[p] += 1
    thin = [p for p, n in per.items() if n < c.quality.gold.min_chunks_per_product]
    if thin:
        raise QualityGateError(f"gold gate: too little content for {thin[:5]}")
    long = [x["chunk_id"] for x in chunks if len(x["text"].split()) > c.quality.gold.max_chunk_words]
    if long:
        raise QualityGateError(f"gold gate: {len(long)} chunks are too long, e.g. {long[0]}")
    lake.write("gold_chunks", chunks)
    lake.write("gold_nodes", list(nodes.values()))
    lake.write("gold_edges", list(edges.values()))
    lake.write("gold_products", [{"product": p.id, "name": p.name, "family": p.family, "release": r} for p in c.enabled() for r in p.releases])
    return {"chunks": len(chunks), "nodes": len(nodes), "edges": len(edges)}


def run(c: Config | None = None, force: bool = False) -> dict:
    c = c or cfg()
    raw, lake = Raw(c.platform.raw_uri), Lake(c.platform.lake_uri)
    changed = bronze(raw, lake)
    s = silver(c, raw, lake, changed, force)
    return {"changed_files": len(changed), **s, **gold(c, lake)}


if __name__ == "__main__":
    print(json.dumps(run(force="--force" in sys.argv), indent=2))
