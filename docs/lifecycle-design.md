# Agent-bus lifecycle design (GUI-first lean model)

Status: final consensus for project `agent-lifecycle-design` after lead/reviewer
review. This document supersedes earlier `working/progress/stalled` proposals.

## 1. Boundary

Agent-bus is a durable role mailbox. It does not own GUI model runtimes and
cannot reliably distinguish a long task, an ended turn, a lost connection, or a
dead process. It therefore never infers `online`, `dead`, `working`, or
`stalled` from silence.

The governing rule is:

> Mechanically guarantee daemon-provable facts. Report unknowns as unknown.
> Do not add state machines that merely rename an unobservable condition.

## 2. Invariants

1. One session binds at most one role. One `(project, role)` has at most one
   bound session. Every role operation carries that session credential.
2. `send` succeeds only after the message is committed to SQLite. Receiver
   availability never changes send durability.
3. One delivery attempt is claimed atomically. Until client ACK, a short lease
   permits later redelivery with the same `msgid` and incremented `attempts`.
4. ACK proves that the client received the complete response bytes and required
   attachment snapshots. It does not prove that the model read, understood, or
   acted on them.
5. An ACKed request remains visible in `owed` until a `reply-to` exists or an
   explicitly authorized force release records it as abandoned.
6. Silence never releases a seat, reassigns work, or deletes mail. Only explicit
   `leave`, `quit`, `takeover`, or user/admin `eject` changes binding state.

## 3. Durable seat and mailbox facts

Seat facts:

```text
unbound
  -> register(project, role, session) -> bound

bound
  -> leave                            -> explicitly-left, still bound
  -> same-session register            -> bound again
  -> clean quit                        -> released
  -> authorized takeover/eject/force  -> released or rebound + recorded effects
```

`bus ls` reports only facts: binding, explicit leave, last bus interaction,
pending count, leased count, and owed count. It deliberately has no persistent
wait state or runtime-liveness label.

The mailbox belongs to `(project, role)`, not to one session. Pending mail
survives seat release and is inherited by a future holder of the same role.
Use a different role name when inheritance is not desired.

## 4. Lean message lifecycle

```text
pending
  -> recv atomic claim
leased(claimed_at, lease_until, attempts += 1)
  -> complete client receipt -> ACKed
  -> no ACK before expiry    -> eligible for lazy redelivery on a later recv

ACKed notification -> terminal
ACKed request      -> owed -> reply-to -> terminal
ACKed owed request -> authorized force release -> abandoned + sender notice
```

Minimum new durable fields are `claimed_at`, `lease_until`, `acked_at`,
`attempts`, and `abandoned_at`. `consumed_at` remains only as a migration mirror.
There is no `working` lease, progress heartbeat, stalled state, automatic
reassignment, or background sweeper.

`attempts > 1` makes at-least-once redelivery visible. Recipients must inspect
the stable `msgid` before repeating non-idempotent side effects.

If client-side delivery fails after claim, the CLI prints the `msgid`, attempt,
and error without ACKing. After fixing the cause, retry normally. For a
deterministic poison message, the recipient may deliberately run the printed
`ack` command to mean "accept this incomplete delivery and stop redelivery."

## 5. Send and wait

`send` never probes a receiver and never repeatedly pushes:

```text
sender -> SQLite commit -> success
```

`recv --wait --all` is the recommended client-owned, one-shot pull. The default
empty-mailbox poll interval is one second and can be changed with `--poll`:

```text
client starts recv --wait --all
  -> read-only SELECT polling while the queue is empty
  -> candidates found: brief conditional UPDATEs claim the ready batch
  -> response returned; client downloads attachments and ACKs
  -> all currently ready messages, existing owed debts, or timeout ends this call
```

SQLite runs in WAL mode. Empty waiting performs reads only, so it does not hold
a writer lock. Each poll is an independent autocommit read; never keep the loop
inside a long read transaction that could retain a WAL snapshot. The initial
SELECT is advisory: the conditional claim UPDATE rechecks every eligibility
predicate, and a zero-row result simply loops. This prevents two waiters from
leasing the same attempt.

Claim is the server's last operation before producing response bytes; no extra
server work belongs in that failure window. The CLI synchronously downloads the
response/attachments and ACKs before returning control to the model. The
payload's `ack_hint` is only the poison-message manual exit, not the normal ACK
path and not a model decision. Remote logical waits use bounded server workers
and reconnect until the requested client timeout; if a client disappears, any
orphan worker is bounded.

An existing `owed` set is returned alongside newly claimed `messages`. If debt
exists without unread mail, wait returns immediately rather than hiding it.
The agent sees both lists together and chooses the business order, because a
new message may cancel or revise old work; every request must still be settled.
The legacy single-message FIFO form remains available by omitting `--all`.

When no wait call exists, no delivery is attempted. Messages remain pending.
The next recv first pulls backlog. A future in-daemon condition variable may
replace polling as a performance optimization without changing this protocol;
it must not create a durable "agent is waiting" lifecycle state.

## 6. GUI recovery obligation

The bus cannot guarantee continuous execution or wake an arbitrary ended GUI
turn. The behavioral contract is instead:

```text
whenever a registered session is awake:
  owed + batch inbox -> inspect together -> handle/reply
                     -> recv --wait --all when collaboration continues
```

Failure to re-arm does not lose mail and is not interpreted as leave. The next
wake repeats reconciliation.

The preferred park is foreground-blocking at the agent/UI level. Keep the
current model turn open and poll the same tool/process handle until recv returns.
Do not finalize while that process continues: a detached command may receive and
ACK bytes after the model turn ends, but its completion does not reliably wake
the model. If the runtime cannot preserve the foreground block, cancel recv
before returning and perform reconciliation on the next real wake. Background
completion is never a lifecycle dependency.

## 7. Exit, inheritance, and accepted failures

- Plain quit guards ACKed reply debts. It may also warn about pending requests;
  pending is not destroyed because it belongs to the role mailbox.
- Force quit/eject returns unACKed leases to pending, abandons ACKed unanswered
  requests, notifies their senders, preserves untouched pending mail, and then
  releases the binding.
- `BYE` is durable graceful mail. Without an active recv it waits in the mailbox;
  it is not an immediate out-of-band kill.
- An authorized eject can race a leased response: the old GUI may receive bytes
  just as the lease is returned and a successor later handles the same `msgid`.
  Eliminating that rare double side effect requires downstream fencing and is
  outside this bus. Keep eject preview/confirmation and document the risk.
- Notification bytes may be ACKed immediately before a GUI runtime disappears.
  This small FYI loss window is accepted. Requests remain recoverable through
  `owed`.
- Exactly-once model execution is not promised. At-least-once delivery is made
  visible through stable message IDs and attempts.

## 8. Implementation order

1. Schema migration, atomic lease, client-byte ACK, attempts, owed/abandoned
   guards, role-mailbox inheritance, and fact-only `ls`.
2. Keep bounded long-poll/read polling until measured load justifies replacing
   it. If replaced, use native daemon send/recv plus a condition variable while
   preserving the exact same external protocol and failure semantics.
