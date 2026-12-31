"""Copy what the importer needs out of a running Open WebUI. Standard library only: it runs on the host.

Open WebUI keeps its SQLite file in WAL mode, so a plain file copy can miss or tear recent writes. This reads
the live file without changing it, in one statement per table inside one transaction, and leaves out every
table with sign-in data or settings.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path


def snapshot(live: Path, copy: Path) -> None:
    conn = sqlite3.connect(copy, uri=True, isolation_level=None)
    try:
        conn.execute("ATTACH ? AS live", (f"{live.resolve().as_uri()}?mode=ro",))
        conn.execute("PRAGMA busy_timeout = 60000")
        conn.execute("BEGIN")
        conn.execute("CREATE TABLE user AS SELECT id FROM live.user")
        # Of a chat's settings only its tags.
        conn.execute("""CREATE TABLE chat AS SELECT id, user_id, title, chat,
                        CASE WHEN json_valid(meta) THEN json_extract(meta, '$.tags') END AS tags FROM live.chat""")
        conn.execute("COMMIT")
    finally:
        conn.close()


if __name__ == "__main__":
    snapshot(Path(sys.argv[1]), Path(sys.argv[2]))
