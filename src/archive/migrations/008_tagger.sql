-- The tagging job reads what waits and writes verdicts, but never one set by hand. It has no rights on the archive.
GRANT SELECT ON waiting.conversation, waiting.message, waiting.verdict, waiting.chat TO archive_tagger;
GRANT INSERT, UPDATE ON waiting.verdict TO archive_tagger;
CREATE POLICY tagger_adds ON waiting.verdict FOR INSERT TO archive_tagger WITH CHECK (set_by IN ('caller', 'model'));
CREATE POLICY tagger_changes ON waiting.verdict FOR UPDATE TO archive_tagger
    USING (set_by <> 'hand') WITH CHECK (set_by IN ('caller', 'model'));
