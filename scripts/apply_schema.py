"""Apply schema.sql, then prove the database rejects a duplicate chunk.

Usage: python scripts/apply_schema.py
Exit:  0 = applied and duplicates are rejected, 1 = not protected, 2 = failed
"""
import os
import sys
from pathlib import Path

import psycopg2
from dotenv import load_dotenv
from psycopg2 import errors

ROOT = Path(__file__).resolve().parent.parent

COPY_ONE_ROW = """
    INSERT INTO pitwall_chunks
        (chunk_type, season, race, driver, content, embedding, metadata)
    SELECT chunk_type, season, race, driver, content, embedding, metadata
    FROM pitwall_chunks LIMIT 1"""


def duplicates_rejected(conn):
    """Try to copy an existing row. Always rolled back, so nothing is kept."""
    try:
        with conn.cursor() as cur:
            cur.execute(COPY_ONE_ROW)
            return None if cur.rowcount == 0 else False
    except errors.UniqueViolation:
        return True
    finally:
        conn.rollback()


def main():
    load_dotenv(ROOT / ".env")
    url = os.getenv("PITWALL_DB_URL")
    if not url:
        print("PITWALL_DB_URL is not set", file=sys.stderr)
        return 2

    conn = None
    try:
        conn = psycopg2.connect(url, connect_timeout=30)
        with conn, conn.cursor() as cur:
            cur.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
        rejected = duplicates_rejected(conn)
        with conn, conn.cursor() as cur:
            cur.execute("""SELECT indexname FROM pg_indexes
                           WHERE tablename = 'pitwall_chunks' ORDER BY indexname""")
            indexes = [row[0] for row in cur.fetchall()]
            cur.execute("SELECT count(*) FROM pitwall_chunks")
            rows = cur.fetchone()[0]
    except Exception as exc:
        # Type only: driver messages can include connection details.
        print(f"Schema was not applied: {type(exc).__name__}", file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()

    print("indexes:", ", ".join(indexes))
    print("rows:", rows)
    print("duplicate insert:", {True: "REJECTED (good)", False: "ACCEPTED (bad)",
                                None: "not tested, table is empty"}[rejected])
    return 1 if rejected is False else 0


if __name__ == "__main__":
    sys.exit(main())
