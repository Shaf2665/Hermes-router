# Managed sessions preview

Set `HR_MANAGED_SESSIONS=1` and restart the router to enable the managed sessions
API. Set `HR_SESSION_DB` to a dedicated file in a private, persistent directory.
Admins can also change **Settings → Save conversations on this router** and
restart. Explicit service environment variables take precedence over the saved
environment file on startup.
The default is `sessions.db` alongside `HR_USAGE_DB`, including on the Compose
data volume. Use SQLite 3.35 or later. Back up the database using SQLite's online
backup facility or while Hermes is stopped. Treat backups as sensitive and apply
the same filesystem permissions and retention practices to them as to the live
database.

Every request requires the owning application key. The administrator key and
dashboard cookie grant no access. A revoked application key cannot use the API.
Keep secrets out of titles and metadata. Use HTTPS for connections off loopback.

| Method and path | Behavior |
| --- | --- |
| `POST /v1/sessions` | Create a session from an object such as `{"title":"Build notes","metadata":{"project":"web"}}`. Returns 201 and an opaque ID. |
| `GET /v1/sessions?limit=25&cursor=…` | List the caller's active sessions. Omit the cursor for the first page and use `next_cursor` to continue. |
| `GET /v1/sessions/{id}` | Return title, metadata, and creation, update, and expiry times as Unix seconds. |
| `PATCH /v1/sessions/{id}` | Replace the supplied title and/or metadata. Fields omitted from the request keep their current values. |
| `DELETE /v1/sessions/{id}` | Delete the session and its stored turns. Returns 204. Existing backups retain their copies until removed. |

An unknown, expired, or other key's ID returns 404. An invalid key returns 401.
Invalid input returns 400, a reached per-key quota returns 429, and a database
failure returns 503. The default is 100 active sessions per key
(`HR_SESSION_MAX_PER_KEY`, range 1–1000). Sessions expire
`HR_SESSION_RETENTION_DAYS` after creation (default 30, range 1–365) and expired
records are pruned when a caller creates a session. Changes to retention affect
new sessions. Keep the database on a volume with adequate space.

## Send and resume a managed turn

With sessions enabled, the administrator's `/metrics` endpoint reports database
availability, allocated database bytes, active sessions and their turn counts by
state. Expired sessions are excluded from counts. Database size includes space
SQLite can reuse. These gauges carry no session, app, model or transcript labels.

Post `{"content":"What should I do next?","max_tokens":256}` to
`/v1/sessions/{id}/messages` with a unique `Idempotency-Key` header.
Send only the new user message. Hermes reconstructs the committed history and
routes it using the application's model scope, rate limits, and budget. The
response includes the turn ID, assistant text, provider, model, and any reported
token counts. The request must fit the confirmed context and output budgets of
the eligible pool. By default, the router rejects oversized history before
forwarding. Set `"context":"window"` to omit the oldest complete interactions
until the request fits. `omitted_turns` tells you how many turns were omitted.
Windowing leaves the stored transcript intact and always keeps the new message.

`GET /v1/sessions/{id}/messages?limit=25&cursor=0` lists ordered turn records.
Use the returned `next_cursor` for the next page. Committed records include
user input and assistant output. Failed and pending records include status, timing, and any completed summary checkpoint. The default limit is 100 turn records per session
(`HR_SESSION_MAX_TURNS`, range 1–200). Quota and retention settings are read
at startup. With sessions enabled, administrators can also change these limits
in **Settings → Saved conversations**. A change takes effect on the next
admission. Existing expiration dates and completed turns are preserved.

The same controls set a per-key limit on sessions sharing a project label
(`HR_SESSION_MAX_PER_PROJECT`, default 1000), the maximum characters in an
individual new input (`HR_SESSION_MAX_MESSAGE_CHARS`, default 16384), and
the maximum main SQLite file size in MiB (`HR_SESSION_MAX_DB_MIB`, default
0 for unlimited). An existing larger database remains readable. This limit
reserves no disk space and excludes journals and backups. Project labels
organize an application's sessions. Separate application keys isolate tenants.

Use `GET /v1/sessions?q=orchid` to search your titles, IDs and project labels.
Add `?usage=1` to a session detail request to see its last model, state, and
available usage totals. Costs use the router's configured prices when the
provider supplies both input and output counts. Missing measurements stay
unknown. The Sessions page also accepts follow-up text, a context policy, and
an output limit. Tools use the documented API.

#### Local performance measurement

`python tests/benchmark_managed_sessions.py` compares 20 sequential turns
against the same in-process mock provider, each mode in a fresh Python process.
One Windows run measured median request times of 42.64 ms with client-supplied
history and 66.22 ms with durable history. Peak traced Python allocations were
40.98 MiB in both runs. The managed database used 40 KiB. The stateless run
created no session database. These figures include tracing overhead and exclude
network latency and external inference.

A matching retry returns the committed result without forwarding. Changing
the body or reasoning preference under the same key returns a conflict.
A concurrent request or an interrupted operation with an uncertain outcome
leaves a pending record. Review it before choosing to continue in a new
session. A failed turn's key cannot be reused. A pending turn does not
automatically retry after a server restart. If you delete a session while a
turn is in flight, the provider may finish and charge for that turn, but
Hermes cannot attach the result to the deleted session.

The **Sessions** link in the router dashboard opens an application-key-owned
view. Enter the owning key to list, inspect, rename, export, or delete a session.
The browser holds the key only until you clear the view or leave the page.

### Tool turns and streams

Declare client-executed function tools in the Responses tool format, for
example `"tools":[{"type":"function","name":"weather","parameters":{"type":"object"}}]`.
When the output contains `tool_calls`, the client may execute those calls.
Use the next request to send `tool_results` instead of `content`, such as
`[{"call_id":"call_1","content":"24C"}]`. Include exactly one result for
each outstanding call and declare the functions used by retained tool history.
Hermes never runs a tool. Compatible providers must have confirmed tool
support. Existing budget admission may reject tool requests on keys with hard
token or cost limits.

Set `"stream":true` for server-sent events. A `session.delta` contains
provisional assistant text. Only `session.committed` provides the result or
client-executable tool calls. `session.error` signals an incomplete or
uncertain operation. An interrupted stream leaves the turn pending, and a
matching retry of a committed stream returns only the terminal event.
Windowing always preserves the current user interaction and its complete
tool call and result sequence.

### Extractive summary checkpoints

Set `HR_SESSION_SUMMARY_MODEL` to an exact enabled `provider::model` with confirmed
context limits, for example `openai::gpt-4o-mini`. Clients opt in on each turn
with `{"content":"Continue","max_tokens":256,"context":"summarize"}`. Hermes first
reuses the latest checkpoint, when present. If the resulting request fits, it
makes only the main inference call. On overflow it separately admits and meters
a selection call against the application's key, provider and model scopes, rate
and spending limits. Only the configured model receives selection requests.

The selector receives up to 24 whole historical user or assistant texts that
fit the budgets. It may choose up to three message indices. Hermes validates
those indices, retrieves the exact quotations from the original transcript,
and labels each with its speaker. It treats quotations as untrusted historical
data. The current user interaction and its tool calls and results stay together.
A checkpoint is selective and can omit earlier decisions. The complete transcript
remains available for audit through the owning key.

A compacted result includes a `checkpoint` with `covered_messages` (exclusive
boundary in the zero-based flattened public message history), `message_indices`,
`generated_on_turn`, provider, model, token `usage`, `usage_source`, and estimated
`cost_usd` (null for unknown prices). Missing upstream counts use a byte-based
input estimate and the requested output ceiling. Reused checkpoints repeat their
original generation turn and cost. Count each generation once. The generating
turn also records the checkpoint before main inference, including when main
inference subsequently fails. A committed idempotent retry replays the original
result without either call. Reject and window policies always use original history.

An unavailable or out-of-scope configured selector returns 503 on selection.
A current interaction or quotation that cannot fit returns 400. Invalid selector
output returns 502 and the selection call can still incur usage. A failed or
pending turn follows the same retry rules as other managed turns. SQLite schema
version 4 adds a nullable checkpoint column in the startup migration. Take a
backup before upgrading.

Stateless inference endpoints continue to use client-supplied history. SQLite
storage is local to a single installation.
