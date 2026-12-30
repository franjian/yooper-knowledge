"""Print the approved chats as one line of JSON, for building a public site.

It logs in as archive_public, which can read the published copy and nothing else.
"""
from __future__ import annotations

import json
import os

import psycopg


def chats(conn: psycopg.Connection) -> list[dict]:
    # One statement, so a chat that is withdrawn meanwhile is there completely or not at all.
    return [
        {"title": title, "started_at": started.isoformat(), "messages": messages}
        for title, started, messages in conn.execute(
            """SELECT coalesce(c.title, ''), c.started_at,
                      (SELECT jsonb_agg(jsonb_build_object('role', m.role, 'text', m.text) ORDER BY m.position)
                       FROM published.message m WHERE m.conversation_id = c.id)
               FROM published.conversation c ORDER BY c.started_at, c.id""")
    ]


if __name__ == "__main__":
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as db:
        print(json.dumps({"chats": chats(db)}))
