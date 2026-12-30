-- The source's own id of a message, when it has one that is unique everywhere. A copied conversation repeats it.
ALTER TABLE message ADD COLUMN source_id text;
CREATE UNIQUE INDEX message_source_id ON message (source_id);
