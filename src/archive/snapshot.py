"""Copy what the importer needs out of a running Open WebUI. Standard library only: it runs on the host.

Open WebUI keeps its SQLite file in WAL mode, so a plain file copy can miss or tear recent writes. This reads
the live file without changing it, in one statement per table inside one transaction, and leaves out every
table with sign-in data or settings.

Up to 0.13 a chat's messages are in chat.chat and its tags in chat.meta. From 0.14 on they are rows of chat_message
and resource_tag. Both come out the same way: the messages of a chat whose own column has none are copied as rows.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def _has(conn: sqlite3.Connection, table: str, column: str = "%") -> bool:
    found = conn.execute("SELECT 1 FROM pragma_table_info(?, 'live') WHERE name LIKE ?", (table, column))
    return found.fetchone() is not None


def snapshot(live: Path, copy: Path) -> None:
    conn = sqlite3.connect(copy, uri=True, isolation_level=None)
    try:
        conn.execute("ATTACH ? AS live", (f"{live.resolve().as_uri()}?mode=ro",))
        conn.execute("PRAGMA busy_timeout = 60000")
        conn.execute("BEGIN")
        conn.execute("CREATE TABLE user AS SELECT id FROM live.user")
        # Of a chat's settings only its tags.
        if _has(conn, "resource_tag"):
            conn.execute("""CREATE TABLE chat AS SELECT id, user_id, title, chat,
                            (SELECT json_group_array(tag_id) FROM live.resource_tag
                             WHERE resource_type = 'chat' AND resource_id = c.id) AS tags FROM live.chat AS c""")
        else:
            conn.execute("""CREATE TABLE chat AS SELECT id, user_id, title, chat,
                            CASE WHEN json_valid(meta) THEN json_extract(meta, '$.tags') END AS tags FROM live.chat""")
        if _has(conn, "chat_message", "data"):
            # Without `output`: thinking and tool output.
            conn.execute("""CREATE TABLE chat_message AS
                            SELECT rowid AS n, chat_id, id, parent_id, role, content, model_id, files, done, usage,
                                   created_at, data
                            FROM live.chat_message WHERE chat_id IN (
                              SELECT id FROM live.chat
                              WHERE NOT json_valid(chat) OR json_type(chat, '$.history.messages') IS NOT 'object')""")
        conn.execute("COMMIT")
    finally:
        conn.close()


if __name__ == "__main__":
    snapshot(Path(sys.argv[1]), Path(sys.argv[2]))
