# Changelog

## December 2026

A full audit and repair. Details are in [POSTMORTEM.md](POSTMORTEM.md).

- **Data:** rebuilt all 70 races from the official schedule, with per-race transactions and a unique index
- **Agent:** exact lookups first, a real refusal route, and a self-check that blocks unsupported answers
- **Eval:** replaced, with correct answers read from the database
- **API:** request limits, real health check, timeouts and safe error messages
- **Frontend:** real example and counts, fixed the `/chat` 404, shows the API's error messages
- **Tests:** added for ingestion, the agent, the eval and the API
- **Removed:** old eval and its scores, unused scripts and dependencies

## July 2026

First version. Several of its claims were wrong, including the race count, idempotent ingestion and the eval scores.

- FastF1 ingestion, chunking and pgvector storage
- Naive RAG, then a LangGraph agent
- FastAPI service on Render and React frontend on Vercel
- Moved from sentence-transformers to fastembed, and from Groq to OpenRouter
