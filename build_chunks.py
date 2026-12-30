"""Turn one F1 race into text chunks, and embed them.

This module never touches the database. Preview a race without storing it:

    python build_chunks.py --season 2024 --round 12
"""
import argparse
import re
from pathlib import Path

import fastf1
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
EMBED_MODEL = "BAAI/bge-small-en-v1.5"

GREEN = "1"
SAFETY_CAR = "4"
RED_FLAG = "5"
VIRTUAL_SC = "6"
MIN_CLEAN_LAPS = 5          # fewest clean laps needed to state a pace trend
SLOW_LAP_CUTOFF = 1.07      # ignore laps slower than 107% of the stint median
STEADY_SEC_PER_LAP = 0.05   # trends smaller than this are called steady

NO_COMPOUND = {"", "none", "nan", "unknown", "test_unknown"}
DID_NOT_START = {"did not start", "withdrew", "did not qualify"}
RAN_TO_FINISH = re.compile(r"^(finished|lapped|\+\d+ laps?)$", re.IGNORECASE)


class IncompleteRaceData(RuntimeError):
    """FastF1 returned a race with data missing, so it must not be stored."""


# ---------------------------------------------------------------- loading

def load_race(season, round_number):
    """Load a race by round number. Names are refused: FastF1 guesses them."""
    if isinstance(round_number, bool) or not isinstance(round_number, (int, np.integer)):
        raise TypeError("load_race needs a round number, not a race name")

    cache = ROOT / "cache"
    cache.mkdir(exist_ok=True)
    fastf1.Cache.enable_cache(str(cache))

    session = fastf1.get_session(season, int(round_number), "R")
    if int(session.event["RoundNumber"]) != int(round_number):
        raise IncompleteRaceData(
            f"asked for round {round_number}, got {session.event['EventName']}")
    session.load(telemetry=False, weather=True, messages=True)
    validate_session(session)
    return session


def validate_session(session):
    """FastF1 only logs a warning when a source fails, so check every part."""
    problems = []
    for name in ("laps", "results", "weather_data", "track_status"):
        try:
            if len(getattr(session, name)) == 0:
                problems.append(f"{name} is empty")
        except Exception as exc:
            problems.append(f"{name} not loaded ({type(exc).__name__})")

    if not problems:
        results = session.results
        if (results["Status"].fillna("").astype(str).str.strip() == "").any():
            problems.append("results have no status for some drivers")
        classified = {classified_position(r) for _, r in results.iterrows()}
        if not {1, 2, 3} <= classified:
            problems.append("results have no complete podium")
        if session.laps["LapTime"].notna().sum() == 0:
            problems.append("no lap has a lap time")

    if problems:
        raise IncompleteRaceData("; ".join(problems))


# ---------------------------------------------------------------- helpers

def format_lap_time(lap_time):
    """MM:SS.mmm. Laps over an hour keep counting minutes (62:03.500)."""
    total_ms = int(round(lap_time.total_seconds() * 1000))
    minutes, ms = divmod(total_ms, 60_000)
    return f"{minutes:02d}:{ms // 1000:02d}.{ms % 1000:03d}"


def int_or_none(value):
    return None if pd.isna(value) else int(value)


def clean_compound(value):
    if pd.isna(value) or str(value).strip().lower() in NO_COMPOUND:
        return None
    return str(value).strip()


def classified_position(result):
    """Official classified position, or None (retired, disqualified, ...)."""
    text = str(result["ClassifiedPosition"]).strip()
    try:
        number = float(text)
    except ValueError:
        return None
    return int(number) if number == number and number >= 1 else None


def make_chunk(chunk_type, season, race, driver, content, metadata):
    return {
        "chunk_type": chunk_type, "season": season, "race": race,
        "driver": driver, "content": content, "metadata": metadata,
    }


def plural(count, word):
    return f"{count} {word}" + ("" if count == 1 else "s")


# ---------------------------------------------------------------- laps

def build_lap_chunks(session, season):
    race = session.event["EventName"]
    chunks = []
    for _, lap in session.laps.iterrows():
        if pd.isna(lap["LapTime"]):
            continue

        driver = lap["Driver"]
        lap_number = int(lap["LapNumber"])
        position = int_or_none(lap["Position"])
        compound = clean_compound(lap["Compound"])
        tyre_life = int_or_none(lap["TyreLife"])
        track_status = None if pd.isna(lap["TrackStatus"]) else str(lap["TrackStatus"])

        text = f"On lap {lap_number} of the {season} {race}, {driver} "
        text += f"was running in P{position} with" if position else "set"
        text += f" a lap time of {format_lap_time(lap['LapTime'])}"
        if compound:
            text += f", on {compound} tires"
            if tyre_life is not None:
                text += f" ({plural(tyre_life, 'lap')} old)"
        else:
            text += ", tire compound not recorded"
        text += "."
        if track_status:
            text += f" Track status code: {track_status}."
            if RED_FLAG in track_status:
                text += (" The race was red-flagged during this lap, so the lap "
                         "time may include the stoppage.")

        chunks.append(make_chunk("lap", season, race, driver, text, {
            "lap_number": lap_number, "position": position,
            "compound": compound, "tyre_life": tyre_life,
        }))
    return chunks


# ---------------------------------------------------------------- stints

def clean_laps(laps):
    """Representative laps: green flag, no pit entry or exit, not lap 1."""
    clean = laps[
        laps["LapTime"].notna()
        & laps["PitInTime"].isna()
        & laps["PitOutTime"].isna()
        & (laps["TrackStatus"].astype(str) == GREEN)
        & (laps["LapNumber"] > 1)
    ]
    if clean.empty:
        return clean
    seconds = clean["LapTime"].dt.total_seconds()
    return clean[seconds <= seconds.median() * SLOW_LAP_CUTOFF]


def build_stint_chunks(session, season):
    race = session.event["EventName"]
    chunks = []
    for (driver, stint), laps in session.laps.groupby(["Driver", "Stint"]):
        if len(laps) < 2:
            continue
        laps = laps.sort_values("LapNumber")
        start_lap = int(laps["LapNumber"].iloc[0])
        end_lap = int(laps["LapNumber"].iloc[-1])
        compound = clean_compound(laps["Compound"].iloc[0])

        clean = clean_laps(laps)
        average = trend = None
        if len(clean) >= MIN_CLEAN_LAPS:
            seconds = clean["LapTime"].dt.total_seconds().to_numpy(dtype=float)
            numbers = clean["LapNumber"].to_numpy(dtype=float)
            average = round(float(seconds.mean()), 3)
            trend = round(float(np.polyfit(numbers, seconds, 1)[0]), 3)

        tires = f"{compound} tires" if compound else "tires of an unrecorded compound"
        text = (
            f"In the {season} {race}, {driver} ran a stint on {tires} "
            f"from lap {start_lap} to lap {end_lap} ({len(laps)} laps). "
        )
        if average is None:
            text += "Too few clean green-flag laps to state a pace trend."
        else:
            text += (
                f"Average lap time over {len(clean)} clean green-flag laps was "
                f"{format_lap_time(pd.Timedelta(seconds=average))}, with lap times "
            )
            if trend > STEADY_SEC_PER_LAP:
                text += f"getting slower by about {trend:.2f} seconds per lap"
            elif trend < -STEADY_SEC_PER_LAP:
                text += f"getting faster by about {-trend:.2f} seconds per lap"
            else:
                text += "holding steady"
            text += " (not corrected for fuel load)."

        chunks.append(make_chunk("stint", season, race, driver, text, {
            "stint_number": int(stint), "compound": compound,
            "start_lap": start_lap, "end_lap": end_lap, "lap_count": len(laps),
            "clean_lap_count": len(clean), "avg_lap_time_sec": average,
            "pace_trend_sec_per_lap": trend,
        }))
    return chunks


# ---------------------------------------------------------------- pit stops

def pit_visits(driver_laps):
    """Pit visits the driver came back out from.

    A pit entry with no later lap is a retirement (or the end of the race).
    A visit on a lap that was red-flagged is marked, because tires can be
    changed for free then. If a driver pitted normally moments before the red
    flag on that same lap, it is marked too: lap data cannot separate them.
    """
    laps = driver_laps.sort_values("LapNumber")
    visits = []
    for i in range(len(laps) - 1):
        lap, following = laps.iloc[i], laps.iloc[i + 1]
        if pd.isna(lap["PitInTime"]):
            continue
        stints = (lap["Stint"], following["Stint"])
        visits.append({
            "lap": int(lap["LapNumber"]),
            "before": clean_compound(lap["Compound"]),
            "after": clean_compound(following["Compound"]),
            "tires_changed": bool(
                not any(pd.isna(s) for s in stints) and stints[0] != stints[1]),
            "red_flag": RED_FLAG in str(lap["TrackStatus"]),
        })
    return visits


def build_pit_stop_chunks(session, season):
    race = session.event["EventName"]
    chunks = []
    for driver, laps in session.laps.groupby("Driver"):
        for visit in pit_visits(laps):
            if visit["red_flag"]:
                continue
            before, after = visit["before"], visit["after"]
            text = f"{driver} pitted on lap {visit['lap']} of the {season} {race}, "
            if not visit["tires_changed"]:
                text += "with no tire change recorded."
            elif before and after and before != after:
                text += f"changing from {before} to {after} tires."
            elif after:
                text += f"changing to another set of {after} tires."
            else:
                text += "changing tires (compound not recorded)."
            chunks.append(make_chunk("pit_stop", season, race, driver, text, {
                "lap_number": visit["lap"], "compound_before": before,
                "compound_after": after, "tires_changed": visit["tires_changed"],
            }))
    return chunks


# ---------------------------------------------------------------- results

def build_race_chunks(session, season):
    race = session.event["EventName"]
    chunks = []
    for _, row in session.results.iterrows():
        driver = row["Abbreviation"]
        status = str(row["Status"]).strip()
        position = classified_position(row)
        grid = int_or_none(row["GridPosition"])
        points = 0.0 if pd.isna(row["Points"]) else float(row["Points"])
        started = status.lower() not in DID_NOT_START

        laps = session.laps[session.laps["Driver"] == driver]
        visits = pit_visits(laps)
        stops = sum(not v["red_flag"] for v in visits)
        red_flag_changes = sum(1 for v in visits if v["red_flag"] and v["tires_changed"])
        compounds = [
            clean_compound(c) for c in
            laps.sort_values("LapNumber").groupby("Stint")["Compound"].first()
        ]
        strategy = " → ".join(c or "unrecorded" for c in compounds) or None

        if not started:
            text = f"{driver} did not start the {season} {race}. Race status: {status}."
        else:
            if position and RAN_TO_FINISH.match(status):
                text = f"{driver} finished the {season} {race} in P{position}"
            elif position:
                text = (f"{driver} was classified P{position} in the {season} {race} "
                        f"without running to the finish")
            else:
                text = f"{driver} was not classified in the {season} {race}"
            if grid:
                text += f", starting from P{grid} on the grid"
            else:
                text += ", with no grid slot recorded (usually a pit-lane start)"
            text += (f", scoring {points:g} {'point' if points == 1 else 'points'}. Race status: {status}. "
                     f"Tire strategy: {strategy or 'not recorded'}. "
                     f"Total pit stops: {stops}")
            if red_flag_changes:
                text += f", plus {plural(red_flag_changes, 'tire change')} under a red flag"
            text += "."

        chunks.append(make_chunk("race", season, race, driver, text, {
            "final_position": position, "grid_position": grid or None,
            "points": points, "status": status, "started": started,
            "strategy_sequence": strategy, "pit_stop_count": stops,
            "red_flag_tire_changes": red_flag_changes,
        }))
    return chunks


# ---------------------------------------------------------------- summary

def count_incidents(session):
    """Safety car, virtual safety car and red flag periods during the race.

    Counted from the track status feed. Race control messages are not used:
    they can omit a deployment that the track status shows.
    """
    start = session.laps["LapStartTime"].min()
    end = session.laps["Time"].max()
    status = session.track_status.sort_values("Time")
    codes = status["Status"].astype(str)
    began = codes[codes != codes.shift()]
    times = status.loc[began.index, "Time"]
    during = began[(times >= start) & (times <= end)]
    return tuple(int((during == code).sum()) for code in (SAFETY_CAR, VIRTUAL_SC, RED_FLAG))


def build_race_summary_chunk(session, season):
    race = session.event["EventName"]
    by_position = {
        classified_position(r): r["Abbreviation"]
        for _, r in session.results.iterrows() if classified_position(r)
    }
    winner, second, third = by_position[1], by_position[2], by_position[3]

    weather = session.weather_data
    track_temp = round(float(weather["TrackTemp"].mean()), 1)
    raining = weather["Rainfall"].astype(bool)
    rain_readings, readings = int(raining.sum()), len(raining)
    wet_tires = bool(session.laps["Compound"].isin(["INTERMEDIATE", "WET"]).any())
    safety_cars, virtual, red_flags = count_incidents(session)

    if rain_readings:
        rain = f"rain was recorded in {rain_readings} of {readings} weather readings"
    else:
        rain = "no rain was recorded"
    tires = ("intermediate or wet tires were used" if wet_tires
             else "only dry-weather tires were used")

    text = (
        f"The {season} {race} was won by {winner}, with {second} in P2 and "
        f"{third} in P3. Weather: {rain}, {tires}, average track temperature "
        f"{track_temp:.1f}°C. The race had {plural(safety_cars, 'safety car period')}, "
        f"{plural(virtual, 'virtual safety car period')} and "
        f"{plural(red_flags, 'red flag')}."
    )
    return make_chunk("race_summary", season, race, None, text, {
        "winner": winner, "podium_2": second, "podium_3": third,
        "avg_track_temp": track_temp, "was_rain": rain_readings > 0,
        "rain_readings": rain_readings, "weather_readings": readings, "wet_tires_used": wet_tires,
        "safety_car_count": safety_cars, "virtual_safety_car_count": virtual,
        "red_flag_count": red_flags,
    })


def build_all_chunks(session, season):
    return [
        *build_lap_chunks(session, season),
        *build_stint_chunks(session, season),
        *build_pit_stop_chunks(session, season),
        *build_race_chunks(session, season),
        build_race_summary_chunk(session, season),
    ]


# ---------------------------------------------------------------- embedding

_embed_model = None


def get_embed_model():
    global _embed_model
    if _embed_model is None:
        from fastembed import TextEmbedding
        _embed_model = TextEmbedding(EMBED_MODEL)
    return _embed_model


def embed_chunks(chunks):
    vectors = get_embed_model().embed([c["content"] for c in chunks])
    for chunk, vector in zip(chunks, vectors, strict=True):
        chunk["embedding"] = vector.tolist()
    return chunks


# ---------------------------------------------------------------- preview

def preview(season, round_number):
    session = load_race(season, round_number)
    chunks = build_all_chunks(session, season)
    by_type = {}
    for chunk in chunks:
        by_type.setdefault(chunk["chunk_type"], []).append(chunk["content"])

    print(f"=== {season} round {round_number}: {session.event['EventName']}")
    print("counts:", {k: len(v) for k, v in by_type.items()}, "total:", len(chunks))
    for kind in ("race_summary", "race"):
        print(f"--- {kind} (all)")
        print("\n".join(by_type[kind]))
    for kind in ("pit_stop", "stint", "lap"):
        print(f"--- {kind} (first 4)")
        print("\n".join(by_type.get(kind, [])[:4]))

    print("--- raw track status feed behind the incident counts")
    print(session.track_status.to_string(index=False))
    print("Nothing was stored.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Preview one race. Stores nothing.")
    parser.add_argument("--season", type=int, required=True)
    parser.add_argument("--round", type=int, required=True)
    options = parser.parse_args()
    preview(options.season, options.round)
