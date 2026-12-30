"""Read chunks from Postgres: exact lookups when the question names a race,
season or driver, and vector search otherwise."""
import os
from contextlib import contextmanager
from functools import lru_cache

import psycopg2
from dotenv import load_dotenv

load_dotenv()

EMBED_MODEL = "BAAI/bge-small-en-v1.5"   # must match build_chunks.EMBED_MODEL
CONNECT_TIMEOUT_SEC = 15
STATEMENT_TIMEOUT_MS = 15_000
COLUMNS = "content, chunk_type, season, race, driver"

_model = None


def get_model():
    global _model
    if _model is None:
        from fastembed import TextEmbedding
        _model = TextEmbedding(EMBED_MODEL)
    return _model


def embed_text(text):
    return next(iter(get_model().embed([text]))).tolist()


@contextmanager
def read_cursor():
    conn = psycopg2.connect(os.getenv("PITWALL_DB_URL"),
                            connect_timeout=CONNECT_TIMEOUT_SEC)
    try:
        conn.set_session(readonly=True)
        with conn, conn.cursor() as cur:
            cur.execute(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}")
            yield cur
    finally:
        conn.close()


def as_chunks(rows):
    keys = ("content", "chunk_type", "season", "race", "driver", "distance")
    return [dict(zip(keys, (*row, 0.0)[:6])) for row in rows]


@lru_cache(maxsize=1)
def coverage():
    """Every (season, race) stored. Read once per process."""
    with read_cursor() as cur:
        cur.execute("SELECT season, race FROM pitwall_chunks "
                    "WHERE chunk_type = 'race_summary'")
        return frozenset(cur.fetchall())


def filters(seasons=None, races=None, drivers=None, chunk_types=None):
    clauses, params = [], []
    for column, values, kind in (
        ("season", seasons, "int"), ("race", races, "text"),
        ("driver", drivers, "text"), ("chunk_type", chunk_types, "text"),
    ):
        if values:
            clauses.append(f"{column} = ANY(%s::{kind}[])")
            params.append(list(values))
    return " AND ".join(clauses) or "TRUE", params


def lookup(chunk_types, seasons=None, races=None, drivers=None, laps=None, limit=150):
    """Exact lookup, in race order."""
    where, params = filters(seasons, races, drivers, chunk_types)
    if laps:
        where += " AND (metadata->>'lap_number')::int = ANY(%s::int[])"
        params.append(list(laps))
    with read_cursor() as cur:
        cur.execute(f"SELECT {COLUMNS} FROM pitwall_chunks WHERE {where} "
                    "ORDER BY season, race, chunk_type DESC, id LIMIT %s",
                    (*params, limit))
        return as_chunks(cur.fetchall())


def fastest_laps(races, seasons=None, drivers=None):
    """Fastest lap per race, or per driver and race when drivers are given.

    Lap times are stored as MM:SS.mmm, so text order is time order.
    """
    where, params = filters(seasons, races, drivers, ["lap"])
    group = "season, race" + (", driver" if drivers else "")
    with read_cursor() as cur:
        cur.execute(f"""
            SELECT {COLUMNS} FROM (
                SELECT {COLUMNS}, row_number() OVER (
                    PARTITION BY {group}
                    ORDER BY substring(content FROM 'lap time of ([0-9:.]+),'), id) AS rank
                FROM pitwall_chunks WHERE {where}) ranked
            WHERE rank = 1 ORDER BY season, race, driver""", params)
        chunks = as_chunks(cur.fetchall())
    for chunk in chunks:
        whose = f"{chunk['driver']}'s fastest lap" if drivers else "Fastest lap of the race"
        chunk["note"] = whose
    return chunks


def search(query, k=12, seasons=None, races=None):
    """Vector search. Named races are compared exactly, not through the HNSW
    index, because the index filters after searching and could miss them."""
    vector = embed_text(query)
    where, params = filters(seasons, races)
    with read_cursor() as cur:
        if races:
            cur.execute(f"""
                WITH scoped AS MATERIALIZED (
                    SELECT {COLUMNS}, embedding FROM pitwall_chunks WHERE {where})
                SELECT {COLUMNS}, embedding <=> %s::vector AS distance
                FROM scoped ORDER BY distance LIMIT %s""", (*params, vector, k))
        else:
            cur.execute("SET LOCAL hnsw.ef_search = 100")
            cur.execute(f"""
                SELECT {COLUMNS}, embedding <=> %s::vector AS distance
                FROM pitwall_chunks WHERE {where}
                ORDER BY embedding <=> %s::vector LIMIT %s""",
                (vector, *params, vector, k))
        return as_chunks(cur.fetchall())


def retrieve(query, k=5, season_filter=None):
    """Plain vector search: the naive baseline used by generate.py."""
    return search(query, k=k, seasons=[season_filter] if season_filter else None)
