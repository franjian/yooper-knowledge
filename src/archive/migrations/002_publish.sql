-- The published copy, and the review that decides what may be copied into it.
-- Nothing is copied without publish_approve(), and a public site reads the published schema only.

-- What the filter (review.py) thought of a chat, and what the owner decided.
CREATE TABLE review (
    conversation_id bigint PRIMARY KEY REFERENCES conversation ON DELETE CASCADE,
    digest          bytea NOT NULL,                  -- the version that was checked: conversation_digest()
    state           text NOT NULL CHECK (state IN ('ready', 'held')),
    reasons         text[] NOT NULL DEFAULT '{}',    -- why it is held; never quotes the chat
    secret          boolean NOT NULL DEFAULT false,  -- may hold a credential: cannot be approved at all
    checked_at      timestamptz NOT NULL DEFAULT now(),
    decision        text CHECK (decision IN ('approved', 'private')),
    decided_at      timestamptz,
    CHECK ((state = 'held') = (cardinality(reasons) > 0)),
    CHECK (state = 'held' OR NOT secret),
    CHECK (NOT secret OR decision IS DISTINCT FROM 'approved')
);

-- Chats that stay out altogether. Kept by the source's id, so a chat that is imported again stays out too.
CREATE TABLE never_publish (
    engine      text NOT NULL,
    source_id   text NOT NULL,
    PRIMARY KEY (engine, source_id)
);

CREATE SCHEMA published;

CREATE TABLE published.conversation (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    archive_id  bigint NOT NULL UNIQUE REFERENCES public.conversation ON DELETE CASCADE,
    title       text,
    started_at  timestamptz NOT NULL,
    last_at     timestamptz NOT NULL,
    approved_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE published.message (
    conversation_id bigint NOT NULL REFERENCES published.conversation ON DELETE CASCADE,
    position        integer NOT NULL,
    role            text NOT NULL CHECK (role IN ('user', 'assistant')),
    text            text NOT NULL,
    created_at      timestamptz NOT NULL,
    PRIMARY KEY (conversation_id, position)
);

-- One value for everything a reader would see, so an approval counts for exactly the text that was read.
CREATE FUNCTION conversation_digest(chat bigint) RETURNS bytea
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $$
    SELECT sha256(convert_to(jsonb_build_array(c.title, (
        SELECT jsonb_agg(jsonb_build_array(m.role, m.text) ORDER BY m.created_at, m.id)
        FROM message m WHERE m.conversation_id = c.id))::text, 'UTF8'))
    FROM conversation c WHERE c.id = chat
$$;

-- Copy one chat, in the version whose digest was read. Held chats need the override; secrets never pass.
CREATE FUNCTION publish_approve(chat bigint, seen bytea, override boolean DEFAULT false) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    r review;
    copy_id bigint;
BEGIN
    PERFORM 1 FROM conversation WHERE id = chat FOR UPDATE;  -- a message cannot be added meanwhile
    SELECT * INTO r FROM review WHERE conversation_id = chat FOR UPDATE;
    IF r.conversation_id IS NULL OR EXISTS (
        SELECT 1 FROM never_publish n JOIN conversation c USING (engine, source_id) WHERE c.id = chat
    ) THEN
        RAISE EXCEPTION 'chat % is not up for review', chat;
    END IF;
    IF seen IS NULL OR r.digest <> seen OR conversation_digest(chat) <> seen THEN
        RAISE EXCEPTION 'chat % changed, it has to be checked and read again', chat;
    END IF;
    IF r.secret THEN
        RAISE EXCEPTION 'chat % may hold a credential and cannot be approved', chat;
    END IF;
    IF r.state <> 'ready' AND override IS NOT TRUE THEN
        RAISE EXCEPTION 'chat % is held back', chat;
    END IF;
    DELETE FROM published.conversation WHERE archive_id = chat;
    INSERT INTO published.conversation (archive_id, title, started_at, last_at)
        SELECT id, title, started_at, last_at FROM conversation WHERE id = chat RETURNING id INTO copy_id;
    INSERT INTO published.message (conversation_id, position, role, text, created_at)
        SELECT copy_id, row_number() OVER (ORDER BY created_at, id), role, text, created_at
        FROM message WHERE conversation_id = chat AND role IN ('user', 'assistant');
    UPDATE review SET decision = 'approved', decided_at = now() WHERE conversation_id = chat;
    RETURN copy_id;
END $$;

-- Unpublish a chat, or keep one private. It can be approved again later.
CREATE FUNCTION publish_withdraw(chat bigint) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    DELETE FROM published.conversation WHERE archive_id = chat;
    UPDATE review SET decision = 'private', decided_at = now() WHERE conversation_id = chat;
$$;

-- A chat that changes leaves the copy at once and waits again. In the database, so no importer can forget it.
CREATE FUNCTION publish_undo_approval() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    chat bigint;
BEGIN
    IF TG_TABLE_NAME = 'conversation' THEN
        chat := NEW.id;
    ELSIF TG_OP = 'DELETE' THEN
        chat := OLD.conversation_id;
    ELSE
        chat := NEW.conversation_id;
    END IF;
    DELETE FROM published.conversation WHERE archive_id = chat;
    UPDATE review SET decision = NULL, decided_at = NULL WHERE conversation_id = chat AND decision = 'approved';
    RETURN NULL;
END $$;
CREATE TRIGGER publish_undo_approval AFTER INSERT OR DELETE OR UPDATE OF conversation_id, role, text ON message
    FOR EACH ROW EXECUTE FUNCTION publish_undo_approval();
CREATE TRIGGER publish_undo_approval AFTER UPDATE OF title ON conversation
    FOR EACH ROW WHEN (OLD.title IS DISTINCT FROM NEW.title) EXECUTE FUNCTION publish_undo_approval();

-- An approved chat that a better filter finds a credential in is withdrawn.
CREATE FUNCTION publish_undo_secret() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    DELETE FROM published.conversation WHERE archive_id = NEW.conversation_id;
    NEW.decision := NULL;
    NEW.decided_at := NULL;
    RETURN NEW;
END $$;
CREATE TRIGGER publish_undo_secret BEFORE UPDATE OF secret ON review
    FOR EACH ROW WHEN (NEW.secret AND NEW.decision = 'approved') EXECUTE FUNCTION publish_undo_secret();

CREATE FUNCTION publish_never() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    DELETE FROM published.conversation p USING conversation c
        WHERE c.id = p.archive_id AND c.engine = NEW.engine AND c.source_id = NEW.source_id;
    DELETE FROM review r USING conversation c
        WHERE c.id = r.conversation_id AND c.engine = NEW.engine AND c.source_id = NEW.source_id;
    RETURN NULL;
END $$;
CREATE TRIGGER publish_never AFTER INSERT OR UPDATE ON never_publish
    FOR EACH ROW EXECUTE FUNCTION publish_never();

-- Postgres lets everyone run a new function and look into the public schema.
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON FUNCTION conversation_digest(bigint), publish_approve(bigint, bytea, boolean),
    publish_withdraw(bigint), publish_undo_approval(), publish_undo_secret(), publish_never() FROM PUBLIC;

-- The filter reads chats and writes its verdict. It cannot approve.
GRANT USAGE ON SCHEMA public TO archive_filter;
GRANT SELECT ON conversation, message, never_publish, review TO archive_filter;
GRANT INSERT (conversation_id, digest, state, reasons, secret) ON review TO archive_filter;
GRANT UPDATE (digest, state, reasons, secret, checked_at) ON review TO archive_filter;
GRANT EXECUTE ON FUNCTION conversation_digest(bigint) TO archive_filter;

-- The private app is where the owner approves.
GRANT SELECT ON review, never_publish TO archive_app;
GRANT EXECUTE ON FUNCTION conversation_digest(bigint), publish_approve(bigint, bytea, boolean),
    publish_withdraw(bigint) TO archive_app;

-- The public site reads the copy and nothing else. archive_id stays hidden.
GRANT USAGE ON SCHEMA published TO archive_public;
GRANT SELECT (id, title, started_at, last_at) ON published.conversation TO archive_public;
GRANT SELECT ON published.message TO archive_public;
