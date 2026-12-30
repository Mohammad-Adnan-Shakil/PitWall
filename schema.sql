-- Full schema for Pitwall. Safe to run again on an existing database.
-- Apply with: python scripts/apply_schema.py

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS pitwall_chunks (
    id          serial PRIMARY KEY,
    chunk_type  text NOT NULL,
    season      integer NOT NULL,
    race        text NOT NULL,
    driver      text,
    content     text NOT NULL,
    embedding   vector(384),
    metadata    jsonb,
    created_at  timestamp DEFAULT now()
);

CREATE INDEX IF NOT EXISTS pitwall_chunks_embedding_idx
    ON pitwall_chunks USING hnsw (embedding vector_cosine_ops);

-- The same chunk can never be stored twice for a race. Because it starts with
-- season and race, it also speeds up replacing one race.
CREATE UNIQUE INDEX IF NOT EXISTS pitwall_chunks_unique_chunk
    ON pitwall_chunks (season, race, chunk_type, md5(content));
