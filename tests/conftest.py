"""Shared fixtures. No test may reach a real database or a real LLM."""
import os
from types import SimpleNamespace

import pandas as pd
import psycopg2
import pytest

import llm

TEST_DB = os.getenv("TEST_DATABASE_URL")
real_connect = psycopg2.connect


@pytest.fixture(autouse=True)
def no_real_services(monkeypatch):
    """Your .env points at the live database, so block it outright."""
    def blocked(*_args, **_kwargs):
        raise AssertionError("a test tried to use a real service")

    def test_db_only(url=None, **kwargs):
        if not TEST_DB or url != TEST_DB:
            blocked()
        return real_connect(url, **kwargs)

    monkeypatch.setattr(psycopg2, "connect", test_db_only)
    monkeypatch.setattr(llm, "OpenAI", blocked)


def lap(driver, number, seconds=92.0, stint=1, compound="SOFT", status="1",
        pit_in=False, pit_out=False, position=1, tyre_life=5):
    mark = pd.Timedelta(seconds=1)
    return {
        "Driver": driver, "LapNumber": float(number), "Stint": float(stint),
        "LapTime": pd.Timedelta(seconds=seconds) if seconds else pd.NaT,
        "Compound": compound, "TrackStatus": status,
        "PitInTime": mark if pit_in else pd.NaT,
        "PitOutTime": mark if pit_out else pd.NaT,
        "Position": position, "TyreLife": tyre_life,
        "LapStartTime": pd.Timedelta(minutes=10), "Time": pd.Timedelta(minutes=100),
    }


@pytest.fixture
def session():
    """A small race with the awkward cases that broke the old pipeline."""
    laps = []
    for n in range(1, 21):  # HAM: normal stop on lap 10, red-flag change on lap 15
        stint = 1 if n <= 10 else 2 if n <= 15 else 3
        laps.append(lap("HAM", n, 112 if n == 10 else 92 + 0.1 * n, stint,
                        "SOFT" if stint == 1 else "MEDIUM", "15" if n == 15 else "1",
                        pit_in=n in (10, 15), pit_out=n in (11, 16)))
    laps += [lap("VER", n, compound="HARD", position=2) for n in range(1, 21)]
    # NOR retires in the pits, and his tire and position data are missing
    laps += [lap("NOR", n, compound="nan", pit_in=n == 6, position=float("nan"),
                 tyre_life=float("nan")) for n in range(1, 7)]
    laps += [lap("PER", n, 93, compound="HARD", position=3) for n in range(1, 21)]
    results = pd.DataFrame(
        [("HAM", "1", "Finished", 2, 25.0), ("VER", "2", "Finished", 0, 18.0),
         ("PER", "3", "Lapped", 4, 15.0), ("NOR", "R", "Retired", 1, 0.0),
         ("GAS", "W", "Did not start", 0, 0.0)],
        columns=["Abbreviation", "ClassifiedPosition", "Status", "GridPosition", "Points"])
    minutes = lambda *values: [pd.Timedelta(minutes=m) for m in values]  # noqa: E731
    return SimpleNamespace(
        event={"EventName": "Monaco Grand Prix", "RoundNumber": 8},
        laps=pd.DataFrame(laps), results=results,
        weather_data=pd.DataFrame({"TrackTemp": [30.0, 31.0], "Rainfall": [True, False]}),
        # Safety car before the start and after the finish must not count
        track_status=pd.DataFrame({"Time": minutes(1, 5, 20, 30, 40, 50, 120),
                                   "Status": ["4", "1", "4", "1", "5", "1", "4"]}))


def chunk(chunk_type="race", driver=None, content="VER finished P1", season=2024,
          race="Monaco Grand Prix"):
    return {"chunk_type": chunk_type, "driver": driver, "content": content,
            "season": season, "race": race, "distance": 0.0}
