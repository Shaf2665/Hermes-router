# Managed sessions preview

Set `HR_MANAGED_SESSIONS=1` and restart the router to enable the session metadata
API. Set `HR_SESSION_DB` to a dedicated file in a private, persistent directory.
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
| `DELETE /v1/sessions/{id}` | Delete the metadata. Returns 204. Existing backups retain their copies until removed. |

An unknown, expired, or other key's ID returns 404. An invalid key returns 401.
Invalid input returns 400, a reached per-key quota returns 429, and a database
failure returns 503. The preview allows up to 100 active sessions per key. They
expire 30 days after creation and are pruned when a caller creates a session.

This preview stores metadata only. Continue supplying full history to existing
inference endpoints. Managed turns, transcript history, and context compaction
are future work. The database is local to one Hermes installation.
