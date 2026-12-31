-- One vector per piece of a question or answer, for search by meaning (embed.py). A long message has several pieces.
CREATE TABLE message_embedding (
    message_id  bigint NOT NULL REFERENCES message ON DELETE CASCADE,
    start       integer NOT NULL,                    -- where the piece begins in the text, in characters
    embedding   vector(768) NOT NULL,
    PRIMARY KEY (message_id, start)
);
CREATE INDEX message_embedding_nearest ON message_embedding USING hnsw (embedding vector_cosine_ops);
COMMENT ON COLUMN message.embedding IS 'Not used: see message_embedding.';

-- A vector tells something about the text it was made from, so when a secret is masked later it goes too.
CREATE FUNCTION embedding_forget() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
    DELETE FROM message_embedding WHERE message_id = NEW.id;
    RETURN NULL;
END $$;
CREATE TRIGGER embedding_forget AFTER UPDATE OF text ON message
    FOR EACH ROW WHEN (OLD.text IS DISTINCT FROM NEW.text) EXECUTE FUNCTION embedding_forget();
REVOKE ALL ON FUNCTION embedding_forget() FROM PUBLIC;

-- The job reads questions and answers and adds vectors. It cannot change or delete anything.
GRANT USAGE ON SCHEMA public TO archive_embed;
GRANT SELECT (id, role, text) ON message TO archive_embed;
GRANT SELECT (message_id), INSERT ON message_embedding TO archive_embed;

-- The approval page's service searches them.
GRANT SELECT ON message_embedding TO archive_app;
