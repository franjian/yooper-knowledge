-- The waiting room: new chats stay here until their tags decide whether they are archived (README, "Tags").
-- Nothing that reads the archive reads this schema. It adds tables and changes none of the archive's own.
CREATE SCHEMA waiting;

CREATE TABLE waiting.conversation (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    engine      text NOT NULL,
    source_id   text NOT NULL,
    source      text NOT NULL DEFAULT '',
    model       text,
    title       text,
    started_at  timestamptz NOT NULL,
    last_at     timestamptz NOT NULL,
    UNIQUE (engine, source_id)
);

-- A chat is whole here: a message it shares with another chat is in both, so either can go without the other.
CREATE TABLE waiting.message (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id bigint NOT NULL REFERENCES waiting.conversation ON DELETE CASCADE,
    hash            bytea NOT NULL,
    role            text NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    text            text NOT NULL,
    model           text,
    created_at      timestamptz NOT NULL,
    tokens          integer,
    source_id       text,
    UNIQUE (conversation_id, hash),
    UNIQUE (conversation_id, source_id)
);
CREATE INDEX message_hash ON waiting.message (hash);

CREATE TABLE waiting.call (
    call_id         text NOT NULL,
    conversation_id bigint NOT NULL REFERENCES waiting.conversation ON DELETE CASCADE,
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

-- What was decided about a chat, without any of its text. It outlives the text, so an importer that offers the
-- same chat again every night is not listened to until the chat has something new.
CREATE TABLE waiting.verdict (
    engine      text NOT NULL,
    source_id   text NOT NULL,
    tags        text[] NOT NULL DEFAULT '{}',
    set_by      text NOT NULL CHECK (set_by IN ('hand', 'caller', 'model')),
    verdict     text NOT NULL CHECK (verdict IN ('archive', 'left out', 'undecided')),
    last_at     timestamptz NOT NULL,                -- the chat's newest message when this was decided
    set_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (engine, source_id)
);

-- Every waiting chat with the verdict that counts now. New messages undo one, unless it was set by hand.
CREATE VIEW waiting.chat AS
    SELECT c.*, coalesce(v.tags, '{}') AS tags, v.set_by,
           CASE WHEN v.set_by = 'hand' OR v.last_at >= c.last_at THEN v.verdict ELSE 'undecided' END AS verdict
    FROM waiting.conversation c LEFT JOIN waiting.verdict v USING (engine, source_id);

-- store.py and land() take this lock, so a chat cannot grow in one place while it moves to the other.
CREATE FUNCTION waiting.lock_chat(engine text, source_id text) RETURNS void
LANGUAGE sql SET search_path = pg_catalog, pg_temp AS $$
    SELECT pg_advisory_xact_lock(hashtextextended(jsonb_build_array(engine, source_id)::text, 1))
$$;

-- Move one chat with the verdict "archive" into the archive. Returns its id there, or null when nothing was moved.
CREATE FUNCTION waiting.land(chat_engine text, chat_source_id text) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    w waiting.conversation;
    archive_id bigint;
BEGIN
    PERFORM waiting.lock_chat(chat_engine, chat_source_id);
    SELECT c.* INTO w FROM waiting.conversation c JOIN waiting.chat v USING (id)
        WHERE c.engine = chat_engine AND c.source_id = chat_source_id AND v.verdict = 'archive'
        FOR UPDATE OF c;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    -- A copy of an archived chat, with nothing of its own yet, does not become a chat without messages.
    IF EXISTS (SELECT 1 FROM public.conversation c WHERE c.engine = w.engine AND c.source_id = w.source_id)
       OR EXISTS (SELECT 1 FROM waiting.message n WHERE n.conversation_id = w.id
                  AND NOT EXISTS (SELECT 1 FROM public.message m WHERE m.source_id = n.source_id)) THEN
        INSERT INTO public.conversation AS c (engine, source_id, source, model, title, started_at, last_at)
            VALUES (w.engine, w.source_id, w.source, w.model, w.title, w.started_at, w.last_at)
            ON CONFLICT (engine, source_id) DO UPDATE
                SET last_at = greatest(c.last_at, excluded.last_at),
                    started_at = least(c.started_at, excluded.started_at)
            RETURNING c.id INTO archive_id;
        INSERT INTO public.message (conversation_id, hash, role, text, model, created_at, tokens, source_id)
            SELECT archive_id, n.hash, n.role, n.text, n.model, n.created_at, n.tokens, n.source_id
            FROM waiting.message n WHERE n.conversation_id = w.id ORDER BY n.id
            ON CONFLICT DO NOTHING;
        INSERT INTO public.call (call_id, conversation_id, source, model, provider, status, started_at, ended_at,
                                 tokens_in, tokens_out, cost_usd, received_at)
            SELECT k.call_id, archive_id, k.source, k.model, k.provider, k.status, k.started_at, k.ended_at,
                   k.tokens_in, k.tokens_out, k.cost_usd, k.received_at
            FROM waiting.call k WHERE k.conversation_id = w.id
            ON CONFLICT DO NOTHING;
    END IF;
    UPDATE waiting.verdict v SET last_at = greatest(v.last_at, w.last_at)
        WHERE v.engine = w.engine AND v.source_id = w.source_id;
    DELETE FROM waiting.conversation c WHERE c.id = w.id;
    RETURN archive_id;
END $$;

-- Delete the text of chats that were left out, 90 days after their last message. The verdict stays.
CREATE FUNCTION waiting.clean_up() RETURNS bigint
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    WITH old AS (
        SELECT c.id, c.engine, c.source_id, c.last_at
        FROM waiting.conversation c JOIN waiting.chat v USING (id)
        WHERE v.verdict = 'left out' AND c.last_at < now() - interval '90 days'
        FOR UPDATE OF c
    ), kept AS (
        UPDATE waiting.verdict v SET last_at = greatest(v.last_at, old.last_at)
        FROM old WHERE v.engine = old.engine AND v.source_id = old.source_id
    ), gone AS (
        DELETE FROM waiting.conversation c USING old WHERE c.id = old.id AND c.last_at = old.last_at RETURNING 1
    )
    SELECT count(*) FROM gone
$$;

REVOKE ALL ON FUNCTION waiting.lock_chat(text, text), waiting.land(text, text), waiting.clean_up() FROM PUBLIC;

-- Ingest has the same rights here as in the archive: it adds, and cannot read text back or delete.
GRANT USAGE ON SCHEMA waiting TO archive_ingest;
GRANT INSERT ON waiting.conversation, waiting.message, waiting.call TO archive_ingest;
GRANT SELECT (id, engine, source_id, source, started_at, last_at) ON waiting.conversation TO archive_ingest;
GRANT UPDATE (last_at, started_at, model) ON waiting.conversation TO archive_ingest;
GRANT SELECT (id, conversation_id, hash) ON waiting.message TO archive_ingest;
GRANT SELECT ON waiting.call, waiting.verdict TO archive_ingest;
GRANT UPDATE (status, ended_at, tokens_in, tokens_out, cost_usd, model, provider) ON waiting.call TO archive_ingest;
GRANT EXECUTE ON FUNCTION waiting.lock_chat(text, text) TO archive_ingest;

-- The tagging job's only way into the archive is land(). It cannot read the archive or delete from it.
GRANT USAGE ON SCHEMA waiting TO archive_tagger;
GRANT EXECUTE ON FUNCTION waiting.land(text, text), waiting.clean_up() TO archive_tagger;
