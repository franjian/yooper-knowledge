# query-archive

Keeps every question you ask an AI engine, and the answers, in one Postgres database you run yourself.
It listens to a [LiteLLM](https://github.com/BerriAI/litellm) gateway and imports
[Open WebUI](https://github.com/open-webui/open-webui) chats, Claude Code sessions and ChatGPT's data export. More
importers, search and web pages are planned.

Run it on a private network: the database holds whatever people typed.

    LiteLLM --OTLP/HTTP--> receiver --> Postgres (pgvector)

- `src/archive/otlp.py` reads LiteLLM's spans; `store.py` writes conversations without doubles;
  `receiver.py` is the endpoint; `open_webui.py`, `claude_code.py` and
  `exports.py` are the importers; `review.py` is the publish filter;
  `handover.py` serves an approval page; `embed.py` makes the vectors for search by meaning;
  `migrations/` is the schema.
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
- It reads Open WebUI 0.13 and 0.14, which keep messages and tags in different tables. Upgrading from one to the other
  stores nothing twice. If most chats suddenly have no text, because the layout changed again, the import fails.
- If Open WebUI also goes through LiteLLM, add its key alias to `SKIP_SOURCES`, or each chat is stored twice.
  Chats Open WebUI never saves (temporary ones), or that are deleted before the next run, are then not archived.

## Import Claude Code sessions

    python3 -I src/archive/claude_code_filter.py --count                        # only counts; stores nothing
    python3 -I src/archive/claude_code_filter.py | bin/import-claude-code.sh laptop

- Claude Code's transcripts (`~/.claude/projects`) hold every tool's output. `claude_code_filter.py` runs on the machine
  that has them and prints only what a person typed and Claude's text answers, with their dates, model and title. Tool
  calls and output, thinking, reminders, summaries, subagents and messages from other sessions stay there.
- For another machine, copy that one file there (it needs Python 3.9 and nothing else) and run it over SSH. It takes no
  input, so give the key `restrict,command="python3 -I /path/to/claude_code_filter.py"` in `authorized_keys`: then the key
  can do nothing else.
- Sessions nobody typed in, such as `claude -p` jobs, are counted and left out. So is the prompt that `claude --bg` was
  started with, and text Claude Code marks as not typed.
- What a person pasted is kept, and an answer can quote a tool's output. `mask.py` covers both.
- A second run adds only what is new. A forked session repeats earlier messages: they are stored once.
- Claude Code deletes transcripts after 30 days unless `cleanupPeriodDays` in its settings says otherwise, so run this more
  often than that.
- If Claude Code also goes through LiteLLM, add its key alias to `SKIP_SOURCES`, or each session is stored twice.

## Import a data export

Ask ChatGPT for your data (Settings, Data controls, Export data) and put the zip it sends in `exports/inbox`:

    bin/import-exports.sh --count    # how many chats, from when to when; stores nothing
    bin/import-exports.sh            # import, then keep the zip read-only in exports/raw

- Git and the image build ignore `exports/`. The zip is read in place and never unpacked, and nothing in it is
  used as a path.
- Of each chat the branch ChatGPT shows is kept, in order and with its own dates. Thinking, tool calls, tool output,
  custom instructions and hidden messages are not. Pictures and attachments are kept by name only.
- Importing the same or a newer export adds only what is new. To read a kept zip again, name it:
  `bin/import-exports.sh exports/raw/<file>.zip`.
- `mask.py` knows the secrets of today. An old chat can hold an old password, so read the filter's `credential`
  reasons after an import.
- To add a service, write a module like `chatgpt.py`, with `ENGINE`, `files()` and `chat()`, and list it in `PARSERS`
  in `exports.py`. If the chats are your own, add its engine to `ENGINES` in `review.py`.

## Tags: choose which new chats are archived

Off by default: without `TAGGING_SINCE` in `.env`, every chat goes into the archive.

With a date there (`2030-01-31`, or `2030-01-31T00:00-05:00`; a date alone is midnight UTC), a chat that starts from then
on is masked and stored in a separate schema, `waiting`, until its verdict is known:

- `archive`: `waiting.land(engine, source_id)` moves it into the archive in one transaction. A chat that is in both places
  is merged without doubles.
- `left out`: it stays in the waiting room. `waiting.clean_up()` deletes its text 90 days after its last message.
- `undecided`, or no verdict: it waits. New messages undo a verdict, unless it was set by hand.

`waiting.verdict` holds the tags and the verdict without any text, and is kept, so that an importer that offers the same
chat every night does not bring it back until it has something new.

A person's own mark decides at once and is never overruled: `#archive` or `#skip`, as a word by itself at the end of a
message they typed (the last one counts), else at the end of the chat's or session's name, else the tag `archive` or
`skip` on an Open WebUI chat, or on a LiteLLM request (the header `x-litellm-tags`, or `tags` in its metadata). A mark inside a text, in an answer or in a system message does not count. Open WebUI's own
tag generator, when it is on, replaces a chat's tags after each answer; the typed mark is safe from that.
`bin/import-open-webui.sh --count` says how many chats have tags and marks, and stores nothing.

Every other chat gets its tags from `tag.py`, run nightly after the imports:

    bin/tag-chats.sh          # chats without a verdict; then moves or cleans up
    bin/tag-chats.sh --all    # every waiting chat not marked by hand again, after changing TAG_LIST
    bin/tag-chats.sh --trial  # what the archived chats would get. Stores nothing, prints ids and tags as JSON lines

- `TAG_LIST` in `.env` is your list: `name = archive = what it covers | name = leave = what it covers`. The last part ends
  the question "Is the main subject of this chat ...?", so write it that way and keep it narrow. A chat can have several.
- `CALLER_TAGS` gives a LiteLLM caller fixed tags instead: `caller=tag+tag,other-*=tag`.
- The same local model as for publishing answers one yes-or-no question per tag. It reads one overview of at most 5,000
  characters: the title, what the person typed and the start of each answer, shortened evenly in a long chat.
- **One archive tag is enough to archive.** A chat is left out only when a tag fits and every tag that fits is a leave-out
  one. When the model is unsure about an archive tag, or no tag fits, the chat is archived.
- When the model is away, nothing is decided and the next run tries again.

- Chats that started before the date, and chats that are already archived, go into the archive as before.
- Search, the vectors, the publish filter and the approval page have no rights on `waiting`. The role `archive_tagger` can
  read what waits, write a verdict that is not by hand, move and clean up. It has no rights on the archive.
- To go back, empty the setting and restart. What still waits stays there until it is moved.

## Vectors for search by meaning

    bin/embed.sh    # questions and answers that have none yet; run it nightly, after the imports

- An embedding model turns each text into a vector, and texts about the same thing get vectors close to each other. The
  model sees everything in the archive, so **run it on your own machine**, behind LiteLLM. `EMBED_KEY` is a LiteLLM key
  that may use that one model; the job refuses to start with a key that may use more, or none. Give that model no
  fallbacks.
- It must return 768 numbers. `embedding.py` holds the two words nomic-embed-text wants before a text.
- A long message is cut into pieces of at most 1,500 characters, where a paragraph, line or sentence ends, and each
  piece has its own vector. Messages with more than one: `select message_id, count(*) from message_embedding group by 1
  having count(*) > 1`.
- The job's login can read questions and answers and add vectors, nothing else. When a text is changed, for example to
  mask a secret, its vectors are deleted and the next run makes new ones.

## Choose what may be published

Nothing leaves the archive by itself. `review.py` sorts your own chats (not the gateway's calls) into *ready for
approval* and *held back*, and a chat is copied into the separate `published` schema only when you approve it.

    bin/review-chats.sh          # chats that are new or changed
    bin/review-chats.sh --all    # every chat, after changing the rules or PRIVATE_WORDS

Run the first one nightly, after the imports. It fails only when the model is away; a chat the model has no clear answer
for is held back.

- Fixed rules hold back credentials, IP and hardware addresses, internal host names, email addresses, phone
  numbers, street addresses and the names in `PRIVATE_WORDS` (`kind:word`, separated by commas; the kinds are
  `work`, `people`, `address` and `network`). A chat model on the same machine (llama.cpp's server, port
  `LOCAL_MODEL_PORT`, default 8080) judges the rest. If it is unsure or does not answer, the chat is held back.
- `REVIEW_SKIP_SOURCES` in `.env` lists sources (the names given to `import-claude-code.sh`) whose chats are never sorted, so they
  never reach an approval page. It must be set, even if empty.
- The filter's container has no way out to the internet, so chat text cannot leave the machine.
- A held chat can be approved with an override, except one that may hold a credential.
- A chat that changes after it was approved leaves the copy at once and waits again.
- Rows in `never_publish` (engine, source id) keep a chat out altogether.
- `archive_public`, the role for a public site, can read the copy and nothing else. `bin/published-chats.sh` uses
  it to print the approved chats as JSON for a site builder. A withdrawn chat is missing from the next print.

### An approval page

The `handover` service lets a page of your own, such as a private blog, show the chats and pass on your decision.
The page gets no database login. It joins the Docker network `query-archive-handover` and sends
`Authorization: Bearer <HANDOVER_TOKEN>` to `http://query-archive-handover:8000`:

| Request | What it does |
|---|---|
| `GET /chats` | `chats`: every checked chat without a credential, with its digest, state, reasons and decision, and without system and tool messages. `waiting`: ids of chats that changed and are not checked yet |
| `POST /search` | `{"words": "..."}`, and optionally `meaning` (true: the 50 chats closest to the question, whatever words they use), `questions` (true: only what the owner wrote), `engine` and `year`. `chats`: ids, best match first, at most 500. `by`: `meaning`, or `words` if that was asked for or the model did not answer. `passages`: by meaning only, for each chat the closest passage, as the number of the message in `/chats` and the character it starts at. `engines`: every value `engine` can have. No text, so the page shows its own copy |
| `POST /chats/<id>/approve` | `{"digest": "...", "override": false}`. 409 with the reason when the chat changed, is held back without the override, or is not up for approval |
| `POST /chats/<id>/withdraw` | unpublish, or keep private |
| `GET /left-out` | `chats`: every chat its tags kept out of the archive, newest first: `id`, `started_at`, `engine`, `source`, `tags`, `set_by`, `days_left` until its text is deleted, and `title`, null when it may hold a credential. No messages |
| `POST /left-out/<id>/archive` | the owner wants it after all: marks it by hand and moves it into the archive. 409 when it is not in the list any more |

- A chat in neither list must be removed from the page: it may hold a credential, or is not to be published.
- Send the digest of the text that was on the screen, and only when the owner presses the button, never from a job.
- Whoever has the token can approve. Keep it, and the network, to that one page.

Without a page, as `archive_owner`:

    select conversation_id, state, reasons, decision from review order by 1;
    select publish_approve(<id>, conversation_digest(<id>));        -- add ", true" to override a hold
    select publish_withdraw(<id>);                                  -- unpublish, or keep private

The filter misses things. Read a chat before you approve it.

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
