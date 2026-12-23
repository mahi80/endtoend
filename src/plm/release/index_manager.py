"""Builds search indexes, checks them, and writes the release manifest.

An index name contains a hash of everything that changes its vectors (chunking, embedding model, fields):
  same hash      -> only new, changed and deleted chunks are synced into the live index
  different hash -> a new index is built next to the live one; the old one keeps serving until the canary finishes
The manifest pins a release to its exact indexes, so a rollback restores app, config and index together.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import sys
from pathlib import Path

from ..config import ROOT, Config, cfg
from ..db import migrate, pool
from ..lake.pipeline import Lake, QualityGateError
from ..stores.graph import graph
from ..stores.search import cube_search, search

MANIFESTS = Path(os.getenv("PLM_MANIFESTS", ROOT / "data/releases"))


def index_name(c: Config, fam: str) -> str:
    return f"{c.families[fam].index}-{c.index_version(fam)}"


def sync_index(c: Config, fam: str, chunks: list[dict]) -> dict:
    name, s = index_name(c, fam), search()
    s.create(name, c.embedding["dim"])
    # the id carries a content hash, so "same id" always means "same content"
    rows = [{**x, "chunk_id": f"{x['chunk_id']}-{hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()[:8]}"} for x in chunks]
    have, want = s.ids(name), {r["chunk_id"] for r in rows}
    s.upsert(name, [r for r in rows if r["chunk_id"] not in have])
    if gone := sorted(have - want):
        s.delete(name, gone)
    return {"index": name, "added": len(want - have), "deleted": len(have - want), "total": len(want)}


def recall_at_5(c: Config, fam: str, indexes: dict, chunks: list[dict], sample: int = 40) -> float:
    """Asks for each error by its symptom and checks that the right topic comes back in the first five."""
    qs = [x for x in chunks if x["error_code"]]
    qs = random.Random(1).sample(qs, min(sample, len(qs)))
    ok = 0
    for x in qs:
        hits = cube_search(indexes, f"{x['products'][0].replace('-', ' ')} closes with {x['error_code']}, how to fix", x["groups"], x["products"][0], slice_="fix")["hits"][:5]
        ok += any(h["source"] == x["source"] for h in hits)
    return ok / len(qs) if qs else 0.0


def load_relational(lake: Lake, sites: list[tuple]):
    with pool().connection() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM plm_product")
        cur.executemany("INSERT INTO plm_product VALUES (%(product)s,%(name)s,%(family)s,%(release)s)", lake.read("gold_products"))
        for name, country, tenant, product, rel in sites:
            sid = cur.execute("INSERT INTO plm_site(name,country,tenant) VALUES (%s,%s,%s) ON CONFLICT (name,tenant) DO UPDATE SET country=EXCLUDED.country RETURNING site_id",
                              (name, country, tenant)).fetchone()["site_id"]
            cur.execute("INSERT INTO plm_installation VALUES (%s,%s,%s) ON CONFLICT (site_id,product) DO UPDATE SET release=EXCLUDED.release", (sid, product, rel))


def build(release_id: str, c: Config | None = None) -> dict:
    from ..synth import sites
    c = c or cfg()
    migrate()
    lake = Lake(c.platform.lake_uri)
    by_fam: dict[str, list[dict]] = {f: [] for f in c.families}
    for x in lake.read("gold_chunks"):
        by_fam[x["family"]].append(x)
    by_fam = {f: x for f, x in by_fam.items() if x}
    report = {f: sync_index(c, f, x) for f, x in by_fam.items()}
    indexes = {f: r["index"] for f, r in report.items()}
    for f, x in by_fam.items():
        report[f]["recall_at_5"] = round(recall_at_5(c, f, indexes, x), 3)
    if weak := {f: r["recall_at_5"] for f, r in report.items() if r["recall_at_5"] < c.quality.gold.min_recall_at_5}:
        raise QualityGateError(f"index gate: recall@5 too low {weak}")
    graph().load(lake.read("gold_nodes"), lake.read("gold_edges"))
    load_relational(lake, sites() if c.platform.mode != "cloud" else [])
    m = {"release_id": release_id, "git_sha": os.getenv("GIT_SHA", "local"), "config_version": c.version(), "indexes": indexes, "report": report}
    MANIFESTS.mkdir(parents=True, exist_ok=True)
    (MANIFESTS / f"{release_id}.json").write_text(json.dumps(m, indent=2))
    if b := os.getenv("MANIFEST_BUCKET"):
        from ..aws import client
        client("s3").put_object(Bucket=b, Key=f"releases/{release_id}.json", Body=json.dumps(m).encode())
    return m


def manifest(release_id: str | None = None) -> dict:
    rid = release_id or os.getenv("RELEASE_ID", "dev")
    p = MANIFESTS / f"{rid}.json"
    if p.exists():
        return json.loads(p.read_text())
    if b := os.getenv("MANIFEST_BUCKET"):
        from ..aws import client
        return json.loads(client("s3").get_object(Bucket=b, Key=f"releases/{rid}.json")["Body"].read())
    raise FileNotFoundError(f"no manifest for release '{rid}'. Run: python -m plm.release.index_manager {rid}")


def cleanup(keep_releases: list[str]) -> list[str]:
    """Drops indexes that no kept release uses. Run only after a canary has finished."""
    used = {i for r in keep_releases for i in manifest(r)["indexes"].values()}
    gone = [i for i in search().indexes() if i not in used]
    for i in gone:
        search().drop(i)
    return gone


if __name__ == "__main__":
    print(json.dumps(build(sys.argv[1] if len(sys.argv) > 1 else "dev"), indent=2))
