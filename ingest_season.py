"""Rebuild pitwall_chunks from the official F1 schedule, one race at a time.

    python ingest_season.py                       check all races, store nothing
    python ingest_season.py --write               check, embed and store
    python ingest_season.py --seasons 2024 --rounds 12 --write

Each race is loaded, checked and embedded first. Its old rows are then replaced
in one transaction, so a failed race keeps the rows it had, and running this
again never adds duplicates.

Writes: reports/ingest_<check|write>.json
Exit:   0 = every race succeeded, 1 = at least one failed, 2 = could not start
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import fastf1
import psycopg2
from dotenv import load_dotenv
from psycopg2.extras import Json, execute_values

from build_chunks import EMBED_MODEL, build_all_chunks, embed_chunks, load_race

ROOT = Path(__file__).resolve().parent
SEASONS = (2023, 2024, 2025)
STORE_ATTEMPTS = 3
RETRY_WAIT_SEC = 3
LEAKED_VALUE = re.compile(r"\b(None|nan|NaT)\b|\bPNone\b|\bP0\b")


def log(message):
    print(message, file=sys.stderr, flush=True)


def season_rounds(season, only_rounds=None):
    """(round, official name) for every scheduled race. No typed race names."""
    events = fastf1.get_event_schedule(season, include_testing=False)
    rounds = [(int(e["RoundNumber"]), str(e["EventName"])) for _, e in events.iterrows()]
    if not rounds:
        raise RuntimeError(f"FastF1 returned an empty schedule for {season}")
    if only_rounds:
        unknown = set(only_rounds) - {number for number, _ in rounds}
        if unknown:
            raise RuntimeError(f"{season} has no round {sorted(unknown)}")
        rounds = [r for r in rounds if r[0] in only_rounds]
    return rounds


def check_chunks(chunks, season, race):
    """Refuse a race whose chunks are inconsistent, before it reaches the DB."""
    problems = []
    if any(c["season"] != season or c["race"] != race for c in chunks):
        problems.append("a chunk belongs to another race")
    contents = [(c["chunk_type"], c["content"]) for c in chunks]
    if len(set(contents)) != len(contents):
        problems.append("duplicate chunks")
    counts = Counter(kind for kind, _ in contents)
    if counts["race_summary"] != 1:
        problems.append(f"{counts['race_summary']} race summaries")
    for kind in ("lap", "stint", "race"):
        if not counts[kind]:
            problems.append(f"no {kind} chunks")
    leaked = [text for _, text in contents if LEAKED_VALUE.search(text)]
    if leaked:
        problems.append(f"{len(leaked)} chunks contain a missing value, e.g. {leaked[0]!r}")
    if problems:
        raise ValueError("; ".join(problems))
    return dict(sorted(counts.items()))


def replace_race(conn, season, race, chunks):
    """Swap one race's rows. Commits on success, rolls back on any error."""
    rows = [
        (c["chunk_type"], c["season"], c["race"], c["driver"], c["content"],
         c["embedding"], Json(c["metadata"]))
        for c in chunks
    ]
    with conn, conn.cursor() as cur:
        cur.execute("DELETE FROM pitwall_chunks WHERE season = %s AND race = %s",
                    (season, race))
        deleted = cur.rowcount
        execute_values(cur, """
            INSERT INTO pitwall_chunks
                (chunk_type, season, race, driver, content, embedding, metadata)
            VALUES %s""", rows, template="(%s, %s, %s, %s, %s, %s::vector, %s)",
            page_size=500)
        cur.execute("SELECT count(*) FROM pitwall_chunks WHERE season = %s AND race = %s",
                    (season, race))
        stored = cur.fetchone()[0]
        if stored != len(rows):
            raise RuntimeError(f"expected {len(rows)} rows, found {stored}")
    return deleted


def store_with_retry(url, season, race, chunks):
    """Retry dropped connections. Safe to repeat: each attempt replaces."""
    for attempt in range(1, STORE_ATTEMPTS + 1):
        conn = None
        try:
            conn = psycopg2.connect(url, connect_timeout=30)
            return replace_race(conn, season, race, chunks)
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            if attempt == STORE_ATTEMPTS:
                # Type only: driver messages can include connection details.
                raise RuntimeError(
                    f"database unavailable ({type(exc).__name__})") from None
            log(f"  connection problem, retry {attempt} of {STORE_ATTEMPTS - 1}")
            time.sleep(RETRY_WAIT_SEC * attempt)
        finally:
            if conn is not None:
                conn.close()


def process_race(season, number, race, url):
    session = load_race(season, number)
    if session.event["EventName"] != race:
        raise RuntimeError(f"expected {race}, FastF1 loaded {session.event['EventName']}")
    chunks = build_all_chunks(session, season)
    result = {"chunks": len(chunks), "by_type": check_chunks(chunks, season, race)}
    result["summary"] = chunks[-1]["content"]
    if url:
        result["rows_replaced"] = store_with_retry(url, season, race, embed_chunks(chunks))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seasons", type=int, nargs="+", default=list(SEASONS))
    parser.add_argument("--rounds", type=int, nargs="+", help="only these rounds")
    parser.add_argument("--write", action="store_true", help="store the results")
    args = parser.parse_args()

    url = None
    if args.write:
        load_dotenv(ROOT / ".env")
        url = os.getenv("PITWALL_DB_URL")
        if not url:
            log("PITWALL_DB_URL is not set")
            return 2

    fastf1.set_log_level("ERROR")
    try:
        plan = [(s, n, race) for s in args.seasons
                for n, race in season_rounds(s, args.rounds)]
    except Exception as exc:
        log(f"Could not read the schedule: {exc}")
        return 2

    done, failed, by_type = [], [], Counter()
    for i, (season, number, race) in enumerate(plan, 1):
        entry = {"season": season, "round": number, "race": race}
        try:
            result = process_race(season, number, race, url)
        except Exception as exc:
            failed.append({**entry, "error": f"{type(exc).__name__}: {exc}"})
            log(f"[{i}/{len(plan)}] FAILED {season} {race}: {exc}")
            continue
        done.append({**entry, **result})
        by_type.update(result["by_type"])
        log(f"[{i}/{len(plan)}] ok {season} {race}: {result['chunks']} chunks")

    mode = "write" if args.write else "check"
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "script": "ingest_season.py",
        "mode": mode,
        "embedding_model": EMBED_MODEL,
        "fastf1_version": fastf1.__version__,
        "races_planned": len(plan),
        "races_ok": len(done),
        "races_failed": len(failed),
        "chunks": sum(r["chunks"] for r in done),
        "chunks_by_type": dict(sorted(by_type.items())),
        "failed": failed,
        "races": done,
    }
    out = ROOT / "reports" / f"ingest_{mode}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps({k: v for k, v in report.items() if k != "races"},
                     indent=2, ensure_ascii=True))
    for r in done:
        print(f"{r['season']} R{r['round']:02d} {r['chunks']:5d} | "
              + r["summary"].encode("ascii", "replace").decode())
    verdict = "INCOMPLETE" if failed else "COMPLETE"
    print(f"\n{verdict}: {len(done)} ok, {len(failed)} failed, mode={mode}. "
          f"Saved to {out.relative_to(ROOT)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
