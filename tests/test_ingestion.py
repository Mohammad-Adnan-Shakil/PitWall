import json
from pathlib import Path

import pandas as pd
import psycopg2
import pytest

import ingest_season as ingest
from build_chunks import IncompleteRaceData, build_all_chunks
from conftest import TEST_DB

ROOT = Path(__file__).resolve().parent.parent
needs_db = pytest.mark.skipif(
    not TEST_DB, reason="set TEST_DATABASE_URL to an empty Postgres with pgvector")


def with_vectors(chunks, size=384):
    return [{**c, "embedding": [0.1] * size} for c in chunks]


# ------------------------------------------------------------ no database

def test_rounds_come_from_the_official_schedule(monkeypatch):
    monkeypatch.setattr(ingest.fastf1, "get_event_schedule", lambda *a, **k: pd.DataFrame(
        {"RoundNumber": [1, 2], "EventName": ["Bahrain Grand Prix", "British Grand Prix"]}))
    assert ingest.season_rounds(2024) == [(1, "Bahrain Grand Prix"), (2, "British Grand Prix")]
    with pytest.raises(RuntimeError):
        ingest.season_rounds(2024, only_rounds=[99])


def test_bad_chunks_are_refused(session):
    good = build_all_chunks(session, 2024)
    race = "Monaco Grand Prix"
    ingest.check_chunks(good, 2024, race)
    for bad in (good + [good[0]], good[:-1], good + [{**good[0], "race": "Other"}],
                good + [{**good[0], "content": "running in PNone"}]):
        with pytest.raises(ValueError):
            ingest.check_chunks(bad, 2024, race)


def test_loading_the_wrong_race_is_an_error(session, monkeypatch):
    monkeypatch.setattr(ingest, "load_race", lambda *_: session)
    with pytest.raises(RuntimeError, match="expected British"):
        ingest.process_race(2024, 12, "British Grand Prix", None)


def test_a_failed_race_fails_the_run(session, monkeypatch, tmp_path, capsys):
    def load(_season, number):
        if number == 2:
            raise IncompleteRaceData("weather_data is empty")
        return session

    monkeypatch.setattr(ingest, "load_race", load)
    monkeypatch.setattr(ingest, "season_rounds", lambda *_: [
        (1, "Monaco Grand Prix"), (2, "British Grand Prix")])
    monkeypatch.setattr(ingest, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["ingest_season.py", "--seasons", "2024"])

    assert ingest.main() == 1
    report = json.loads((tmp_path / "reports/ingest_check.json").read_text(encoding="utf-8"))
    assert (report["races_ok"], report["races_failed"]) == (1, 1)
    assert "INCOMPLETE" in capsys.readouterr().out


# ------------------------------------------------------------ real Postgres

@pytest.fixture
def db():
    conn = psycopg2.connect(TEST_DB)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass('pitwall_chunks')")
        if cur.fetchone()[0]:
            cur.execute("SELECT count(*) FROM pitwall_chunks")
            if cur.fetchone()[0]:
                pytest.exit("TEST_DATABASE_URL has data in it. Use an empty database.")
        cur.execute((ROOT / "schema.sql").read_text(encoding="utf-8"))
    yield conn
    conn.rollback()
    with conn, conn.cursor() as cur:
        cur.execute("TRUNCATE pitwall_chunks")
    conn.close()


def count(conn, race="Monaco Grand Prix"):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM pitwall_chunks WHERE race = %s", (race,))
        return cur.fetchone()[0]


@needs_db
def test_ingesting_twice_adds_nothing(session, db):
    chunks = with_vectors(build_all_chunks(session, 2024))
    assert ingest.replace_race(db, 2024, "Monaco Grand Prix", chunks) == 0
    assert ingest.replace_race(db, 2024, "Monaco Grand Prix", chunks) == len(chunks)
    assert count(db) == len(chunks)


@needs_db
def test_a_failed_insert_keeps_the_old_rows(session, db):
    chunks = build_all_chunks(session, 2024)
    ingest.replace_race(db, 2024, "Monaco Grand Prix", with_vectors(chunks))
    with pytest.raises(psycopg2.Error):
        ingest.replace_race(db, 2024, "Monaco Grand Prix", with_vectors(chunks, size=3))
    assert count(db) == len(chunks)


@needs_db
def test_the_database_rejects_duplicates(session, db):
    chunks = with_vectors(build_all_chunks(session, 2024))
    with pytest.raises(psycopg2.errors.UniqueViolation):
        ingest.replace_race(db, 2024, "Monaco Grand Prix", chunks + chunks[:1])
    assert count(db) == 0


@needs_db
def test_a_dropped_connection_is_retried(session, db, monkeypatch):
    chunks = with_vectors(build_all_chunks(session, 2024))
    real, calls = ingest.replace_race, []

    def flaky(*args):
        calls.append(1)
        if len(calls) == 1:
            raise psycopg2.OperationalError("dropped")
        return real(*args)

    monkeypatch.setattr(ingest, "replace_race", flaky)
    monkeypatch.setattr(ingest, "RETRY_WAIT_SEC", 0)
    ingest.store_with_retry(TEST_DB, 2024, "Monaco Grand Prix", chunks)
    assert (len(calls), count(db)) == (2, len(chunks))
