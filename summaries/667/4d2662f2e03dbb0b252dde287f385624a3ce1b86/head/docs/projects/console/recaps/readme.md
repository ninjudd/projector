---
status: completed
priority: now
---

# Show session recaps in the console

The console describes each session with a saved native recap or a cached
recap generated through that session's agent provider.

## 1. Problem

The console shows a session's native title, pull request count, and newest
open inbox question or request. The inbox text says what needs an answer,
but it rarely explains the session's work. With no open item, the
description is a dash even when the agent has made useful progress.

Claude Code already saves the recaps it displays in its terminal. Codex
also generates recaps, but its terminal keeps those results in memory.
The native picker fields called `summary` and `preview` can contain a
title or opening prompt, so neither field establishes current progress.

## 2. Solution

Use the description column for a short recap of the goal, progress, and
remaining work. Read Claude's saved recap first. When it is missing or
outdated, generate a recap in an isolated native agent request and cache
it locally. Use Codex's existing recap prompt and output contract as the
reference for both providers. Keep questions and requests in the selected
session's panel, with their existing ordering and controls.

### 2.1 Display and refresh

1. The console reads metadata outside its drawing lock. Extend the
   existing `SessionMetadata` reader to identify the most recent completed
   conversation exchange and any saved Claude `system` / `away_summary`
   record. Associate a saved recap with the completed exchange preceding
   it, never with later work. Ignore subagent transcripts. Respect
   `CODEX_HOME` and `CLAUDE_CONFIG_DIR`, and retain incremental file cursors.
2. Show a recap that covers the latest completed exchange. If neither
   recap does, keep the most recent valid recap while the agent works or a
   refresh waits. Prefer the candidate that covers more recent work;
   prefer the saved native recap when both cover the same exchange.
3. Before the first recap, show a one-line excerpt of the latest
   substantive user request, then the registered agent summary, then an
   empty description. Exclude hook injections, watch events, tool results,
   and compaction text from the request fallback. A native picker preview
   is a fallback only when the adapter identifies it as user text.
4. Flatten whitespace, remove terminal control sequences, and fit the
   description into the existing column. Append the recap's next action
   when present. Keep the title, colors, selection, row order, and inbox
   panel behavior intact. Do not add a recap header or a permanent status
   line. The footer exposes recap details on demand for both managed and
   external agent sessions, as described below.
5. While the console lists a session, renew a 60-second demand lease at
   most once every 30 seconds. A missing or outdated recap queues the
   latest eligible completed exchange. Saved native recaps remain readable
   when generation is disabled or unavailable. Generic processes use their
   registered summaries and never trigger agent generation. Queuing uses
   `watch.ensure_daemon` so the existing daemon can start when needed.
6. The watch daemon starts a short recap worker when demand is live, the
   source is idle, and the generation limits allow it. A new user turn
   cancels pending work for the older exchange. A running job checks the
   source revision again before publishing; an obsolete result is dropped.
   Closing every console lets demand expire and stops new recap jobs.

Add `p recap` to the home-list footer when an agent session is selected,
and to an external agent's panel footer when no drawer or input field is
open. Pressing `p` replaces the footer hints with read-only recap details:
source, age of the work covered, refresh state, and any failure and retry
time. With no recap, show the fallback source and why generation is
unavailable or waiting. Keep details within the existing single footer
line; use left and right arrows to page through longer details. Every
home-list selection change keeps details open for the newly selected
agent, starting at the first page, regardless of the navigation key or
mouse action. Selecting a generic process closes details and restores the
hints. Escape restores the hints without moving the body or changing
selection, drawer state, or scroll position. Managed chats expose the same
details through the existing up-arrow options and `p Details`, preserving
the prompt draft.
Generic processes have no recap action and never trigger generation.

The source revision identifies the backend, native session, history epoch,
and last completed exchange. A rewind, replacement, or truncation
invalidates recaps that cover removed history; show the fallback until a
valid recap is available. File modification time alone is not a revision:
tool output and metadata updates do not establish a completed turn.
Managed sessions use `runtime_store` outcomes. Native
adapters use the runtime's recorded turn boundaries and hook activity.
Use the registered transcript path for Codex and its native read APIs
when the history format needs them. Read APIs must not resume a thread.
An adapter that cannot establish completion or idle state retains the
cached description and does not generate speculatively. Record current
prompt and turn completion in the existing hook path when the native
transcript alone cannot establish them; a `SessionEnd` hook is not proof
that a turn completed.

### 2.2 Isolated generation

The recap worker reads up to eight recent user-visible exchanges, with a
32 KiB ceiling for the complete request, including instructions. Select
recent exchanges first and excerpt oversized messages at Unicode
boundaries. Omit tool output, reasoning, credentials, and injected system
instructions. Treat the excerpted conversation as data. Ask for the active
goal, completed progress, material limitations, and a next action only
when the conversation supports one. Preserve the user's language.

| Backend | Request and isolation |
| --- | --- |
| Codex | Use the existing app-server transport and configured authentication. Start an ephemeral thread with explicit recap instructions, disable built-in tools, MCP servers, plugins, hooks, project instructions, and environment access as the native temporary request does, and use `turn/start` with an output schema. Detach the temporary thread after success, cancellation, or timeout. Never resume the source thread to generate its recap. |
| Claude | Use the optional Python Agent SDK environment and the signed-in native executable. Run one isolated query with explicit summary instructions, no tools, no MCP servers, no loaded project settings or plugins, and transcript persistence disabled. Never pass the source session as `resume` or `continue`. Parse and validate the same output contract as Codex. |
| Other process | Read its Projector registration; do not start an agent. |

Use the source session's recorded model and provider when available;
otherwise use that backend's configured default. Do not switch providers
or fall back to separately billed API credentials. A missing dependency,
unsupported isolation option, or unavailable login leaves the cached text
usable. Report the reason in the recap details from § 2.1, without opening
a login flow, installing packages, or posting an inbox item.

Share the Codex JSON-RPC transport and process cleanup with
`runtime_backends.py`, but separate opening a connection from starting or
resuming a conversation. The recap client must not call the managed
backend's current `open()` unchanged: it resumes the source session.
Auxiliary requests never register a session, start Projector hooks, deliver
watch events, or enter `runtime_store.commands` or the main conversation.

### 2.3 Cache and ownership

Store `recap.json` beside the session's existing watch state. Use the
existing lock and atomic JSON helpers. All consoles read the same cache;
the daemon coordinates a single worker per machine. Keep the last valid
recap when a job fails. Removing a session's state removes its recap too.
Recaps stay local and are not added to relay presence, Git, or the site.

| Record | Fields and meaning |
| --- | --- |
| Recap | `schema_version: 1`, `session`, `backend`, `epoch`, `source` (`claude-native` or `generated`), `revision`, `through_at`, `generated_at`, `summary`, and nullable `next_action`. `summary` is nonempty and at most 700 characters; `next_action` is at most 200 characters. Normalize imported native content into this shape. |
| Pending request | Native session and backend, requested revision, demand expiry, and enqueue time. Coalesce requests for the same session to the newest revision. Do not store conversation text in the queue. |
| Attempt | Worker generation and lease, attempted revision, start time, retry time, and a bounded diagnostic. Keep it separate from the last successful recap so failure cannot erase the description. |

Fence publication by both worker generation and source revision under the
session lock. Record the attempt before starting a model request. A
daemon restart respects an unexpired worker lease. An expired attempt
receives the same backoff as a failed job, so a crash cannot cause a retry
loop. Check that the native session and backend still match before reuse.

### 2.4 Limits and settings

| Setting or limit | Behavior |
| --- | --- |
| `console.recaps.generate` | Defaults to `true`. Setting it to `false` disables queued generation and cancels running jobs; saved native recaps and cached results still display. Resolve it through Projector's existing configuration rules for the session's actual directory. |
| Session interval | Start no more than one generation attempt per session every five minutes, including failed and interrupted attempts. |
| Machine interval | Run one job at a time and start no more than one per minute. Service waiting sessions in order; coalescing an update keeps its place. |
| Request lifetime | Allow 40 seconds for setup and generation, then at most five seconds for cleanup. Interrupt an acknowledged running turn, detach it, and reap owned child processes on timeout or cancellation. |
| Failure backoff | Do not retry a failed revision for 30 minutes. Respect a later provider quota reset when available. A new revision still observes the session and machine limits. |

### 2.5 Components

| Component | Change |
| --- | --- |
| `src/projector/session_metadata.py` | Read saved native recaps, bounded visible history, and revision markers for both native and managed rows. Keep display metadata separate from the registered agent summary. |
| New `src/projector/recaps.py` and `recap_worker.py` | Own selection, cache records, demand, scheduling, leases, limits, and isolated generation. |
| `src/projector/runtime_backends.py` | Share the native transport and cleanup without resuming the source conversation; add isolated recap requests. |
| `src/projector/watch.py` | Coordinate recap workers without waiting for model calls in the daemon loop. |
| `src/projector/console.py` and `agent_console.py` | Replace the home-row inbox headline with the selected recap or fallback, request refreshes outside rendering, and add the footer recap action for home rows and external panels. Share its diagnostics with managed chat details. |
| `src/projector/config.py`, `docs/cli.md`, and `docs/agents.md` | Define the generation switch, defaults, usage cost, local storage, and fallback behavior. |
| Console, runtime, and new recap tests | Exercise the observable cases in § 4 with temporary stores and controlled provider boundaries. |

## 3. Why this design

The existing metadata reader already caches native title and directory
records. Extend that path rather than scan every transcript on each draw.
Keep the registered summary for generic processes and agent discovery;
generated prose must not replace a summary an agent explicitly registered.

The watch daemon already coordinates detached runtime workers. A short
auxiliary worker keeps model latency and failures away from delivery and
terminal input. A per-machine scheduler also prevents two consoles from
paying for the same work. Use the optional agent environment so the core
CLI keeps its standard-library-only installation.

Reading a native recap avoids duplicate generation. Codex's temporary
request supplies a reference for the fallback without changing the user's
conversation. Screen scraping, private remote metadata, and a custom
Codex build are unnecessary dependencies. Picker titles and compaction
summaries remain unsuitable as claims about current progress.

## 4. Acceptance criteria

| Exercise | Required result and bug caught |
| --- | --- |
| Append an `away_summary` to a temporary Claude transcript, then append an incomplete JSON line and a newer recap. | The row shows the latest complete native recap, then updates when the partial line completes. Catches dropped native recaps, eager parsing, and metadata-only changes missed by inbox polling. |
| Render an external Claude session, external Codex session, managed session, and generic process with open inbox items. | Recaps or defined fallbacks describe each row; inbox items remain actionable in the panel. Catches the headline masking the recap or managed rows losing metadata. |
| Select external Claude and Codex rows with a saved recap, a failed refresh, and no recap after a missing login or dependency. Open `p recap` from the home list and each panel; page long details and press Escape. While home-list details are open, use each supported navigation key and the mouse to select another agent row, then a generic process. Repeat through a managed chat's up-arrow options and `p Details` with a draft prompt. | Source, age, refresh state, failure reason, and retry time appear when applicable. Every home-list selection change shows the newly selected agent's details from the first page; a generic row restores hints and offers no recap action. Opening and dismissing details preserve footer height, body, selection, drawer state, scroll position, and prompt draft. Catches stale details from a different session, diagnostics being available only for managed sessions, or moving the interface. |
| Advance only tool output, then complete an exchange, rewind it, and replace the transcript. | Only a verified completed revision becomes eligible, and removed history cannot remain current. Catches mtime-based eligibility and stale cache reuse. |
| Open two consoles, restart the daemon during a job, and leave both consoles closed beyond lease expiry. | At most one request runs, valid cache survives, and expired demand starts no work. Catches duplicate generation and jobs that outlive demand indefinitely. |
| Complete a newer turn while an older recap request is running. | The older result cannot overwrite the current cache. Catches missing revision or worker-generation fences. |
| Return malformed output, a provider limit, a hung stream, or an approval request. | Keep the last valid description, enforce backoff, stop owned processes, and expose a diagnostic. Never post an approval, retry prompt, or recap into the user's inbox or conversation. |
| Put tool results, escape sequences, watch events, a multibyte character, and oversized text into synthetic history. | The request and display remain bounded and readable; injected content cannot enable tools. Catches unsafe history selection, broken truncation, and terminal escape injection. |
| Disable generation, remove the optional environment, or provide an unknown backend. | Native and cached descriptions still work; no installation, login, or model call starts. Catches a new mandatory runtime dependency. |

Use real temporary files and SQLite stores for cache and console tests.
Replace only clocks and provider/process boundaries. Watch each new
behavior test fail under a deliberate regression before restoring the
code. Add one bounded live smoke probe per provider in a disposable
conversation; record the result and confirm the source conversation and
session list are unchanged. Do not copy personal transcripts into fixtures.

## 5. Cost

Native recap reads use file signatures and incremental cursors. Each
metadata pass reads at most the existing 256 KiB budget per changed file;
large records can take several passes. After initial discovery, unchanged
sessions perform no history parsing or model requests. Measure idle file
reads and input latency with ten synthetic sessions and a large transcript;
recap refresh must add no blocking work to drawing or key handling.

Generation consumes the configured provider's normal usage allowance.
The limits in § 2.4 bound automatic attempts to 12 per session per hour
and 60 per machine per hour, with at most 32 KiB of input each. These are
ceilings, not a refresh target. Tests with a fake clock prove repeated
redraws, repeated completion events, and failures stay within the limits.

## 6. Background and deliberate limits

The research baseline is Claude Code 2.1.332 and Codex 0.172.0. Claude's
`system` / `away_summary` transcript records hold its generated recap in
`content`; its generic SDK `summary` field can instead hold a title or
prompt. Automatic Claude recaps depend on the interactive UI, so an SDK
session needs the isolated generation fallback.

Codex's [recap implementation](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/tui/src/app/recap.rs),
[history selection](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/tui/src/app/recap_history.rs),
and [temporary request transport](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/tui/src/temporary_structured_request.rs)
establish the reference flow. Its generated protocol has no recap read
method, and the terminal inserts the result into an in-memory history
cell. Reusing a Codex terminal's already-generated result is deferred until
the runtime exposes or persists it. Follow compatible schema changes with
adapter tests; unknown records preserve the last valid description.

See [Claude session recaps](https://code.claude.com/docs/en/interactive-mode#session-recap)
and the [SDK session reader](https://github.com/anthropics/claude-agent-sdk-python/blob/main/src/claude_agent_sdk/_internal/sessions.py).
This project covers local console descriptions. Cross-machine recap sync,
new agent providers, and an upstream Codex persistence change are deferred.

## 7. Outcome

Shipped with this change. Home rows use native or generated recaps, then
substantive user requests or registered summaries. Inbox controls stay in
the panel. External rows and panels expose paged recap details through
`p`; managed chats share those details without losing the prompt draft.

The daemon coordinates demand leases, FIFO requests, attempt limits,
failure backoff, and a detached worker. Publication checks the worker
lease and source revision again under the session lock. A cold console
cannot replace a newer shared cache while its history is still loading.
Generation uses isolated native requests and adds no core dependency.
Claude's internal `StructuredOutput` formatter is permitted; external
tools remain unavailable. Codex confirms the supported runtime version
and read-only permissions before a model turn starts.

Native readers retain incremental cursors and at most eight bounded
exchanges. Records larger than 8 MiB are skipped; unsupported or incomplete
history does not trigger generation. Managed history uses completed
execution outcomes and bounded event reads. A change of managed worker
generation starts a conservative history epoch, so returning from native
control cannot reuse a recap from an earlier owner. An older cached recap
within the same owner remains valid beyond the eight-exchange input window.

Validation covers every exercise in § 4 through `tests/test_recaps.py`,
the console and runtime tests, and the two live probes in
`tests/recap_smoke.py`. The focused Python run passes 488 tests. All 25 new
behavior tests were observed failing across 23 deliberate regressions.
Both plugin validations, all 270 hook tests, type checking, plan checks,
and whitespace checks pass. The plugin validator retains its existing
optional missing-icon warning.

The disposable live probes complete in 5.5 seconds for Codex and
3.3 seconds for Claude. Both produce valid recaps without changing the
source conversation or persisting another native or Projector session.
They use the installed native authentication and optional SDK; they install
nothing and do not resume a source conversation.

`tests/recap_performance.py` measures ten synthetic sessions, including a
10 MiB transcript. One hundred idle passes open no history files, and each
changed file stays within 262,144 bytes per metadata pass. During concurrent
refreshes, the measured input-pair and footer latency is 0.479 ms at the
95th percentile and 4.999 ms at the maximum. These are observations, not
machine-independent timing assertions. The reading and generation paths
remain outside drawing and input handling.
