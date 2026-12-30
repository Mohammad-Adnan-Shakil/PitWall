# Pitwall

[![tests](https://github.com/Mohammad-Adnan-Shakil/PitWall/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Mohammad-Adnan-Shakil/PitWall/actions/workflows/tests.yml)

Ask questions about Formula 1 races from 2023 to 2025. Pitwall is an agentic RAG system: it looks up the race data your question needs, answers from that data, checks its own answer, and refuses when the data does not support one.

**Live:** [pit-wall-lemon.vercel.app](https://pit-wall-lemon.vercel.app)

This project had false claims in its first version. [POSTMORTEM.md](POSTMORTEM.md) lists each one, what was really true, and how it was fixed.

## How a question is answered

```mermaid
flowchart TD
    Q[Question] --> A[analyze_question]
    A -->|outside the data| R[refuse]
    A --> B[retrieve]
    B --> C[evaluate_sufficiency]
    C -->|not enough, first try| B
    C -->|not enough after 2 tries| R
    C -->|enough| D[generate]
    D -->|answer not in context, first try| B
    D -->|answer not in context after 2 tries| R
    D --> E[self_check]
    E -->|unsupported claim| R
    E --> F[Answer with sources]
```

The LangGraph agent has six nodes:

1. **analyze_question** finds the race, season, drivers and topic with plain rules. "Silverstone" becomes the British Grand Prix. A 2021 question is refused here, before any LLM call.
2. **retrieve** starts with exact SQL lookups for the named race, season or driver. If those are not enough, the second attempt is a vector search.
3. **evaluate_sufficiency** checks that data was found for every driver named.
4. **generate** answers from the retrieved chunks only, or reports that the answer is not in them.
5. **self_check** asks the LLM whether every claim is supported. Unsupported answers are blocked. If the check itself is unreadable, the answer is shown as not verified.
6. **refuse** explains why there is no answer.

The self-check is an LLM and can be wrong. It lowers the risk of a made-up answer. It does not remove it.

## Data

| Season | Races | Chunks |
|---|---|---|
| 2023 | 22 | 26,473 |
| 2024 | 24 | 28,864 |
| 2025 | 24 | 28,833 |
| **Total** | **70** | **84,170** |

Source: [`reports/data_audit_after.json`](reports/data_audit_after.json)

Race data comes from [FastF1](https://github.com/theOehrly/Fast-F1) and is turned into sentences at five levels: lap, stint, pit stop, race result per driver, and race summary.

- Races come from the official schedule, by round number.
- Each race is checked, then replaced in a single transaction. A failed race keeps its old rows, and running ingestion again adds nothing.
- The database itself rejects duplicate chunks.

## Evaluation

`eval/run_eval.py` asks the agent and a plain RAG baseline the same 40 questions: 30 with an answer and 10 that should be refused. Correct answers are read from the database, not written by hand. An LLM judge (Gemini, a different model from the one that answers) grades each reply. It is not RAGAS.

**No scores are published yet.** The runner saves them only when both systems have finished all 40 questions with no errors.

What it does not show: correct answers come from the same table the agent reads, so this measures retrieval and answering, not whether FastF1's data is right.

## Tech stack

| Part | Used |
|---|---|
| Agent | LangGraph |
| LLM | `nvidia/nemotron-3-ultra-550b-a55b:free` through OpenRouter |
| Embeddings | `BAAI/bge-small-en-v1.5` with fastembed (ONNX), 384 dimensions |
| Database | PostgreSQL with pgvector, on Neon |
| API | FastAPI on Render |
| Frontend | React and Vite on Vercel |

**Memory:** loading the embedding model and embedding one question takes 206 MB of RAM with fastembed, against 502 MB for the same model in PyTorch. The whole API uses 258 MB. Measured on Windows, so Linux will differ. Source: [`reports/memory_v1.json`](reports/memory_v1.json)

## API

| Endpoint | Purpose |
|---|---|
| `POST /query` | Ask a question of up to 300 characters |
| `GET /stats` | Races and chunks, counted from the database |
| `GET /health` | 503 unless the database and embedding model are ready |
| `GET /live` | Whether the process is up |

The demo runs on a free LLM quota, so it is limited to 5 questions a minute and 10 a day per visitor, and 20 a day in total. Questions refused before any LLM call do not count towards the daily limits. The server sleeps when idle and can take about a minute to wake.

## Run it yourself

You need Python 3.12, Node 22, and a PostgreSQL database with pgvector. Copy `.env.example` to `.env` and fill it in.

```bash
python -m venv venv
venv\Scripts\activate             # macOS/Linux: source venv/bin/activate
pip install -r requirements-dev.txt

python scripts/apply_schema.py    # create the table and indexes
python ingest_season.py           # check all 70 races, store nothing
python ingest_season.py --write   # embed and store them
python scripts/audit_data.py --label mine

uvicorn main:app --port 8000
```

```bash
cd frontend
npm install
npm run dev
```

Tests: `pytest`. The four that need Postgres are skipped unless `TEST_DATABASE_URL` points to an empty database. GitHub Actions runs all of them on every push.

## Author

Mohammad Adnan Shakil, [GitHub](https://github.com/Mohammad-Adnan-Shakil), [LinkedIn](https://linkedin.com/in/mohammadadnanshakil)
