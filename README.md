# query-archive

Keeps every question you ask an AI engine, and the answers, in one Postgres database you run yourself.
It listens to a [LiteLLM](https://github.com/BerriAI/litellm) gateway and imports
[Open WebUI](https://github.com/open-webui/open-webui) chats. More importers, search and web pages are planned.

Run it on a private network: the database holds whatever people typed.

    LiteLLM --OTLP/HTTP--> receiver --> Postgres (pgvector)

- `src/archive/otlp.py` reads LiteLLM's spans; `store.py` writes conversations without doubles;
  `receiver.py` is the endpoint; `open_webui.py` is the importer; `migrations/` is the schema.
- The receiver has no published port. LiteLLM reaches it on the Docker network `query-archive-ingest`,
  which this stack creates, so **start this stack before LiteLLM** on a new host.
- If the receiver is down, LiteLLM drops those calls and keeps answering.
- `mask.py` replaces known secrets and well-known token formats with `[secret: <label>]` before a message is
  stored. `store.save()` calls it, so every importer is covered. It finds a value as written or inside JSON,
  not one that was encoded (base64, URL).
- Known secrets come from a fingerprint file, `fingerprints.json` in `VAULT_FP_DIR` (default
  `~/.cache/homelab-vault`), which a password manager's export job writes. It holds keyed BLAKE2b hashes,
  never the values: `write_fingerprints()` in `tests/conftest.py` shows the format.
- If that file is missing or unusable, nothing is stored: the receiver answers 503 and turns unhealthy, and
  LiteLLM retries for a while before it drops the calls. A file older than 24 hours still masks, but the
  receiver turns unhealthy.
- `SKIP_SOURCES` in `.env` lists the LiteLLM key aliases to leave out, separated by commas; `*` matches
  anything. It must be set, even if empty, so that a lost setting stops the receiver.
- A client that sends a session id but only its newest message, not the whole history, loses an exact
  repeat of an earlier message in that session.

## Run

Write `.env` with the names in `.env.tmpl`. The `{{vault:...}}` placeholders are filled in by the author's
own tool; put your values there instead. Then:

    docker compose up -d --build

## Import Open WebUI chats

    OPEN_WEBUI_USER_ID=<account id> bin/import-open-webui.sh /path/to/webui.db

Run it nightly, from a timer or cron. It needs Open WebUI's SQLite file (not Postgres), `python3` on the host,
and a user who can read the file; as root, set `HOME` or `VAULT_FP_DIR` so the fingerprint file is found.

- It copies only the chats and account ids to a temporary folder, reads that copy, and deletes it.
- It imports one account. For the others it logs only how many chats it left out.
- Questions, answers and the names of attachments are kept, with edited and regenerated versions. Thinking, tool
  calls and tool output are not. A second run adds only what is new.
- If Open WebUI also goes through LiteLLM, add its key alias to `SKIP_SOURCES`, or each chat is stored twice.
  Chats Open WebUI never saves (temporary ones), or that are deleted before the next run, are then not archived.

## Test

    docker compose -f docker-compose.test.yml run --rm --build tests
    docker compose -f docker-compose.test.yml down

## Check it

    docker logs --since 10m query-archive-receiver
    docker exec query-archive-db psql -U archive_owner -d archive -c \
      "select source, status, count(*), max(received_at) from call group by 1, 2 order by 4 desc"

`arrived without messages` in the log means LiteLLM is redacting again (`turn_off_message_logging`).

## License

[MIT](LICENSE)
