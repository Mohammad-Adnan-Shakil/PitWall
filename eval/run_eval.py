"""Compare the agent with naive RAG on the same questions.

    python eval/run_eval.py            continue where the last run stopped
    python eval/run_eval.py --limit 3  only the first 3 questions, no scores saved
    python eval/run_eval.py --fresh    delete saved progress and start again

Every answer and verdict is saved as soon as it exists, so a daily quota only
pauses the run. Scores are written only when both systems have an answer and a
verdict for every question. Until then no score is saved.

The judge is an LLM (Gemini), a different model from the one that answers. It
is not RAGAS. Whether the agent refused is read from its status, not judged.

Writes: eval/runs/answers.json, eval/runs/verdicts.json, eval/eval_results.json
Exit:   0 = complete, 1 = unfinished, run it again, 2 = could not start
"""
import argparse
import hashlib
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

import llm  # noqa: E402
from agent import pitwall_agent  # noqa: E402
from generate import answer_question  # noqa: E402
from scope import DRIVER_FULL_NAMES  # noqa: E402

EVAL = ROOT / "eval"
RUNS = EVAL / "runs"
TEST_SET = EVAL / "test_set.json"
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "gemini-3.5-flash-lite")
SYSTEMS = ("naive", "agentic")
WAITS_SEC = (20, 60)          # waits between attempts, then the run pauses
JUDGE_PAUSE_SEC = 4
# A change to any of these makes saved answers out of date.
CODE = ("agent.py", "generate.py", "retrieval.py", "scope.py", "llm.py",
        "eval/run_eval.py")

JUDGE_PROMPT = """You are grading an F1 data assistant.

Driver codes: {names}

Question: {question}
Correct answer: {truth}

Context the assistant was given:
{context}

Assistant's answer:
{answer}

Fill in:
- refused: true if the assistant said it cannot answer, or that the information is missing, instead of answering.
- correct: true only if the answer to the question asked agrees with the correct answer. Extra correct detail is fine, and it need not repeat details of the correct answer that the question did not ask for. A wrong or missing key fact is false. If refused, false.
- unsupported_claims: every factual claim in the answer that the context does not support. Correct counting, comparing and combining of context facts is supported. Knowing which driver a code means, or which race a circuit hosts, is supported. Empty list if there are none.
- reason: one short sentence."""


class Paused(RuntimeError):
    """A quota or outage outlasted the retries."""


def sha(path):
    # Ignore line endings, so a Windows checkout has the same fingerprint.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:16]


def fingerprint():
    return {"answer_model": llm.MODEL, "judge_model": JUDGE_MODEL,
            "test_set": sha(TEST_SET), "code": {f: sha(ROOT / f) for f in CODE}}


def load(name, config):
    path = RUNS / name
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    if saved["config"] != config:
        raise SystemExit("Saved progress came from different code, questions or models. "
                         "Mixing them would make the scores invalid. Use --fresh.")
    return saved["items"]


def save(name, config, items):
    RUNS.mkdir(parents=True, exist_ok=True)
    temp = RUNS / f"{name}.tmp"
    temp.write_text(json.dumps({"config": config, "items": items}, indent=1,
                               ensure_ascii=False), encoding="utf-8")
    temp.replace(RUNS / name)


def with_retries(call, what):
    for wait in (*WAITS_SEC, None):
        try:
            return call()
        except Exception as exc:
            cause = exc.__cause__ or exc
            detail = f"{type(cause).__name__}: {str(cause)[:300]}"
            if wait is None:
                raise Paused(f"{what}: {detail}") from exc
            print(f"    {what} failed, waiting {wait}s ({detail[:120]})", flush=True)
            time.sleep(wait)


# ---------------------------------------------------------------- answering

def contexts(chunks):
    """What the model saw, including notes such as "PIA's fastest lap"."""
    return [f"({c['note']}) {c['content']}" if c.get("note") else c["content"]
            for c in chunks]


def answer(system, question):
    start = time.perf_counter()
    if system == "naive":
        out = answer_question(question)
        extra = {"status": "answered", "contexts": contexts(out["sources"])}
    else:
        out = pitwall_agent.invoke({"question": question})
        extra = {"status": out["status"], "refusal_reason": out["refusal_reason"],
                 "retrieval_attempts": out["retrieval_attempts"],
                 "draft": out["draft"], "check_verdict": out["check_verdict"],
                 "contexts": contexts(out["sources"])}
    return {"answer": out["answer"], **extra,
            "seconds": round(time.perf_counter() - start, 1)}


# ---------------------------------------------------------------- judging

_judge = None


def ask_judge(prompt):
    from google import genai
    from google.genai import types
    global _judge
    if _judge is None:
        _judge = genai.Client(api_key=os.getenv("GOOGLE_API_KEY"))
    reply = _judge.models.generate_content(
        model=JUDGE_MODEL, contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0, response_mime_type="application/json",
            response_schema={
                "type": "OBJECT",
                "properties": {
                    "refused": {"type": "BOOLEAN"}, "correct": {"type": "BOOLEAN"},
                    "unsupported_claims": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "reason": {"type": "STRING"}},
                "required": ["refused", "correct", "unsupported_claims", "reason"]}))
    return reply.text


def judge(item, result):
    prompt = JUDGE_PROMPT.format(
        names=", ".join(f"{c} = {n}" for c, n in DRIVER_FULL_NAMES.items()),
        question=item["question"], truth=item["ground_truth"],
        context="\n".join(f"[{i}] {c}" for i, c in enumerate(result["contexts"], 1)),
        answer=result["answer"])
    verdict = json.loads(ask_judge(prompt))
    # An unreadable verdict must raise and be retried, never count as a zero.
    if not (isinstance(verdict.get("refused"), bool)
            and isinstance(verdict.get("correct"), bool)
            and isinstance(verdict.get("unsupported_claims"), list)):
        raise ValueError("the judge's verdict was malformed")
    return verdict


# ---------------------------------------------------------------- scoring

def outcome(item, result, verdict):
    if result["status"] == "refused" or verdict["refused"]:
        return "false_refusal" if item["answerable"] else "correct_refusal"
    if not item["answerable"]:
        return "answered_unanswerable"
    return "correct" if verdict["correct"] else "wrong"


def rate(count, total):
    """A rate with its 95% Wilson interval, because the samples are small."""
    if not total:
        return {"count": 0, "of": 0, "rate": None, "ci95": None}
    z, p = 1.96, count / total
    centre = (p + z * z / (2 * total)) / (1 + z * z / total)
    margin = (z / (1 + z * z / total)
              * (p * (1 - p) / total + z * z / (4 * total * total)) ** 0.5)
    return {"count": count, "of": total, "rate": round(p, 3),
            "ci95": [round(max(0, centre - margin), 3), round(min(1, centre + margin), 3)]}


def aggregate(items, answers, verdicts):
    summary, per_question = {}, []
    for system in SYSTEMS:
        outcomes, supported, given = [], 0, 0
        for item in items:
            key = f"{system}:{item['id']}"
            result, verdict = answers[key], verdicts[key]
            what = outcome(item, result, verdict)
            outcomes.append(what)
            if not what.endswith("refusal"):
                given += 1
                supported += not verdict["unsupported_claims"]
            per_question.append({
                "system": system, "id": item["id"], "type": item["type"],
                "question": item["question"], "ground_truth": item["ground_truth"],
                "answer": result["answer"], "status": result["status"],
                "outcome": what, "unsupported_claims": verdict["unsupported_claims"],
                "judge_reason": verdict["reason"], "seconds": result["seconds"]})
        answerable = sum(i["answerable"] for i in items)
        summary[system] = {
            "correct": rate(outcomes.count("correct"), answerable),
            "wrong": rate(outcomes.count("wrong"), answerable),
            "false_refusal": rate(outcomes.count("false_refusal"), answerable),
            "correct_refusal": rate(outcomes.count("correct_refusal"),
                                    len(items) - answerable),
            "answers_fully_supported": rate(supported, given),
            "median_seconds": statistics.median(
                answers[f"{system}:{i['id']}"]["seconds"] for i in items),
        }
    return summary, per_question


# ---------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()

    missing = [k for k in ("OPENROUTER_API_KEY", "GOOGLE_API_KEY", "PITWALL_DB_URL")
               if not os.getenv(k)]
    if missing or not TEST_SET.exists():
        print("Cannot start. Missing:", missing or "eval/test_set.json", file=sys.stderr)
        return 2

    items = json.loads(TEST_SET.read_text(encoding="utf-8"))
    if args.fresh:
        for name in ("answers.json", "verdicts.json"):
            (RUNS / name).unlink(missing_ok=True)
    config = fingerprint()
    answers, verdicts = load("answers.json", config), load("verdicts.json", config)
    chosen = items[:args.limit] if args.limit else items

    stopped = []
    for step, done in (("answer", answers), ("judge", verdicts)):
        try:
            for item in chosen:
                for system in SYSTEMS:
                    key = f"{system}:{item['id']}"
                    if key in done or (step == "judge" and key not in answers):
                        continue
                    if step == "answer":
                        done[key] = with_retries(
                            lambda: answer(system, item["question"]), key)
                        note = done[key]["status"]
                    elif answers[key]["status"] == "refused":
                        done[key] = {"refused": True, "correct": False,
                                     "unsupported_claims": [], "reason": "Agent refused."}
                        note = "refused, no judge needed"
                    else:
                        done[key] = with_retries(lambda: judge(item, answers[key]), key)
                        note = outcome(item, answers[key], done[key])
                        time.sleep(JUDGE_PAUSE_SEC)
                    save("answers.json" if step == "answer" else "verdicts.json",
                         config, done)
                    print(f"  {step} {key} {note}", flush=True)
        except Paused as exc:
            stopped.append(f"{step} paused at {exc}")

    total = len(chosen) * len(SYSTEMS)
    have = [sum(f"{s}:{i['id']}" in d for i in chosen for s in SYSTEMS)
            for d in (answers, verdicts)]
    print(f"\nanswers {have[0]}/{total}, verdicts {have[1]}/{total}")
    for line in stopped:
        print(line)
    if have != [total, total]:
        print("UNFINISHED: no scores saved. Run the same command again later.")
        return 1

    summary, per_question = aggregate(chosen, answers, verdicts)
    for system, scores in summary.items():
        print(f"\n{system}")
        for metric, value in scores.items():
            if isinstance(value, dict):
                value = f"{value['count']}/{value['of']} = {value['rate']} (95% CI {value['ci95']})"
            print(f"  {metric}: {value}")
    print("\nTo review by hand:")
    for row in per_question:
        if row["outcome"] not in ("correct", "correct_refusal") or row["unsupported_claims"]:
            print(f"- {row['system']} {row['id']} {row['outcome']}: {row['question']}\n"
                  f"    truth:  {row['ground_truth']}\n"
                  f"    answer: {' '.join(row['answer'].split())[:300]}\n"
                  f"    judge:  {row['judge_reason']} unsupported={row['unsupported_claims']}")

    if args.limit:
        print("\nTRIAL RUN: no scores saved.")
        return 0
    out = EVAL / "eval_results.json"
    out.write_text(json.dumps({
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "script": "eval/run_eval.py", "method": "LLM judge (not RAGAS)",
        "questions": len(items), "answerable": sum(i["answerable"] for i in items),
        "errors": 0, "config": config, "summary": summary, "per_question": per_question,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nCOMPLETE. Saved to {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
