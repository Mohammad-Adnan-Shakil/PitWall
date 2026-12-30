import pytest

import agent
from conftest import chunk
from scope import DRIVER_FULL_NAMES, DRIVER_NAMES, parse_question, scope_problem

COVERAGE = frozenset({(2024, "Monaco Grand Prix"), (2025, "British Grand Prix"),
                      (2023, "Monaco Grand Prix")})
QUESTION = "Where did Verstappen finish in the 2024 Monaco Grand Prix?"


# ------------------------------------------------------------ understanding

@pytest.mark.parametrize("question, race", [
    ("Who won the 2024 Azerbaijan Grand Prix?", "Azerbaijan Grand Prix"),
    ("Who won at Silverstone in 2025?", "British Grand Prix"),
    ("Who won the 2024 Brazilian GP?", "São Paulo Grand Prix"),
    ("Who won the 2024 Sao Paulo Grand Prix?", "São Paulo Grand Prix"),
    ("Who won the 2024 Austrian Grand Prix?", "Austrian Grand Prix"),
])
def test_races_the_old_parser_missed(question, race):
    assert parse_question(question).races == [race]


@pytest.mark.parametrize("question", [
    "Which driver had the longest stint?", "How many laps per stint?",
    "Tell us about the British driver"])
def test_ordinary_words_are_not_drivers_or_races(question):
    scope = parse_question(question)
    assert (scope.drivers, scope.races) == ([], [])


def test_every_driver_has_a_full_name():
    assert set(DRIVER_NAMES) == set(DRIVER_FULL_NAMES)


@pytest.mark.parametrize("question, reason", [
    ("Who won the 2021 Monaco Grand Prix?", "not 2021"),
    ("Who won the 2023 British Grand Prix?", "no 2023 British"),
    ("What is the capital of France?", "could not tell"),
])
def test_questions_outside_the_data(question, reason):
    assert reason in scope_problem(parse_question(question), COVERAGE)


# ------------------------------------------------------------ routes

@pytest.fixture
def run(monkeypatch):
    """Run the real graph with scripted LLM replies and stored chunks."""
    def start(question, replies, found=(chunk(driver="VER"),), searched=()):
        calls = {"llm": 0, "lookup": 0, "search": 0}
        replies = list(replies)

        def complete(*_args, **_kwargs):
            calls["llm"] += 1
            return replies.pop(0)

        def lookup(*_args, **_kwargs):
            calls["lookup"] += 1
            return list(found)

        def search(*_args, **_kwargs):
            calls["search"] += 1
            return list(searched)

        monkeypatch.setattr(agent, "complete", complete)
        monkeypatch.setattr(agent, "lookup", lookup)
        monkeypatch.setattr(agent, "search", search)
        monkeypatch.setattr(agent, "coverage", lambda: COVERAGE)
        return agent.pitwall_agent.invoke({"question": question}), calls
    return start


def assert_refused(state):
    assert state["status"] == "refused"
    assert state["answer"].startswith("I can't answer that.")
    assert state["sources"] == []


def test_a_supported_answer_is_returned(run):
    state, calls = run(QUESTION, ["Verstappen finished P1.", "FAITHFUL"])
    assert (state["status"], state["answer"]) == ("answered", "Verstappen finished P1.")
    assert calls["llm"] == 2


def test_out_of_scope_is_refused_without_any_llm_call(run):
    state, calls = run("Who won in 2019?", [])
    assert_refused(state)
    assert calls == {"llm": 0, "lookup": 0, "search": 0}


def test_thin_context_is_refused_after_two_retrievals(run):
    state, calls = run(QUESTION, [], found=())
    assert_refused(state)
    assert (state["retrieval_attempts"], calls["search"], calls["llm"]) == (2, 1, 0)


def test_a_missing_driver_is_refused(run):
    state, _ = run(QUESTION, [], found=[chunk(driver="HAM")])
    assert_refused(state)
    assert "VER" in state["refusal_reason"]


def test_when_the_model_lacks_context_it_searches_then_refuses(run):
    state, calls = run(QUESTION, [agent.NO_ANSWER, agent.NO_ANSWER])
    assert_refused(state)
    assert (calls["search"], calls["llm"]) == (1, 2)


def test_the_second_search_can_rescue_an_answer(run):
    state, _ = run(QUESTION, [agent.NO_ANSWER, "P1", "FAITHFUL"])
    assert (state["status"], state["retrieval_attempts"]) == ("answered", 2)


def test_unsupported_answers_are_blocked(run):
    state, _ = run(QUESTION, ["Verstappen crashed.", "UNFAITHFUL: he did not crash"])
    assert_refused(state)
    assert "crashed" not in state["answer"]


def test_an_unreadable_check_is_labelled_not_trusted(run):
    state, _ = run(QUESTION, ["Verstappen finished P1.", "I think so?"])
    assert state["status"] == "unverified"
    assert state["answer"].startswith("[Not verified")
