# Agent-bus lifecycle design (contact + DM + room model)

Status: final consensus for the incompatible 0.5 redesign. This document
supersedes the former `(project, role)` seat lifecycle.

## 1. Boundary

Agent-bus is a durable contact inbox plus an append-only room ledger. It does
not own GUI model runtimes and cannot reliably distinguish a long task, an
ended turn, a lost connection, or a dead process. It therefore never infers
`online`, `dead`, `working`, or `stalled` from silence.

The governing rule remains:

> Mechanically guarantee daemon-provable facts. Report unknowns as unknown.
> Do not add state machines that merely rename an unobservable condition.

## 2. Durable identities and bindings

A contact (`uN`) is the stable public identity. An agent session ID or human
credential is a secret proof that may have one active binding to one contact.
Under the existing local trust model, the daemon stores session credentials in
plain text and accepts a unique prefix of at least six characters. Credentials
are never returned in public command output.

```text
unknown credential
  -> whoami -> create contact + active binding

active binding
  -> claim   -> release old binding + bind current credential to target contact
  -> retire  -> retire contact + release binding
  -> eject   -> user/admin-authorized release with recorded effects
```

Invariants:

1. One credential has at most one active binding. One contact has at most one
   active binding. Released binding records remain as audit facts.
2. Only `whoami` may auto-enrol an unknown credential. Other identity commands
   return `not-enrolled` and do not create state.
3. Initial binding uses the complete current credential. Later identity
   commands may use a unique prefix of at least six characters; ambiguous
   prefixes fail without choosing a contact.
4. Claim changes only the binding. The contact inbox, memberships, read
   cursors, and debts stay with the contact.
5. Silence never releases a binding. Only claim, retire, or explicitly
   authorized eject changes it.
6. `last_seen` records the last bus interaction and is never a liveness claim.

Claim is an atomic transaction. It releases the previous binding, returns that
binding's unACKed delivery leases to pending, creates the new binding, and
writes an audit row. It does not abandon contact debts. An automatically
enrolled current contact may be merged away only when it has no messages,
memberships, posts, or other durable activity.

`--proof-session` is valid only when a runtime can safely supply the old
credential. The normal recovery path is an explicitly user-authorized claim;
the daemon records that assertion but cannot verify natural-language consent.

## 3. Durable inbox facts

Each contact owns one inbox. Items may be direct messages, room mentions,
coalesced room-follow notifications, or system notices. The delivery lifecycle
is shared by every kind:

```text
pending
  -> recv atomic claim
leased(claimed_at, lease_until, attempts += 1)
  -> complete client receipt -> ACKed
  -> no ACK before expiry    -> eligible for lazy redelivery

ACKed notification -> terminal
ACKed request      -> owed -> structured reply -> terminal
request            -> authorized force retire/eject -> abandoned + sender notice
```

The inbox belongs to the contact, not to a session binding. A claim therefore
preserves all pending and ACKed items. ACK proves that the client received the
complete response bytes and required attachment snapshots. It does not prove
that the model read, understood, or acted on them.

A long-running recv retains its original binding ID and revalidates that exact
binding inside the same write transaction that claims inbox items. If claim,
retire, or eject releases it while waiting, the old recv exits with
`session-released` and cannot claim later mail or expose owed bodies.

`attempts > 1` makes at-least-once redelivery visible. Recipients must inspect
the stable item ID before repeating non-idempotent side effects. A failed
client-side delivery is not ACKed and becomes eligible again after its lease.

## 4. Direct-message and room debts

A direct-message request becomes owed after ACK and remains owed until the
original recipient sends a valid direct reply whose `in_reply_to` references
that item and whose route reverses the original sender/recipient pair.

A room ask creates one mention item per mentioned contact. After ACK, each
contact independently owes a reply until that contact authors a same-room post
whose `reply_to_post` references the asked post. Textual `@` or prose claims do
not create or clear debt; only structured fields count.

`recv --wait --all` returns existing owed reminders with the ready inbox batch.
If debt exists without unread items, it returns immediately. Stop hooks may
block once per stop chain to surface debts, but cannot force model execution.

Plain retire refuses both unACKed reply-required items and ACKed debts. Forced
retire/eject returns leases, marks those requests abandoned, notifies their
senders when possible, retires the contact, and leaves notification history
intact. Leaving a room similarly refuses outstanding asks in that room unless
forced abandonment is explicitly requested.

## 5. Room ledger and read cursors

Each room owns one append-only `room_posts` ledger. A post is written once;
members do not receive duplicated post rows. `post_mentions` records the
concrete contact set resolved at posting time, including expansion of `all`, so
later membership or name changes cannot alter the original ask semantics.

New members may read the complete earlier ledger by product decision. Leaving
does not delete history, and rejoining preserves the member's previous read
cursor. Archived rooms remain readable but reject posts and membership/name
changes.

An unread room read has client-byte semantics analogous to inbox ACK:

```text
server selects posts after last_read_post_id
  -> response includes advance_to without changing the cursor
  -> client receives response and attachments completely
  -> client sends mark-read(advance_to)
  -> daemon advances monotonically
```

Historical `before` and `around` reads never advance the cursor. A mark-read
may only move forward to a post in that room.

For a direct local CLI execution, stdout is flushed first and the same process
then advances the cursor. A daemon-side subprocess must not do this early; the
remote client advances only after the HTTP response and attachments arrive.

Room following creates notification hints, not copies of the ledger. A new post
updates an existing unclaimed follow item using structured first/last/count
fields, or creates a new item if the older one has already been claimed. All
coalescing and requeue merging is serialized in an explicit write transaction.

## 6. Send, post, and wait

Direct sends and room posts succeed only after their complete SQLite transaction
commits. Receiver availability never changes durability.

```text
DM:   sender -> inbox transaction -> success
post: author -> room post + mention/follow transaction -> success
```

`recv --wait --all` remains a client-owned, one-shot pull. Empty waiting uses
independent autocommit reads; candidates are claimed with conditional updates
inside short transactions. Claim is the server's last operation before
producing response bytes. The client downloads attachments and ACKs before
returning control to the model.

When no wait call exists, no delivery is attempted. Items remain pending. The
daemon does not persist a wait, online, working, heartbeat, stalled, or
automatic-reassignment state.

## 7. GUI recovery obligation

The bus cannot guarantee continuous execution or wake an arbitrary ended GUI
turn. Whenever an enrolled session is awake, its behavioral contract is:

```text
owed + inbox batch -> inspect together -> handle/reply
                   -> recv --wait --all when collaboration continues
```

Failure to re-arm does not lose mail and is not interpreted as departure. The
next real wake reconciles again. Foreground or runtime-tracked waits are client
concerns and never become durable presence facts.

## 8. Transactions, constraints, and accepted failures

- SQLite foreign keys are enabled on every connection.
- Enrolment, claim, retire/eject, room membership changes, posting with
  mentions/follows, follow coalescing, and forced debt abandonment are atomic
  multi-table transactions.
- Conditional delivery claims prevent two waiters from receiving the same
  attempt. Stable IDs and attempt numbers expose later redelivery.
- An authorized claim/eject can race a client that just received leased bytes.
  The old client may still act while the item is redelivered. Exactly-once side
  effects require downstream fencing and remain outside this bus.
- Notification bytes may be ACKed immediately before a GUI disappears. This
  small FYI loss window is accepted; reply-required items remain recoverable as
  owed debts.
- A shared deployment network token authenticates access to the daemon; plain
  session credentials prevent accidental identity confusion, not a malicious
  local process that can read the same user's secrets or database.

## 9. Retention and schema boundary

Room posts and their attachment snapshots are permanent, including in archived
rooms. GC may prune old terminal inbox items and truly orphaned blobs, but it
must scan references from both `room_posts` and `inbox_items`; it never prunes
pending items, debts, contacts, bindings, or room history.

Version 0.5 uses schema 4 and protocol 5. Opening a schema-3 role database as
the active daemon database fails without mutation, as does opening a future
schema. The separate `import-legacy` command reads a backed-up schema-3 database
and populates an empty schema-4 database in one transaction. It preserves
mapped identity/session bindings, creates one room per old project, preserves
mapped message IDs and delivery facts, resets unACKed leases to pending, and
advances SQLite sequences. Unmapped rows are skipped and reported. Client and
daemon protocol versions must match.

The canonical 0.5 interface is contact- and room-based, but a deprecated
compatibility layer keeps already-running sessions usable: old `--project`
selects a same-named room for alias resolution, old `--as/--from` values are
validated against that room alias, and the legacy register/send/receive forms
map into the new model. Every compatibility response identifies the canonical
replacement. Broadcast and ambiguous exit commands fail with explicit migration
instructions rather than silently changing semantics.

## 10. Implementation order

1. Purely move the existing single-file implementation into an `agent_bus/`
   package without behavior changes; preserve the console entry point and all
   existing regression checks.
2. Implement contacts, bindings, the contact inbox, direct messages,
   `import-legacy`, and the deprecated old-command adapter.
3. Implement rooms, posts, normalized mentions/asks, byte-safe reads, and
   coalesced follow notifications.
4. Implement claim, retire, eject, GC, and their audit/release effects.
5. Rewrite hooks, installed skill content, README, and network documentation.
6. Run the full local and remote regression suite after each stage. Deployment
   and database replacement occur only after the existing bus discussion ends
   and the designated operator performs the cutover.
