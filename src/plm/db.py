"""PostgreSQL tables owned by the app. LangGraph creates its own checkpoint and store tables."""
import atexit
from functools import lru_cache

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import cfg

DDL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS chunks (
  index_name text NOT NULL, chunk_id text NOT NULL, family text, products text[], releases text[], groups text[], doc_type text, language text,
  title text, book_titles text[], error_code text, source text, text text, embedding vector,
  tsv tsvector GENERATED ALWAYS AS (setweight(to_tsvector('english', coalesce(title,'')),'A') || to_tsvector('english', coalesce(text,''))) STORED,
  PRIMARY KEY (index_name, chunk_id));
CREATE INDEX IF NOT EXISTS chunks_tsv ON chunks USING gin(tsv);
CREATE TABLE IF NOT EXISTS graph_nodes (id text PRIMARY KEY, label text, name text, family text);
CREATE TABLE IF NOT EXISTS graph_edges (id text PRIMARY KEY, src text, label text, dst text);
CREATE INDEX IF NOT EXISTS graph_edges_dst ON graph_edges(dst, label);
CREATE TABLE IF NOT EXISTS plm_product (product text, name text, family text, release text, PRIMARY KEY (product, release));
CREATE TABLE IF NOT EXISTS plm_site (site_id serial PRIMARY KEY, name text, country text, tenant text, UNIQUE (name, tenant));
CREATE TABLE IF NOT EXISTS plm_installation (site_id int REFERENCES plm_site, product text, release text, PRIMARY KEY (site_id, product));
CREATE TABLE IF NOT EXISTS tickets (
  id bigserial PRIMARY KEY, idempotency_key text UNIQUE NOT NULL, tenant text NOT NULL, product text, error_code text, title text NOT NULL, body text NOT NULL,
  requested_by text NOT NULL, approved_by text NOT NULL, created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS threads (
  id text PRIMARY KEY, tenant text NOT NULL, owner text NOT NULL, channel text NOT NULL, topology text NOT NULL, release text, created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS audit (
  id bigserial PRIMARY KEY, at timestamptz DEFAULT now(), thread_id text, node text, tool text, principal text, role text, decision text, reason text);
CREATE TABLE IF NOT EXISTS ingest_seen (etag_key text PRIMARY KEY, at timestamptz DEFAULT now());
"""


@lru_cache
def pool() -> ConnectionPool:
    p = ConnectionPool(cfg().platform.database_url, min_size=1, max_size=10, open=True, kwargs={"row_factory": dict_row, "autocommit": True})
    atexit.register(p.close)
    return p


def migrate():
    with pool().connection() as c:
        c.execute("SELECT pg_advisory_lock(4711)")  # two deployments may start together
        try:
            c.execute(DDL)
        finally:
            c.execute("SELECT pg_advisory_unlock(4711)")


def rows(sql: str, args=()) -> list[dict]:
    with pool().connection() as c:
        cur = c.execute(sql, args)
        return cur.fetchall() if cur.description else []
