-- An importer that finds a mark set by hand writes it down as the verdict. It can write no other kind.
GRANT INSERT, UPDATE ON waiting.verdict TO archive_ingest;
ALTER TABLE waiting.verdict ENABLE ROW LEVEL SECURITY;
CREATE POLICY read_all ON waiting.verdict FOR SELECT USING (true);
CREATE POLICY ingest_adds_by_hand ON waiting.verdict FOR INSERT TO archive_ingest WITH CHECK (set_by = 'hand');
CREATE POLICY ingest_changes_to_by_hand ON waiting.verdict FOR UPDATE TO archive_ingest
    USING (true) WITH CHECK (set_by = 'hand');
