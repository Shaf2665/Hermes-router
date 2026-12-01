# Integration and open issues

## Status on December 1

The VM serves merged main `f530204`. All three configured providers reported
ready after the update. Authenticated model discovery and reasoning discovery
both succeeded. The draft remains separate from the live service. On the same
VM, an isolated container passed 68 reasoning, session and supervisor tests at
`718b43a` using test fixtures.

| Issue | Available in the draft | Next completion gate |
| --- | --- | --- |
| #46 | Strict response validation, opt-in Anthropic summaries and exclusion of private reasoning from the response cache | Bind private tool-turn state to its originating model, provider and caller. Verify ordinary and streamed continuation and incompatible failover. |
| #47 | Durable app-owned sessions, retry protection, tool pairing, windowing, live quota and retention settings, aggregate monitoring | Add opt-in, metered summary checkpoints. Test storage failures, migrations and runtime overhead. |
| #48 | A disabled-by-default supervisor with local enable, disable, status and uninstall commands. A rate limit produces a session ID for manual review. | Verify quota exhaustion and enforce a hard spending limit for tool calls before automatic API fallback. Exercise exact-session resume across supported systems. |

## Merge sequence

1. Merge [#56](https://github.com/Shaf2665/Hermes-router/pull/56) first. This brings
   the installation and server guides in line with main and establishes the
   sidebar and extension guide structure.
2. Update [#49](https://github.com/Shaf2665/Hermes-router/pull/49) on that base.
   Preserve #56's model-picker tutorial and Docker restart guidance.
   Insert #49's reasoning preference section into both extension guides and
   keep its reasoning links and sidebar entry. The local integration branch
   resolves these two conflicts.
3. Require the reasoning and Responses regression tests, dashboard browser
   tests, extension checks, website build, and the coding CLI bridge check on
   the combined tree. Verify restart with the repository Docker smoke script
   where a Docker daemon is available. Keep #46 open after #49 lands.

## #46 — Reasoning continuity and summaries

- Verify the current contracts for native Anthropic, Gemini, DeepSeek, and Kimi.
  Start with one provider and add loopback fixtures for a streamed and ordinary
  tool loop. Track which provider, model, key scope, session and turn produced
  each continuation block. Use an expiring opaque reference or authenticated
  envelope so a client cannot inject or redirect opaque provider state.
- Bind opaque continuations to compatible upstream candidates and fail before
  forwarding if none is eligible. Keep portable history usable across
  providers. Cover tampering, expiry, cross-key use, stream cancellation,
  cache isolation, replay and incompatible failover.
- Direct Anthropic chat now supports explicit provider-supplied summaries for
  compatible thinking modes. Extend summaries only to transports with a verified
  public summary contract. Keep private state out of responses, logs and
  managed transcripts.
- Verify output ceilings and cost admission per transport. Document the
  subscription Codex transport's limit or implement enforceable ceilings if
  the upstream contract supports them.

## #47 — Persistent conversations

1. Establish opt-in metadata CRUD, application-key ownership, versioned
   SQLite storage, quotas and retention. The first slice is on the local branch.
2. The text-only preview adds transactional turn admission with a per-session in-flight gate and a
   unique idempotency key scoped to the session. Persist an immutable request
   digest. Return committed results on matching retry, and surface uncertain
   work after a crash so retries cannot repeat an upstream request silently.
3. The preview reuses access, budget and confirmed-capacity checks, pairs tool
   results by call ID, and streams only committed tool results as actionable
   output. Extend provider and failure-mode coverage before release.
4. The preview supports rejection and explicit windowing. Add opt-in
   summaries with metered cost and a checkpoint boundary, preserving protected
   instructions and whole tool-call/result groups.
5. The application-key-owned dashboard supports list, inspect, rename, export
   and delete. The admin dashboard applies retention and quota changes live.
   Metrics expose database size, availability, active sessions and turn states.
   Test restart, concurrent
   writes, key revocation, retention, corruption/disk-full, CSRF and script
   injection. Measure latency and storage impact and document SQLite backup
   and single-instance limits.

## #48 — Opt-in Claude Code handoff

1. Implement packaging and a supervisor isolated from router and VS Code
   entry points. Start only explicitly configured local installations with
   a per-installation lock, ownership checks and bounded health/preflight.
   Reuse healthy routers and isolate secrets to the child process.
2. Validate bounded StopFailure hook events tied to the supervised process
   and exact session UUID. The documented hook exposes a generic rate-limit
   class and optional details. Require a verified quota-exhaustion signal
   for automatic switching. The isolated supervisor preview reports generic
   rate limits after the child exits and prints the session UUID for review.
3. Require an eligible Claude model and an enforceable per-key cost budget.
   Current cost-limited keys reject tool calls, so the coding workflow cannot
   use that budget gate yet. Keep the supervisor on the manual review path
   until bounded tool-call and Anthropic pricing admission are supported.
   Verify the original process exited and the exact session is resumable.
   Resume only with explicit child settings and without replaying the last
   request. Preserve shared Hermes processes and native client settings.
4. Test the supervisor and verified hook signal with native CLI versions on
   Linux, macOS and Windows, using localhost stubs for inference. Exercise
   partial tool execution, competing events, Ctrl-C and expired budgets.
   Run current bridge, router and VS Code regression gates before release.
