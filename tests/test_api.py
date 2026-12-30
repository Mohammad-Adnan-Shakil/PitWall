import time

import httpx
import openai
import psycopg2
import pytest
from fastapi.testclient import TestClient

import main
from conftest import chunk
from limits import Limits, client_key

ANSWER = {"answer": "P1", "status": "answered", "question_type": "race_result",
          "retrieval_attempts": 1, "sources": [chunk(driver="VER")],
          "drivers_mentioned": ["VER"]}
SECRET = "postgresql://user:secret@host"


@pytest.fixture
def api(monkeypatch):
    class Agent:
        reply = staticmethod(lambda: ANSWER)

        def invoke(self, _state):
            return self.reply()

    fake = Agent()
    monkeypatch.setattr(main, "pitwall_agent", fake)
    monkeypatch.setattr(main, "limits", Limits(100, 100, 100))
    monkeypatch.setattr(main, "TRUST_CF_HEADER", True)
    monkeypatch.setattr(main, "embed_text", lambda _text: [0.0])
    main.model_ready.clear()
    with TestClient(main.app) as client:
        client.agent = fake
        yield client


def ask(api, question="Who won?", ip="1.1.1.1", **headers):
    return api.post("/query", json={"question": question},
                    headers={"cf-connecting-ip": ip, **headers})


def test_health_is_503_until_everything_is_ready(api, monkeypatch):
    monkeypatch.setattr(main, "database_status", main.Cached(lambda: False, 0))
    assert api.get("/health").status_code == 503
    monkeypatch.setattr(main, "database_status", main.Cached(lambda: True, 0))
    main.model_ready.clear()
    assert api.get("/health").status_code == 503
    main.model_ready.set()
    assert api.get("/health").status_code == 200
    assert api.get("/live").status_code == 200


@pytest.mark.parametrize("question, status", [("  ", 422), ("x" * 301, 422), ("x" * 9000, 413)])
def test_bad_questions_get_a_plain_message(api, question, status):
    response = ask(api, question)
    assert response.status_code == status
    assert isinstance(response.json()["detail"], str)


def test_one_visitor_is_limited_and_cannot_fake_an_address(api, monkeypatch):
    monkeypatch.setattr(main, "limits", Limits(2, 100, 100))
    assert [ask(api).status_code for _ in range(3)] == [200, 200, 429]
    assert ask(api, **{"x-forwarded-for": "9.9.9.9"}).status_code == 429
    assert ask(api, ip="2.2.2.2").status_code == 200


def test_the_daily_total_holds_for_any_number_of_visitors(api, monkeypatch):
    monkeypatch.setattr(main, "limits", Limits(100, 100, 2))
    replies = [ask(api, ip=f"3.3.3.{i}") for i in range(3)]
    assert [r.status_code for r in replies] == [200, 200, 503]
    assert int(replies[2].headers["retry-after"]) > 0


def test_free_refusals_do_not_use_the_daily_quota(api, monkeypatch):
    monkeypatch.setattr(main, "limits", Limits(100, 100, 1))
    api.agent.reply = lambda: {**ANSWER, "status": "refused", "retrieval_attempts": 0}
    assert [ask(api).status_code for _ in range(3)] == [200] * 3


def llm_error(cause):
    error = main.LLMError("LLM call failed")
    error.__cause__ = cause
    return error


REQUEST = httpx.Request("POST", "http://test")
QUOTA = openai.RateLimitError("quota", response=httpx.Response(429, request=REQUEST), body=None)


@pytest.mark.parametrize("error, status", [
    (llm_error(QUOTA), 503), (llm_error(openai.APITimeoutError(REQUEST)), 504),
    (llm_error(RuntimeError()), 502), (psycopg2.OperationalError(SECRET), 503),
    (ValueError(SECRET), 500)])
def test_errors_have_the_right_code_and_leak_nothing(api, error, status):
    def fail():
        raise error

    api.agent.reply = fail
    response = ask(api)
    assert response.status_code == status
    assert "secret" not in response.text


def test_slow_questions_time_out_and_free_their_slot(api, monkeypatch):
    monkeypatch.setattr(main, "QUERY_TIMEOUT_SEC", 0.05)
    api.agent.reply = lambda: time.sleep(0.4) or ANSWER
    assert ask(api).status_code == 504
    deadline = time.time() + 5
    while main.running and time.time() < deadline:
        time.sleep(0.05)
    assert main.running == 0


def test_visitor_keys():
    assert client_key("2001:db8:1:2::1") == client_key("2001:db8:1:2::ffff")
    assert client_key("::ffff:1.2.3.4") == "1.2.3.4"
    assert client_key("junk") == "unknown"


def test_limits_reset_at_midnight_utc():
    now = [0]
    limits = Limits(5, 1, 5, clock=lambda: now[0])
    limits.take("a")
    now[0] = 86_400
    limits.take("a")
