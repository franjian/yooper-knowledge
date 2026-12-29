-- Conversations and messages from every engine, plus one row per LiteLLM call.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE conversation (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    engine      text NOT NULL,                       -- litellm, open-webui, claude-code, claude, chatgpt, gemini
    source_id   text NOT NULL,                       -- the source's own conversation id
    source      text NOT NULL DEFAULT '',            -- who asked: LiteLLM key alias, host, export file
    model       text,
    title       text,
    started_at  timestamptz NOT NULL,
    last_at     timestamptz NOT NULL,
    tags        text[] NOT NULL DEFAULT '{}',
    starred     boolean NOT NULL DEFAULT false,
    UNIQUE (engine, source_id)
);
CREATE INDEX conversation_last_at ON conversation (last_at DESC);

CREATE TABLE message (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id bigint NOT NULL REFERENCES conversation ON DELETE CASCADE,
    hash            bytea NOT NULL,                  -- role, text and earlier identical messages: see store.py
    role            text NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    text            text NOT NULL,
    model           text,
    created_at      timestamptz NOT NULL,
    tokens          integer,
    embedding       vector(768),                     -- filled in phase 4 (a local model)
    -- The slice keeps a huge message under Postgres's 1 MB tsvector limit, which would reject the row.
    search_tsv      tsvector GENERATED ALWAYS AS (to_tsvector('english', left(text, 200000))) STORED,
    UNIQUE (conversation_id, hash)
);
CREATE INDEX message_search ON message USING gin (search_tsv);
CREATE INDEX message_hash ON message (hash);

CREATE TABLE call (
    call_id         text NOT NULL,                   -- litellm_call_id; a client can choose it
    conversation_id bigint NOT NULL REFERENCES conversation ON DELETE CASCADE,
    source          text NOT NULL DEFAULT '',
    model           text,
    provider        text,
    status          text NOT NULL CHECK (status IN ('ok', 'error')),
    started_at      timestamptz NOT NULL,
    ended_at        timestamptz NOT NULL,
    tokens_in       integer,
    tokens_out      integer,
    cost_usd        numeric,
    received_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, call_id)
);
CREATE INDEX call_received_at ON call (received_at DESC);

-- Ingest adds rows and moves a conversation's end time. It cannot read message text or delete.
GRANT USAGE ON SCHEMA public TO archive_ingest, archive_app;
GRANT INSERT ON conversation, message, call TO archive_ingest;
GRANT SELECT (id, engine, source_id, source, started_at, last_at) ON conversation TO archive_ingest;
GRANT UPDATE (last_at, started_at, model) ON conversation TO archive_ingest;
GRANT SELECT (id, conversation_id, hash) ON message TO archive_ingest;
GRANT SELECT ON call TO archive_ingest;          -- no text in it; the upsert reads its columns
GRANT UPDATE (status, ended_at, tokens_in, tokens_out, cost_usd, model, provider) ON call TO archive_ingest;

-- The app reads everything and changes only titles, tags and stars.
GRANT SELECT ON conversation, message, call TO archive_app;
GRANT UPDATE (title, tags, starred) ON conversation TO archive_app;
