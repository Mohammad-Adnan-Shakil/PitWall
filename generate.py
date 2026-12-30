"""Naive RAG baseline: one vector search, one LLM call, no checks.

Kept only so the eval has something to compare the agent against. The API does
not use it. Errors are raised, never returned as if they were answers.
"""
import re

from llm import complete
from retrieval import retrieve

SYSTEM_PROMPT = """You are Pitwall, an F1 data assistant. Answer the user's question using ONLY the information in the provided context below.

Rules:
- If the context contains the answer, answer clearly and cite specific facts (lap numbers, times, positions) from the context.
- If the context does NOT contain enough information to answer the question, say so explicitly — do not guess or use outside knowledge.
- Do not add any information not present in the context, even if you believe it to be true.
"""


def extract_season(question):
    match = re.search(r"\b(2023|2024|2025)\b", question)
    return int(match.group()) if match else None


def answer_question(question, k=5):
    chunks = retrieve(question, k=k, season_filter=extract_season(question))
    context = "\n".join(f"[{i}] {c['content']}" for i, c in enumerate(chunks, 1))
    answer = complete([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Context:\n{context}\n\nQuestion: {question}"},
    ], temperature=0.1)
    return {"question": question, "answer": answer, "sources": chunks}
