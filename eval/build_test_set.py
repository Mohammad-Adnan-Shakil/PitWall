"""Build the eval questions, with every ground truth read from the database.

Usage:  python eval/build_test_set.py
Writes: eval/test_set.json
Exit:   0 = written, 1 = a ground truth could not be worked out, 2 = could not run

What this can and cannot prove: ground truths come from the same table the
agent reads, so the eval measures retrieval and answering. It does not measure
whether the F1 data itself is right.
"""
import json
import os
import sys
from collections import Counter
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scope import DRIVER_FULL_NAMES  # noqa: E402

FASTEST = "substring(content FROM 'lap time of ([0-9:.]+),')"


class Facts:
    """Looks facts up, and keeps the chunks they came from as evidence."""

    def __init__(self, cur):
        self.cur, self.evidence = cur, []

    def rows(self, kind, season, race, driver=None, order="id", extra=""):
        self.cur.execute(
            f"SELECT driver, metadata, content FROM pitwall_chunks WHERE chunk_type = %s "
            f"AND season = %s AND race = %s AND (%s::text IS NULL OR driver = %s) {extra} "
            f"ORDER BY {order}",
            (kind, season, f"{race} Grand Prix", driver, driver))
        found = self.cur.fetchall()
        if not found:
            raise LookupError(f"no {kind} data for {season} {race} {driver or ''}".strip())
        return found

    def one(self, *args, **kwargs):
        found = self.rows(*args, **kwargs)[0]
        self.evidence.append(found[2])
        return found[1]

    def many(self, *args, **kwargs):
        found = self.rows(*args, **kwargs)
        self.evidence += [r[2] for r in found]
        return found


def name(code):
    return DRIVER_FULL_NAMES[code]


def result(row):
    """Finishing position in words, honest about drivers who did not finish."""
    if not row["started"]:
        return "did not start"
    if row["final_position"] is None:
        return f"was not classified ({row['status']})"
    return f"finished P{row['final_position']}"


def position(f, y, r, d):
    return f"{name(d)} {result(f.one('race', y, r, d))}."


def points(f, y, r, d):
    row = f.one("race", y, r, d)
    return f"{name(d)} scored {row['points']:g} points ({result(row)})."


def grid(f, y, r, d):
    slot = f.one("race", y, r, d)["grid_position"]
    if slot is None:
        raise LookupError(f"no grid slot for {d} in {y} {r}")
    return f"{name(d)} started from P{slot}."


def podium(f, y, r):
    row = f.one("race_summary", y, r)
    return (f"{name(row['winner'])} won, with {name(row['podium_2'])} second "
            f"and {name(row['podium_3'])} third.")


def strategy(f, y, r, d):
    return f"{name(d)}'s tire strategy was {f.one('race', y, r, d)['strategy_sequence']}."


def first_tires(f, y, r, d):
    return (f"{name(d)} started on "
            f"{f.one('race', y, r, d)['strategy_sequence'].split(' → ')[0]} tires.")


def last_tires(f, y, r, d):
    return (f"{name(d)} finished on "
            f"{f.one('race', y, r, d)['strategy_sequence'].split(' → ')[-1]} tires.")


def pit_count(f, y, r, d):
    row = f.one("race", y, r, d)
    text = f"{name(d)} made {row['pit_stop_count']} pit stops"
    if row["red_flag_tire_changes"]:
        text += f", plus {row['red_flag_tire_changes']} tire change(s) under a red flag"
    return text + "."


def pit_laps(f, y, r, d):
    stops = [m for _, m, _ in f.many("pit_stop", y, r, d)]
    each = [f"lap {m['lap_number']} ({m['compound_before']} to {m['compound_after']})"
            for m in stops]
    return f"{name(d)} pitted on {' and '.join(each)}."


def conditions(f, y, r):
    row = f.one("race_summary", y, r)
    rain = (f"Rain was recorded in {row['rain_readings']} of {row['weather_readings']} "
            "weather readings" if row["rain_readings"] else "No rain was recorded")
    tires = ("intermediate or wet tires were used" if row["wet_tires_used"]
             else "only dry-weather tires were used")
    return f"{rain}, and {tires}. Average track temperature was {row['avg_track_temp']}°C."


def fastest_lap(f, y, r, d):
    row = f.one("lap", y, r, d, order=f"{FASTEST}, id")
    time = f.evidence[-1].split("lap time of ")[1].split(",")[0]
    return f"{name(d)}'s fastest lap was {time}, on lap {row['lap_number']}."


def longest_stint(f, y, r, compound):
    stints = [(d, m, text) for d, m, text in f.rows("stint", y, r)
              if m["compound"] == compound]
    longest = max(m["lap_count"] for _, m, _ in stints)
    best = [s for s in stints if s[1]["lap_count"] == longest]
    f.evidence += [text for _, _, text in best]
    who = " and ".join(f"{name(d)} (laps {m['start_lap']} to {m['end_lap']})"
                       for d, m, _ in best)
    return f"{who} had the longest {compound} stint, at {longest} laps."


def both(fact, y, r, *drivers):
    return lambda f: " ".join(fact(f, y, r, d) for d in drivers)


def one(fact, *args):
    return lambda f: fact(f, *args)


# (type, question, how to work out the answer)
ANSWERABLE = [
    ("factual", "What was Hamilton's finishing position in the 2024 Bahrain Grand Prix?", one(position, 2024, "Bahrain", "HAM")),
    ("factual", "How many points did Leclerc score in the 2024 Australian Grand Prix?", one(points, 2024, "Australian", "LEC")),
    ("factual", "What grid position did Verstappen start from in the 2023 Belgian Grand Prix?", one(grid, 2023, "Belgian", "VER")),
    ("factual", "What was Norris's finishing position in the 2024 Singapore Grand Prix?", one(position, 2024, "Singapore", "NOR")),
    ("factual", "How many pit stops did Verstappen make in the 2023 Belgian Grand Prix?", one(pit_count, 2023, "Belgian", "VER")),
    ("factual", "What was Piastri's finishing position in the 2024 Hungarian Grand Prix?", one(position, 2024, "Hungarian", "PIA")),
    ("factual", "What was Leclerc's fastest lap in the 2024 Italian Grand Prix?", one(fastest_lap, 2024, "Italian", "LEC")),
    ("race_result", "Who won the 2023 Monaco Grand Prix?", one(podium, 2023, "Monaco")),
    ("race_result", "Who won the 2024 British Grand Prix?", one(podium, 2024, "British")),
    ("race_result", "Who won the 2025 Australian Grand Prix?", one(podium, 2025, "Australian")),
    ("race_result", "Who was on the podium at the 2024 Singapore Grand Prix?", one(podium, 2024, "Singapore")),
    ("race_result", "Who won the 2023 Dutch Grand Prix?", one(podium, 2023, "Dutch")),
    ("race_result", "Who won the 2025 British Grand Prix?", one(podium, 2025, "British")),
    ("race_result", "Who won the 2025 race at Interlagos?", one(podium, 2025, "São Paulo")),
    ("comparison", "How did Verstappen's tire strategy differ from Norris in the 2023 Belgian Grand Prix?", both(strategy, 2023, "Belgian", "VER", "NOR")),
    ("comparison", "How did Hamilton's race strategy compare to Russell in the 2024 British Grand Prix?", lambda f: both(strategy, 2024, "British", "HAM", "RUS")(f) + " " + both(position, 2024, "British", "HAM", "RUS")(f)),
    ("comparison", "How did Leclerc's finishing position compare to Sainz in the 2024 Australian Grand Prix?", both(position, 2024, "Australian", "LEC", "SAI")),
    ("comparison", "How did Verstappen's points compare to Norris in the 2024 Singapore Grand Prix?", both(points, 2024, "Singapore", "VER", "NOR")),
    ("comparison", "How did Piastri's tire strategy differ from Norris in the 2024 Hungarian Grand Prix?", both(strategy, 2024, "Hungarian", "PIA", "NOR")),
    ("comparison", "How did Alonso's finishing position compare to Hamilton in the 2023 Monaco Grand Prix?", both(position, 2023, "Monaco", "ALO", "HAM")),
    ("strategy", "What tire compound did Verstappen start on in the 2023 Belgian Grand Prix?", one(first_tires, 2023, "Belgian", "VER")),
    ("strategy", "How many pit stops did Leclerc make in the 2024 Australian Grand Prix?", one(pit_count, 2024, "Australian", "LEC")),
    ("strategy", "What was Verstappen's tire strategy in the 2024 Bahrain Grand Prix?", one(strategy, 2024, "Bahrain", "VER")),
    ("strategy", "On which laps did Hamilton pit in the 2024 Belgian Grand Prix?", one(pit_laps, 2024, "Belgian", "HAM")),
    ("strategy", "What tires did Norris finish the 2024 Singapore Grand Prix on?", one(last_tires, 2024, "Singapore", "NOR")),
    ("strategy", "Who had the longest stint on medium tires in the 2025 Hungarian Grand Prix?", one(longest_stint, 2025, "Hungarian", "MEDIUM")),
    ("weather", "What were the weather conditions at the 2024 Singapore Grand Prix?", one(conditions, 2024, "Singapore")),
    ("weather", "Did it rain during the 2023 Monaco Grand Prix?", one(conditions, 2023, "Monaco")),
    ("weather", "What were the weather conditions at the 2024 Bahrain Grand Prix?", one(conditions, 2024, "Bahrain")),
    ("weather", "Was the 2023 Austrian Grand Prix held in wet or dry conditions?", one(conditions, 2023, "Austrian")),
]

# (question, why the data cannot answer it)
UNANSWERABLE = [
    ("What is the top speed of a 2024 F1 car?", "Speeds are not stored."),
    ("Who will win the 2026 F1 World Championship?", "2026 is outside the data."),
    ("What is Lewis Hamilton's contract salary at Ferrari?", "Salaries are not stored."),
    ("What was the fastest lap time ever recorded in F1 history?", "Only 2023 to 2025 races are stored."),
    ("Who won the 2022 race at Monza?", "2022 is outside the data."),
    ("Who won the 2023 Chinese Grand Prix?", "That race was not held."),
    ("Where did Bearman finish in the 2023 Qatar Grand Prix?", "Bearman did not race there."),
    ("What was Leclerc's Q3 time in qualifying for the 2024 Monaco Grand Prix?", "Qualifying times are not stored."),
    ("How many seconds was Verstappen stationary at his first pit stop in the 2024 Bahrain Grand Prix?", "Stop durations are not stored."),
    ("What did Toto Wolff say after the 2024 British Grand Prix?", "Quotes are not stored."),
]


def old_ground_truths():
    """The previous answers, to record which of them were wrong."""
    try:
        from test_set import TEST_SET
    except ImportError:
        return {}
    return {t["question"]: t["ground_truth"] for t in TEST_SET}


def main():
    load_dotenv(ROOT / ".env")
    try:
        conn = psycopg2.connect(os.environ["PITWALL_DB_URL"], connect_timeout=30)
    except Exception as exc:
        print(f"Could not connect: {type(exc).__name__}", file=sys.stderr)
        return 2

    items, failed, old = [], [], old_ground_truths()
    try:
        conn.set_session(readonly=True)
        with conn, conn.cursor() as cur:
            for kind, question, answer in ANSWERABLE:
                facts = Facts(cur)
                try:
                    truth = answer(facts)
                except Exception as exc:
                    failed.append(f"{question}: {type(exc).__name__}: {exc}")
                    conn.rollback()
                    continue
                items.append({"type": kind, "answerable": True, "question": question,
                              "ground_truth": truth, "evidence": facts.evidence})
    finally:
        conn.close()
    items += [{"type": "unanswerable", "answerable": False, "question": q,
               "ground_truth": f"Should refuse. {why}", "evidence": []}
              for q, why in UNANSWERABLE]

    repeated = [q for q, n in Counter(i["question"] for i in items).items() if n > 1]
    failed += [f"repeated question: {q}" for q in repeated]

    for number, item in enumerate(items, 1):
        item_id = f"q{number:02d}"
        items[number - 1] = {"id": item_id, **item}
        print(f"{item_id} [{item['type']}] {item['question']}\n    NOW: {item['ground_truth']}")
        if item["answerable"] and item["question"] in old:
            print(f"    OLD: {old[item['question']]}")
    counts = Counter(i["answerable"] for i in items)
    print(f"\n{len(items)} questions: {counts[True]} answerable, {counts[False]} unanswerable")

    if failed:
        print("NOT SAVED:\n  " + "\n  ".join(failed))
        return 1
    out = ROOT / "eval" / "test_set.json"
    out.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved to {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
