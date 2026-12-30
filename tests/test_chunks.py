import json

import pandas as pd
import pytest

import build_chunks as bc


def contents(session, kind):
    return {c["driver"]: c["content"] for c in bc.build_all_chunks(session, 2024)
            if c["chunk_type"] == kind}


@pytest.mark.parametrize("name", ["Great Britain", "Emilia Romagna", True])
def test_race_names_are_refused(name):
    # FastF1 loaded the Austrian GP for "Great Britain". Only rounds are allowed.
    with pytest.raises(TypeError):
        bc.load_race(2024, name)


@pytest.mark.parametrize("seconds, text", [
    (92.608, "01:32.608"), (92, "01:32.000"), (3723.5, "62:03.500")])
def test_lap_times_are_never_cut_off(seconds, text):
    assert bc.format_lap_time(pd.Timedelta(seconds=seconds)) == text


def test_only_finishers_are_described_as_finishing(session):
    race = contents(session, "race")
    assert "HAM finished the 2024 Monaco Grand Prix in P1" in race["HAM"]
    assert "NOR was not classified" in race["NOR"]
    assert race["GAS"].startswith("GAS did not start")


def test_red_flag_changes_are_not_pit_stops(session):
    assert "Total pit stops: 1, plus 1 tire change under a red flag" in \
        contents(session, "race")["HAM"]


def test_retiring_in_the_pits_is_not_a_pit_stop(session):
    assert "Total pit stops: 0." in contents(session, "race")["NOR"]


def test_pit_counts_agree_between_chunk_types(session):
    chunks = bc.build_all_chunks(session, 2024)
    for c in (c for c in chunks if c["chunk_type"] == "race"):
        stops = [p for p in chunks
                 if p["chunk_type"] == "pit_stop" and p["driver"] == c["driver"]]
        assert len(stops) == c["metadata"]["pit_stop_count"], c["driver"]


def test_only_incidents_during_the_race_count(session):
    assert bc.count_incidents(session) == (1, 0, 1)


def test_missing_values_never_reach_the_text(session):
    for c in bc.build_all_chunks(session, 2024):
        assert not any(bad in c["content"] for bad in ("None", "nan", "NaT", "P0 "))
        json.dumps(c["metadata"], allow_nan=False)


@pytest.mark.parametrize("part", ["laps", "weather_data", "track_status"])
def test_partly_loaded_races_are_rejected(session, part):
    setattr(session, part, getattr(session, part).iloc[:0])
    with pytest.raises(bc.IncompleteRaceData):
        bc.validate_session(session)
