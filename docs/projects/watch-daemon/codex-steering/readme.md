---
status: completed
priority: now
---

# Notify active Codex turns about queued messages

Keep full messages in Codex's durable queue and tell an active turn when it needs to finish to receive them.

## 1. Problem

A successful `codex queue --resume` submission proves queue acceptance, not delivery into an active turn. An agent that keeps working or waits for an inbox answer can leave that answer queued indefinitely. The oldest pending batch also holds later events behind it.

## 2. Solution

Keep queue/resume as the only transport for full watch events, inbox updates, and agent messages. After a batch is queued, send an advisory `turn/steer` notice to its active destination. The notice counts the waiting pull request updates, inbox updates, and agent messages. It asks the agent to leave its work safe and end its turn so the queued messages can arrive.

The notice contains no message body or batch acknowledgment marker. It grants no authority to peer messages and cannot consume a batch or settle an inbox claim. The normal queued prompt and its existing acknowledgment remain authoritative.

### 2.1 Scope and authority

All three message categories can need an active agent's attention, so all contribute to the notice. Claude Code keeps its existing delivery. The adapter supports the running local Codex daemon and leaves queue/resume working when advisory steering is unavailable. It starts no replacement server, resumes no thread through RPC, and changes no hook trust.

### 2.2 Delivery flow

1. Claim and queue a batch through the existing dispatcher.
2. On a later daemon pass, while that batch remains `queued`, count its eligible items and eligible items waiting behind it. Hash their stable keys as the notice signature.
3. Reserve that signature under the session lock. Schedule the notice in the same four-worker pool used for queue submissions, outside the daemon pass and session lock.
4. Ask the registered native executable for `app-server daemon version`. Connect to its absolute, user-owned local control socket using Codex's documented WebSocket transport. Initialize the connection, read the exact destination thread, and read its newest turn without loading history items.
5. Steer only a matching active turn, using `expectedTurnId`. If the server rejects the request, read once more and retry only when a different turn is active. An idle or unloaded thread gets no notice and no new model turn.
6. Record the advisory result separately. Keep the full batch `queued` and retain its claims until its normal exact-message acknowledgment or transcript confirmation arrives.

### 2.3 Connection and failure behavior

A missing socket, unsupported API, or failed connection leaves the queue intact and reports `unavailable`. Retry an unavailable, idle, or rejected notice after a minute while eligible work remains. An accepted notice is not repeated for the same work. New waiting keys can produce another notice, at most once in ten seconds.

A disconnect after the steer might have been written is `uncertain`, and that signature is not automatically replayed. A daemon restart with a reserved notice treats it as uncertain too. These rules concern only the advisory: queue retry, receipt recovery, inbox settlement, and explicit retry retain their existing behavior.

All native process and socket work has a five-second overall deadline. Socket discovery uses at most two seconds. No notice work or RPC runs for a session without an accepted queued batch.

### 2.4 State and components

`codex-notice.json` records the signature, reservation time, counts, result state, and destination turn ID when known. It contains no message bodies. Pending batches and receipts keep their existing format. `project watch status` shows the notice result separately from queue delivery, and its JSON reports the notice record.

- `src/projector/codex_notice.py` implements the bounded local WebSocket client and advisory steer.
- `src/projector/codex_watch.py` schedules and deduplicates notices within the existing worker bound.
- `src/projector/cli.py` shows advisory status.
- `tests/test_codex_notice.py` exercises the native protocol boundary with temporary sockets.
- `tests/test_codex_watch.py` verifies queue and receipt invariants.
- `tests/codex_notice_smoke.py` provides the opt-in disposable-thread test.

## 3. Why this design

Queue/resume already owns durable delivery, restart recovery, and idle wakeups. Keeping that path avoids a second acknowledgment mechanism and makes uncertainty in a best-effort notice independent of message delivery. Steering only counts avoids treating a peer's preview as a user instruction or a batch acknowledgment.

An active turn still controls when it finishes. The notice asks it to make its work safe and finish; the dispatcher does not interrupt tools or cancel the turn.

## 4. Acceptance criteria

| Do | Expect | Bug caught |
| --- | --- | --- |
| Queue work for an active thread | One advisory reaches the same active turn, and full input follows in the next turn | Accepted input sitting unnoticed behind active work |
| Keep the same work pending across daemon passes | No repeated accepted notice and no second queue submission | A notice storm or duplicate full messages |
| Queue another update behind the first batch | Counts change after the cooldown, without replaying the first batch | An older batch hiding later waiting work |
| Fail the queue submission | No advisory claims messages are queued | A misleading notice about input never accepted |
| Target an idle or unloaded thread | No steer, resume RPC, or new turn | Advisory polling creating work in an idle session |
| Reject the expected turn | One bounded re-read, with no repeat to the same turn | A stale-turn loop |
| Disconnect after the steer write | Uncertain advisory, unchanged queued batch, no automatic replay | A duplicate notice or incorrectly consumed inbox answer |
| Consume the full queued message | Its existing receipt and inbox settlement work normally | A notice standing in for actual delivery |

## 5. Cost

The four-worker bound includes notices. The daemon performs no new native calls without queued work. Repeated failed or idle probes are limited to once a minute per unchanged signature, and changed work can notify at most once in ten seconds. Status and diagnostics contain no prompts or response bodies.

## 6. Verification gates

Verify local connection and exact active-turn routing against the running native daemon. Test WebSocket framing, fragmented responses, ping/pong, wrong-thread responses, idle state, rejection, and a lost response against disposable fixtures. Run the opt-in native smoke test to prove that a notice occupies the original turn and the full queued message occupies a subsequent turn. It archives its disposable thread and changes no installed hook configuration or trust.

The adapter intentionally supports only the local daemon selected by the registered native executable. A custom or remote server remains unsupported for advisory notices; queued delivery remains the fallback, reported separately.

## 7. Background

The [Codex App Server guide](https://learn.chatgpt.com/docs/app-server) documents WebSocket connections over the Unix control socket, read-only thread and turn lookup, and `turn/steer` with `expectedTurnId`. The installed CLI's generated schemas define the version-specific request fields. Queue/resume continues to carry the existing batch message and acknowledgment marker.

## 8. Outcome

This change delivers queued messages with advisory steering, replacing the draft's direct delivery of inbox bodies through steer. It preserves one durable queue and one acknowledgment path. No separate inbox lane or `steered` batch state is needed.

Implementation is complete in this pull request and ships when it merges.

The native smoke test passed on Codex 0.177.3: the existing active turn received the notice, finished, and the next turn received the full queued input. The test archived its disposable thread. The native daemon uses a user-owned symlink as its socket locator; discovery verifies ownership of both that locator and its resolved socket.

The focused Codex/daemon tests verify queue and receipt preservation, deduplication, new work behind a pending batch, restart uncertainty, idle and wrong-thread behavior, turn replacement, fragmented WebSocket responses, ping/pong, and a lost steer response. Ten registered idle fixtures, scanned ten times, create no notice job or native process. Plugin validation, hook tests, and hook typechecking pass; the full Python gate remains in the required `check` CI job.

Remote and custom app-server discovery remain outside this implementation. Those sessions retain queue delivery without a guaranteed advisory notice. The agent decides when it is safe to finish; no tool cancellation or forced interruption is added.
