import json

import pytest

import run_eval as ev

ITEMS = [
    {"id": "q1", "type": "factual", "answerable": True, "question": "a", "ground_truth": "A"},
    {"id": "q2", "type": "factual", "answerable": True, "question": "b", "ground_truth": "B"},
    {"id": "q3", "type": "unanswerable", "answerable": False, "question": "c",
     "ground_truth": "Should refuse."},
]


def answer(status="answered"):
    return {"answer": "x", "status": status, "contexts": ["c"], "seconds": 1.0}


def verdict(refused=False, correct=True, unsupported=()):
    return {"refused": refused, "correct": correct,
            "unsupported_claims": list(unsupported), "reason": "r"}


@pytest.mark.parametrize("item, status, judged, expected", [
    (ITEMS[0], "answered", verdict(), "correct"),
    (ITEMS[0], "answered", verdict(correct=False), "wrong"),
    (ITEMS[0], "refused", verdict(), "false_refusal"),
    (ITEMS[0], "answered", verdict(refused=True), "false_refusal"),
    (ITEMS[2], "refused", verdict(), "correct_refusal"),
    (ITEMS[2], "answered", verdict(correct=True), "answered_unanswerable"),
])
def test_outcomes(item, status, judged, expected):
    assert ev.outcome(item, answer(status), judged) == expected


def test_both_systems_are_scored_on_the_same_questions():
    keys = [f"{s}:{i['id']}" for s in ev.SYSTEMS for i in ITEMS]
    answers = {k: answer() for k in keys}
    verdicts = {k: verdict() for k in keys}
    answers["agentic:q3"] = answer("refused")
    verdicts["naive:q2"] = verdict(correct=False, unsupported=["made up"])
    summary, rows = ev.aggregate(ITEMS, answers, verdicts)

    assert (summary["naive"]["correct"]["count"], summary["naive"]["correct"]["of"]) == (1, 2)
    assert (summary["agentic"]["correct"]["count"], summary["agentic"]["correct"]["of"]) == (2, 2)
    assert summary["agentic"]["correct_refusal"]["rate"] == 1.0
    assert summary["naive"]["correct_refusal"]["rate"] == 0.0
    assert summary["naive"]["answers_fully_supported"]["count"] == 2
    assert summary["agentic"]["answers_fully_supported"]["of"] == 2  # refusals left out
    assert len(rows) == 6


def test_a_missing_answer_cannot_be_skipped():
    keys = [f"{s}:{i['id']}" for s in ev.SYSTEMS for i in ITEMS]
    answers = {k: answer() for k in keys[:-1]}
    with pytest.raises(KeyError):
        ev.aggregate(ITEMS, answers, {k: verdict() for k in keys})


def test_an_unreadable_verdict_is_an_error_not_a_zero(monkeypatch):
    for reply in ('{"refused": "maybe"}', "not json"):
        monkeypatch.setattr(ev, "ask_judge", lambda _prompt, r=reply: r)
        with pytest.raises(ValueError):
            ev.judge(ITEMS[0], answer())


def test_rates_carry_an_interval():
    assert ev.rate(0, 0)["rate"] is None
    assert ev.rate(3, 3) == {"count": 3, "of": 3, "rate": 1.0, "ci95": [0.438, 1]}


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    test_set = tmp_path / "test_set.json"
    test_set.write_text(json.dumps(ITEMS), encoding="utf-8")
    for name, value in {"ROOT": tmp_path, "EVAL": tmp_path, "RUNS": tmp_path / "runs",
                        "TEST_SET": test_set, "WAITS_SEC": (), "JUDGE_PAUSE_SEC": 0,
                        "fingerprint": lambda: {"v": 1}}.items():
        monkeypatch.setattr(ev, name, value)
    for key in ("OPENROUTER_API_KEY", "GOOGLE_API_KEY", "PITWALL_DB_URL"):
        monkeypatch.setenv(key, "x")
    monkeypatch.setattr("sys.argv", ["run_eval.py"])
    monkeypatch.setattr(ev, "judge", lambda _item, _result: verdict())
    return tmp_path


def test_no_scores_until_every_question_is_done(workspace, monkeypatch):
    done, budget = [], [4]

    def limited(system, question):
        if len(done) >= budget[0]:
            raise RuntimeError("daily quota")
        done.append((system, question))
        return answer()

    monkeypatch.setattr(ev, "answer", limited)
    assert ev.main() == 1
    assert not (workspace / "eval_results.json").exists()

    budget[0] = 99
    assert ev.main() == 0
    assert len(done) == len(set(done)) == 6  # resumed, nothing asked twice
    assert json.loads((workspace / "eval_results.json").read_text(
        encoding="utf-8"))["errors"] == 0


def test_results_from_different_code_are_never_mixed(workspace, monkeypatch):
    monkeypatch.setattr(ev, "answer", lambda *_: answer())
    assert ev.main() == 0
    monkeypatch.setattr(ev, "fingerprint", lambda: {"v": 2})
    with pytest.raises(SystemExit):
        ev.main()
