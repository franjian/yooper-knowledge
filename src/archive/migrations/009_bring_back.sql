-- The approval page's service lists what was left out, without the messages, and can bring one chat back.
GRANT USAGE ON SCHEMA waiting TO archive_app;
GRANT SELECT ON waiting.chat TO archive_app;

-- The owner's own word: set by hand, so nothing overrules it later. Returns the chat's id in the archive, or null when
-- it is not there or not left out any more.
CREATE FUNCTION waiting.bring_back(chat bigint) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    w waiting.chat;
BEGIN
    SELECT * INTO w FROM waiting.chat c WHERE c.id = chat;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    PERFORM waiting.lock_chat(w.engine, w.source_id);
    UPDATE waiting.verdict v SET verdict = 'archive', set_by = 'hand', set_at = now()
        FROM waiting.chat c
        WHERE c.id = chat AND c.verdict = 'left out' AND v.engine = c.engine AND v.source_id = c.source_id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    RETURN waiting.land(w.engine, w.source_id);
END $$;

REVOKE ALL ON FUNCTION waiting.bring_back(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION waiting.bring_back(bigint) TO archive_app;
