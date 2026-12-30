"""Read-only audit of pitwall_chunks.

Usage:  python scripts/audit_data.py --label before
Writes: reports/data_audit_<label>.json
Exit:   0 = no problems, 1 = problems found, 2 = the audit could not run
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import fastf1
import psycopg2
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
SEASONS = (2023, 2024, 2025)

# Each query counts rows whose text or metadata is wrong or suspicious.
TEXT_CHECKS = {
    "lap_time_malformed": r"""
        SELECT count(*) FROM pitwall_chunks
        WHERE chunk_type = 'lap'
          AND content !~ 'lap time of [0-9]{2}:[0-9]{2}\.[0-9]{3},'""",
    "position_none": """
        SELECT count(*) FROM pitwall_chunks WHERE content LIKE '%PNone%'""",
    "tyre_age_none": """
        SELECT count(*) FROM pitwall_chunks WHERE content LIKE '%(None laps old)%'""",
    "compound_missing": """
        SELECT count(*) FROM pitwall_chunks
        WHERE chunk_type IN ('lap', 'stint')
          AND lower(metadata->>'compound')
              IN ('none', 'nan', 'unknown', 'test_unknown')""",
    "grid_p0": """
        SELECT count(*) FROM pitwall_chunks
        WHERE chunk_type = 'race' AND content LIKE '%starting from P0 on the grid%'""",
    "non_finisher_described_as_finishing": r"""
        SELECT count(*) FROM pitwall_chunks
        WHERE chunk_type = 'race'
          AND content ~ ' finished the .* in P[0-9]+'
          AND coalesce(metadata->>'status', '') !~ '^(Finished|Lapped|\+[0-9]+ Lap)'""",
    "embedding_missing": """
        SELECT count(*) FROM pitwall_chunks WHERE embedding IS NULL""",
}


def official_schedule():
    cache = ROOT / "cache"
    if cache.is_dir():
        fastf1.Cache.enable_cache(str(cache))
    schedule = {}
    for season in SEASONS:
        events = fastf1.get_event_schedule(season, include_testing=False)
        names = [str(n) for n in events["EventName"]]
        if not names:
            raise RuntimeError(f"FastF1 returned an empty schedule for {season}")
        schedule[season] = names
    return schedule


def fetch(cur, sql):
    cur.execute(sql)
    return cur.fetchall()


def scalar(cur, sql):
    return fetch(cur, sql)[0][0]


def run_audit(cur, schedule):
    races = [
        {"season": s, "race": r, "rows": n, "distinct_rows": d,
         "duplicate_rows": n - d, "race_summaries": rs}
        for s, r, n, d, rs in fetch(cur, """
            SELECT season, race, count(*),
                   count(DISTINCT (chunk_type, content)),
                   count(*) FILTER (WHERE chunk_type = 'race_summary')
            FROM pitwall_chunks GROUP BY season, race ORDER BY season, race""")
    ]
    stored = {(r["season"], r["race"]) for r in races}
    expected = {(s, name) for s, names in schedule.items() for name in names}

    total = sum(r["rows"] for r in races)
    duplicates = sum(r["duplicate_rows"] for r in races)

    pit_mismatch = scalar(cur, """
        WITH from_race AS (
            SELECT DISTINCT season, race, driver,
                   (metadata->>'pit_stop_count')::int AS stops
            FROM pitwall_chunks WHERE chunk_type = 'race'),
        from_pits AS (
            SELECT season, race, driver, count(DISTINCT content) AS stops
            FROM pitwall_chunks WHERE chunk_type = 'pit_stop'
            GROUP BY season, race, driver)
        SELECT count(*) FROM from_race r
        LEFT JOIN from_pits p USING (season, race, driver)
        WHERE r.stops IS DISTINCT FROM coalesce(p.stops, 0)""")

    return {
        "totals": {
            "rows": total,
            "distinct_rows": total - duplicates,
            "duplicate_rows": duplicates,
            "races_stored": len(stored),
            "races_scheduled": len(expected),
        },
        "missing_races": [f"{s} {r}" for s, r in sorted(expected - stored)],
        "unexpected_races": [f"{s} {r}" for s, r in sorted(stored - expected)],
        "races_with_duplicates": [r for r in races if r["duplicate_rows"]],
        "races_without_exactly_one_summary": [
            r for r in races if r["race_summaries"] != 1],
        "text_problems": {k: scalar(cur, q) for k, q in TEXT_CHECKS.items()},
        "driver_pit_count_mismatches": pit_mismatch,
        "context": {
            "rows_by_type": dict(fetch(cur, """
                SELECT chunk_type, count(*) FROM pitwall_chunks
                GROUP BY chunk_type ORDER BY chunk_type""")),
            "rows_by_season": {str(s): n for s, n in fetch(cur, """
                SELECT season, count(*) FROM pitwall_chunks
                GROUP BY season ORDER BY season""")},
            "rows_by_insert_date": {str(d): n for d, n in fetch(cur, """
                SELECT created_at::date, count(*) FROM pitwall_chunks
                GROUP BY 1 ORDER BY 1""")},
            "embedding_dimensions": {str(d): n for d, n in fetch(cur, """
                SELECT vector_dims(embedding), count(*) FROM pitwall_chunks
                GROUP BY 1 ORDER BY 1""")},
            "race_status_values": {str(v): n for v, n in fetch(cur, """
                SELECT metadata->>'status', count(*) FROM pitwall_chunks
                WHERE chunk_type = 'race' GROUP BY 1 ORDER BY 2 DESC""")},
            # Gaps in the source data, stored as null and described honestly.
            "compound_not_recorded": scalar(cur, """
                SELECT count(*) FROM pitwall_chunks
                WHERE chunk_type IN ('lap', 'stint')
                  AND metadata->>'compound' IS NULL"""),
            "races_marked_wet": scalar(cur, """
                SELECT count(DISTINCT (season, race)) FROM pitwall_chunks
                WHERE chunk_type = 'race_summary' AND metadata->>'was_rain' = 'true'"""),
            "table_size_mb": round(scalar(
                cur, "SELECT pg_total_relation_size('pitwall_chunks')") / 1024**2, 1),
        },
        "races": races,
    }


def find_problems(report):
    problems = [key for key in (
        "missing_races", "unexpected_races", "races_with_duplicates",
        "races_without_exactly_one_summary", "driver_pit_count_mismatches",
    ) if report[key]]
    problems += [k for k, n in report["text_problems"].items() if n]
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True, help="e.g. before, after")
    args = parser.parse_args()

    load_dotenv(ROOT / ".env")
    url = os.getenv("PITWALL_DB_URL")
    if not url:
        print("PITWALL_DB_URL is not set", file=sys.stderr)
        return 2

    try:
        schedule = official_schedule()
        conn = psycopg2.connect(url, connect_timeout=30)
        try:
            # One read-only snapshot, so every count describes the same data.
            conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with conn.cursor() as cur:
                report = run_audit(cur, schedule)
        finally:
            conn.close()
    except Exception as exc:
        # Type only: driver messages can include connection details.
        print(f"Audit could not run: {type(exc).__name__}", file=sys.stderr)
        return 2

    problems = find_problems(report)
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "script": "scripts/audit_data.py",
        "fastf1_version": fastf1.__version__,
        "problems": problems,
        **report,
    }

    out = ROOT / "reports" / f"data_audit_{args.label}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    summary = {k: v for k, v in report.items() if k != "races"}
    print(json.dumps(summary, indent=2, ensure_ascii=True))
    print(f"\nSaved to {out.relative_to(ROOT)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
