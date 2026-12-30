"""Pitwall API.

GET  /live    is the process up? (for Render's health check)
GET  /health  can it answer? 503 unless the database and model are ready
GET  /stats   races and chunks stored, counted from the database
POST /query   ask a question
"""
import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import openai
import psycopg2
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

load_dotenv()

from agent import pitwall_agent  # noqa: E402
from limits import LimitReached, Limits, client_key  # noqa: E402
from llm import LLMError  # noqa: E402
from retrieval import embed_text, read_cursor  # noqa: E402

log = logging.getLogger("pitwall")

MAX_QUESTION_CHARS = 300
MAX_BODY_BYTES = 4096
QUERY_TIMEOUT_SEC = 90
MAX_RUNNING = 2
HEALTH_CACHE_SEC = 30

ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in
                   os.getenv("ALLOWED_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
# Only set this where Cloudflare sits in front (Render does this). Cloudflare
# overwrites the header, so visitors cannot forge it. X-Forwarded-For is never
# used, because visitors can put anything in it.
TRUST_CF_HEADER = os.getenv("TRUST_CF_HEADER") == "1"

# An answer costs at least 2 LLM calls and the free quota is 50 a day.
limits = Limits(per_minute=int(os.getenv("LIMIT_PER_MINUTE", "5")),
                per_day=int(os.getenv("LIMIT_PER_DAY", "10")),
                global_per_day=int(os.getenv("LIMIT_GLOBAL_PER_DAY", "20")))
workers = ThreadPoolExecutor(max_workers=MAX_RUNNING)
running = 0
model_ready = threading.Event()


def warm_model():
    try:
        embed_text("warm up")
        model_ready.set()
    except Exception:
        log.exception("embedding model failed to load")


@asynccontextmanager
async def lifespan(_app):
    # In the background, so the port opens at once and /live answers.
    threading.Thread(target=warm_model, daemon=True).start()
    yield


app = FastAPI(title="Pitwall API", version="2.0.0", lifespan=lifespan,
              description="Agentic RAG over F1 race data, 2023 to 2025")


@app.middleware("http")
async def reject_large_bodies(request: Request, call_next):
    size = request.headers.get("content-length", "0")
    if not size.isdigit() or int(size) > MAX_BODY_BYTES:
        return JSONResponse({"detail": "Request is too large."}, status_code=413)
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request, _exc):
    return JSONResponse({"detail": "Please send a question of 1 to "
                                   f"{MAX_QUESTION_CHARS} characters."}, status_code=422)


# Added last, so it wraps everything and errors also carry CORS headers.
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS,
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"],
                   expose_headers=["Retry-After"])


class QueryRequest(BaseModel):
    question: str = Field(max_length=MAX_QUESTION_CHARS)

    @field_validator("question")
    @classmethod
    def not_blank(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Question cannot be empty")
        return value


class SourceChunk(BaseModel):
    content: str
    chunk_type: str
    season: int | None
    race: str | None
    driver: str | None


class QueryResponse(BaseModel):
    question: str
    answer: str
    status: str                  # answered | unverified | refused
    question_type: str
    retrieval_attempts: int
    sources: list[SourceChunk]
    latency_ms: float
    drivers_mentioned: list[str]


# ---------------------------------------------------------------- status

@app.get("/live")
def live():
    return {"status": "ok"}


def database_ready():
    try:
        with read_cursor() as cur:
            cur.execute("SELECT 1 FROM pitwall_chunks LIMIT 1")
            return cur.fetchone() is not None
    except Exception as exc:
        log.error("database check failed: %s", type(exc).__name__)
        return False


class Cached:
    """Remember a result briefly, so a public endpoint cannot hammer the DB."""

    def __init__(self, function, seconds):
        self.function, self.seconds = function, seconds
        self.lock, self.value, self.expires = threading.Lock(), None, 0.0

    def get(self):
        with self.lock:
            if time.monotonic() >= self.expires:
                self.value = self.function()
                self.expires = time.monotonic() + self.seconds
            return self.value


database_status = Cached(database_ready, HEALTH_CACHE_SEC)


@app.get("/health")
def health():
    checks = {"database": database_status.get(), "model": model_ready.is_set()}
    ready = all(checks.values())
    return JSONResponse({"status": "ok" if ready else "unavailable", **checks},
                        status_code=200 if ready else 503)


def count_stats():
    with read_cursor() as cur:
        cur.execute("SELECT count(*), count(DISTINCT (season, race)), min(season), "
                    "max(season) FROM pitwall_chunks")
        chunks, races, first, last = cur.fetchone()
    return {"chunks": chunks, "races": races, "first_season": first, "last_season": last}


stats_cache = Cached(count_stats, 3600)


@app.get("/stats")
def stats():
    try:
        return stats_cache.get()
    except psycopg2.Error:
        raise HTTPException(503, "The race database is unavailable.") from None


# ---------------------------------------------------------------- questions

def visitor(request):
    if TRUST_CF_HEADER and request.headers.get("cf-connecting-ip"):
        return client_key(request.headers["cf-connecting-ip"])
    return client_key(request.client.host if request.client else None)


def run_agent(question):
    return pitwall_agent.invoke({"question": question})


def work_ended(done):
    """Runs when the work really ends, which can be after a timeout reply."""
    global running
    running -= 1
    done.exception()  # mark it as seen, or asyncio logs it a second time


def as_http_error(exc):
    """The right status and a safe message. Details go to the log only."""
    if isinstance(exc, LLMError):
        if isinstance(exc.__cause__, openai.RateLimitError):
            return HTTPException(503, "The AI model's free quota is used up or busy. "
                                      "Please try again later.", {"Retry-After": "3600"})
        if isinstance(exc.__cause__, openai.APITimeoutError):
            return HTTPException(504, "The AI model took too long to reply.")
        return HTTPException(502, "The AI model is unavailable right now.")
    if isinstance(exc, psycopg2.Error):
        return HTTPException(503, "The race database is unavailable.")
    return HTTPException(500, "Something went wrong.")


@app.post("/query", response_model=QueryResponse)
async def query(body: QueryRequest, request: Request):
    global running
    if running >= MAX_RUNNING:
        raise HTTPException(503, "Pitwall is busy. Please try again in a few seconds.",
                            {"Retry-After": "15"})
    key = visitor(request)
    try:
        limits.take(key)
    except LimitReached as exc:
        raise HTTPException(exc.status, exc.message,
                            {"Retry-After": str(exc.retry_after)}) from None

    start = time.perf_counter()
    running += 1
    work = asyncio.get_running_loop().run_in_executor(workers, run_agent, body.question)
    work.add_done_callback(work_ended)
    try:
        # shield: a timeout must not cancel work that a thread is still doing
        result = await asyncio.wait_for(asyncio.shield(work), QUERY_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        raise HTTPException(504, "This question took too long. Please try again.") from None
    except Exception as exc:
        log.error("query failed: %s: %s", type(exc).__name__, exc)
        raise as_http_error(exc) from None

    if result["retrieval_attempts"] == 0:  # refused before any LLM call
        limits.refund(key)
    return QueryResponse(
        question=body.question, answer=result["answer"], status=result["status"],
        question_type=result["question_type"],
        retrieval_attempts=result["retrieval_attempts"],
        sources=[SourceChunk(**{f: c.get(f) for f in SourceChunk.model_fields})
                 for c in result["sources"]],
        latency_ms=round((time.perf_counter() - start) * 1000, 1),
        drivers_mentioned=result["drivers_mentioned"])
