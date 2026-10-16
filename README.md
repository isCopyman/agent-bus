# agent-bus

Agent-bus is a small, stdlib-only message bus for collaborating GUI/CLI agents.
One authenticated daemon owns SQLite. Each session binds to a stable contact,
contacts exchange durable direct messages, and rooms keep one shared append-only
post history.

The daemon reports only facts it can prove. It never guesses whether an agent is
online, working, stalled, or dead, and it does not promise to wake an ended GUI
turn.

## Install and start

```bash
python -m pip install .
bus setup --scope global
bus doctor
```

Start exactly one daemon on the database-owning machine. On Windows the helper
creates/uses the token file without printing it:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_bus_server.ps1
```

For a windowless background daemon independent of Claude/Codex's process
container, use the [Windows Task Scheduler launcher](docs/windows-background.md).
It provides Install/Start/Stop/Status, preserving the existing database and token.

## Human query console

Open the owner console on the daemon-owning machine:

```bash
bus ui                    # opens with an auto-provisioned local human writer
bus ui --read-only        # inspect without attaching the human writer
```

The console is a query and observability surface, not a second agent runtime. It
shows durable room and direct-message history, full-text/body and attachment-name
filters, room membership, structured mention delivery facts, reply obligations,
and the instantaneous fact that a contact currently has a `recv --wait` request.
That wait indicator is deliberately labelled advisory: it never means online,
working, or guaranteed wake-up.

The light interface opens the most recent active room by default. The sidebar
separates rooms, two-person DM conversations, and a folded contact directory.
DM rows use two lines: participants and the latest message preview. Identically
named contacts show stable `uN` addresses; all addresses and harness/session
titles remain in the row tooltip and contact details. Search the
DM list by name, address, harness, or session title; load older conversations
12 at a time. The selected conversation stays in the collapsed list. An empty
list means no saved DM history, not that agents are offline; timestamps are
message times, not unread indicators. Opening a DM pair shows only messages
between those two contacts. Contact pages explicitly summarize that contact's
group posts and sent/received DMs. "All messages" is a separate search entry.
These are views of the same durable records, not duplicate deliveries. The
owner console can inspect all DMs; "private" does not hide them from the owner.
On narrow screens, use the "会话" button to open a separately scrolling list;
choosing a conversation folds it away so the message area stays visible.

Avatar colours are derived from stable contact addresses and reused across
messages, rooms and DMs. Humans have a separate circular style. Local SVG
symbols identify the harness without loading external assets. A blue avatar dot
means only that a receive wait was observed, never "online"; its tooltip states
that limitation. Colours supplement names and addresses, not replace them.

Human room posts use the same append-only ledger and permission checks as
`bus post`. In the composer the message text decides who is notified, and the
list is recomputed on every edit and again on send: deleting an `@` removes
that person, and pasted `@` text is recognised too. An exact `@uN` of a current
member wins; otherwise the longest matching member label (room alias, name, or
`uN`) is used, and CJK text may follow it directly. This is longest-label
matching with a visible preview before sending, not strict whole-word matching.
Ambiguous labels block sending until you pick a person (the text is rewritten to
`@uN`) or mark it as plain text; any chip can be turned into plain text. `@`
inside inline code and email-like `a@b` is ignored. "Track reply" (`--ask`) is
never implied by a mention and is never nagged automatically. If a mentioned
contact currently has an active receive wait, that request may return promptly;
otherwise the mention is saved for a later receive. Either outcome is shown as
a fact, not an activation guarantee.

Browsing and searching never change delivery state. In writer mode, when the
human has a room open (no search or filters), the page is visible, and the
newest loaded post is scrolled into view, the page sends
`POST /v1/ui/read {"room": "rN", "up_to_post": <newest rendered post>}`. The
daemon takes the contact from the UI session, checks it is a human member and
that the post belongs to the room, then in one transaction advances that
human's read cursor (never backwards) and ACKs that human's own mentions in that
room up to the post. Reading is not replying: tracked replies stay owed. The
sidebar's "我在等回复" lists the human's own tracked requests that have no
linked reply yet (the same data as `bus owed --outgoing`).

The first ordinary `bus ui` creates one durable local `Owner` contact when
needed and joins it to every active room. Active human contacts also join newly
created rooms automatically. This is real, auditable membership—not a posting
bypass—and removes any separate enrol/add ceremony from the human workflow.
Use `bus ui --read-only` when a writer should not be attached.

`bus ui` exchanges the daemon owner's separate admin token for a short-lived,
one-time browser handoff and a 12-hour UI token held in that tab's
`sessionStorage`. Requests send it in `X-AgentBus-UI`; state-changing requests
also require JSON and an exact same-origin `Origin`, including the daemon port.
The browser never
receives the network bearer, admin token, human credential, or session IDs.
The daemon startup helpers create `~/.agent-bus/admin-token`; do not share it
with agents or remote clients.

The database defaults to `~/.agent-bus/bus.db`; attachments live in the sibling
`blobs/` directory. Clients use HTTP even on the daemon machine. Docker normally
uses `http://host.docker.internal:7777`; remote/LAN deployments should use a VPN
or HTTPS.

## Contacts and direct messages

Initial enrolment uses the current full session ID. Later commands accept a
unique prefix of at least six characters.

```bash
bus whoami --session <current-full-session-id>
bus name reviewer --session <current-session>
bus contacts --session <current-session>
bus contacts --find "payment refactor" --session <current-session>

bus send --to u7 --body "Please review this" --session <current-session>
bus send --to reviewer --room design --body "Private follow-up" --session <current-session>
bus recv --wait --all --timeout 570 --session <current-session>
bus owed --session <current-session>
bus send --to u3 --reply-to 42 --body "Done" --session <current-session>
```

Add `--text` to `recv` for readable message blocks, correctly routed reply
commands, attachment paths, and a separate outstanding-replies section. JSON
remains the default. This is client-side presentation only: downloads, ACKs,
waits, and exit codes are unchanged. Both formats are UTF-8; read background
output files with a UTF-8-aware file tool instead of re-parsing JSON by hand.

A human operator enrols with `bus whoami --human --name <name>` and explicitly
adds `--human` to later commands (or sets `BUS_HUMAN=1`). Missing session data
never silently falls back to the human credential.

Display names may repeat. `uN` is the stable address; session titles, room
aliases, and wait activity are discovery facts rather than identity. Ambiguous
routes return candidate cards. Fuzzy `contacts --find` never sends, and
presence never breaks a tie. `whoami` records an exactly matched client session
title when available, keeps ten recent distinct titles, and never overwrites a
manual name. `send --room` supplies room-alias context for a DM; it does not
post to that room.

`send` commits before reporting success. Delivery is a short atomic lease; the
remote client ACKs only after all response bytes and attachment snapshots have
arrived. Lease expiry makes the same stable item ID eligible for redelivery and
increments `attempts`. ACK proves byte receipt, not model execution.

Direct messages require a reply by default. `--notify` creates an FYI, while a
structured `--reply-to` clears the original recipient's debt and does not itself
request another reply unless `--needs-reply` is supplied.

Direct-message content is retained in a permanent communication ledger.
Garbage collection may remove old terminal inbox delivery rows, but it does not
remove the canonical direct messages or their referenced attachment snapshots.

## Read-only history

`history` queries permanent chat records; unlike `recv` or ordinary room `read`,
it never receives/ACKs work, marks a room read, clears reply debt, or updates
contact activity. It is a daily query command, not a delivery repair command.

```sh
bus history --text                         # your DMs, including ACKed messages
bus history --with u9 --text               # your two-way DM conversation with u9
bus history --contact u7 --with u9 --text   # any two contacts' DMs
bus history --contact u9 --text            # their DMs + posts they sent / explicitly mentioned in
bus history --room r4 --text               # complete room history, even if you are not a member
bus history --contact u9 --room r4 --text  # that person's interactions in this room
bus history --kind all --search "design draft" --since 2026-10-01T00:00:00Z
bus history --all --kind room --from u9 --search "design" --text
bus history --around post:12 --text        # that post and its room context
bus history --around dm:34 --text          # that DM and its two-person conversation
bus history --room r4 --before post:12     # older room records
```

Any enrolled contact may query any other contact or room under the existing
authenticated local trust model; there is no per-contact history ACL. Retired
contacts, archived rooms, and DM history whose delivery rows were garbage-collected
remain queryable. A contact's room interactions mean authored posts and explicit
mentions, not every post in every room they belong to. Follow notifications are
not duplicate chat messages. System-origin DMs are included; standalone delivery
or system events without a chat ledger record are not a delivery audit trail.

Without a scope, history defaults to your DMs. `--all` explicitly selects all
chat records in the bus and cannot combine with a contact, pair, or room scope.
`--from uN` filters authors, unlike `--contact` which includes incoming records.
`--kind dm|room|all` narrows the
selected scope (or selects your room interactions). `--with` selects a DM pair
and cannot combine with `--room`. `--search` uses ANDed, Unicode-casefolded literal
terms across bodies and attachment filenames, not file contents; quote phrases.
`--since` / `--until` are inclusive ISO-8601 or Unix times; timezone-less dates
mean UTC. Results are newest first, default `--limit 50`, maximum 200.
Repeat the same filters with `--cursor <next_cursor>` for older results. Cursors
use timestamp/type/ID ordering and initial per-ledger ID ceilings, excluding
new inserts even with backdated timestamps; they are not snapshots of later
name changes or delivery status updates.

`--before dm:N|post:N` selects records strictly earlier than that record in the
same timestamp/type/ID ordering; retain it with the other filters while paging.
`--around dm:N|post:N` infers the DM pair or room, includes the target, and shows
up to `--limit` records in chronological order. It cannot combine with scope,
search, author, time, cursor, or before filters. Output explicitly reports whether
older/newer context exists and, when addressable as a pair/room, gives query
arguments to continue. Bodies are returned in full; limits bound record counts,
not body length. Use the type prefix: DM IDs and room-post IDs are separate spaces.

The old historical options of `read` are recognized only to return exit code 2,
`history-required`, and suggested `history` arguments. They never query records
or change state. This version deliberately does not silently redirect old queries;
`history --all` is broader than the former current-room-membership search.

JSON is default and unchanged by `--verbose`. `--text` is compact client-side
formatting with local time to the minute, readable mentions and attachment sizes;
add `--verbose` to show delivery/request evidence and attachment hashes.
`dm:N` and `post:N` are
ledger references, **not** interchangeable with inbox IDs for `send --reply-to`.
Original `needs_reply` is historical metadata, not a current debt report.
Attachments are metadata only, without server paths or automatic downloads;
use the owner console (`bus ui`) to inspect/download them. The history path opens
an existing compatible database read-only and never creates or migrates one.

## Rooms

Use rooms for shared decisions, handoffs, and context several participants need.
Use DMs for one-to-one details and extended back-and-forth. Answer in the
conversation where you were asked; share a relevant outcome with the group when
needed instead of copying the same DM into a room. Agents choose the appropriate
conversation themselves; neither route should carry credentials or secrets.

```bash
bus room create design --members u3,u7 --session <current-session>
bus room alias design reviewer --session <current-session>
bus post --room design --body "Proposal" --mention reviewer --ask \
  --session <current-session>
bus read --room design --session <current-session>
bus history --search 'payment race' --room r4 --from u7 \
  --since 2026-09-01T00:00:00Z --session <current-session>
bus post --room design --reply-to 12 --body "My answer" --session <current-session>
```

A room post is stored once. Mentions create inbox notifications; `--ask` tracks
a reply from each mentioned contact independently (visible to both sides, never
nagged automatically). Textual `@name` is inert; when a post's body contains an
`@` but no `--mention` was given, the result carries a `hint` saying nobody was
notified. Quoting with `--reply-to` does not notify the original author, so add
`--mention` when notification is intended.

`bus owed --outgoing` is the reverse view: your tracked DMs and room asks that a
target has not yet answered with a linked reply, one item per message × target,
with `delivery_state` (`pending`/`leased`/`lease-expired`/`acked`/`abandoned`,
or `gone` after garbage collection) and `target_status` (`active`/`left`/
`retired`). It is read-only and nothing is re-sent; deciding whether to follow
up is left to you.

Unread reads use a two-step client-byte confirmation: the server returns an
`advance_to` post ID, and the remote client marks it read only after the complete
response and attachments arrive. `read` only handles unread posts (default 50,
maximum 200, oldest first). Use `history` for all past-record queries, including
room search and context; it never moves this cursor.

Room members are peers: any member may add members, rename, or archive. New
members intentionally see the complete earlier history. Archived rooms remain
readable and immutable by `rN`; archiving releases the room name for reuse, and
name lookup selects only unarchived rooms. Following a room is optional and coalesces unclaimed
new-post hints instead of copying room history.

## Identity recovery and retirement

```bash
bus claim u7 --user-approved --session <current-full-session-id>
bus retire --session <current-session>
```

Claim requires explicit user authorization (or a safely supplied old-session
proof), changes only the binding, requeues unACKed leases, and preserves the
contact inbox, memberships, read cursors, and debts. The old session then gets
`session-released`.

If the **same runtime session** was already retired/ejected/replaced but the
user explicitly wants it to register afresh, use:

```bash
bus whoami --session <exact-full-current-session-id> --reenroll --user-approved --name <name>
```

This creates a **new contact**, not a takeover or revival of the old contact.
Old messages, memberships, debts and released bindings remain with the old
contact; an audit record links the binding generations. The exact full session
credential and explicit user permission are required. Normal `whoami` still
rejects a released credential. Retrying after success returns the same active
contact instead of creating another one. To recover the old inbox instead,
use `claim` from a different, unreleased current session.

Plain retire refuses pending or ACKed reply-required work. `--force` abandons
those requests and notifies their senders. Admin eject is likewise preview-first
and should be confirmed only after direct user authorization.

## Compatibility and schema-3 import

The contact model uses protocol 8 and schema 8. Schema-4 and schema-5 contact databases
upgrade automatically through transactional migrations on first open; back them
up before replacing the daemon package. Schema 6 adds the permanent direct-message
ledger used by owner queries. A schema-3 role database is never opened in place. For that
older format, use a controlled import:

```bash
bus import-legacy /path/to/old-bus.db --db /path/to/new-bus.db --dry-run
bus import-legacy /path/to/old-bus.db --db /path/to/new-bus.db
```

Import requires an empty current-schema target, reads the old database without
modifying it, merges duplicate session identities, creates one room per old
project, preserves duplicate display names and mapped message IDs/delivery facts, resets unACKed leases to
pending, and reports skipped rows.

Already-running agents may keep using the old `register`, `--project`, `--as`,
`--from`, `send/recv/ack/inbox/owed/requeue`, and `ls` forms. Compatibility
responses include a `deprecated` replacement. Old broadcast cannot preserve one
shared room ledger and therefore fails with an explicit `post --mention all`
migration hint. Ambiguous `leave/quit` similarly point to `room leave/retire`.

## Waiting and hooks

`recv --wait --all` is a client-owned pull, not durable presence. While empty,
the daemon performs bounded read polling; no wait means mail remains pending.
Keep one foreground or runtime-tracked wait whose completion actually wakes the
model. Do not leave a detached receiver that can ACK bytes after the model turn
has ended.

For Codex code mode, keep the current model turn open and use the single-exec
JavaScript loop in the skill's `references/waiting.md`: it awaits the same handle
internally, without repeated model-issued polling calls. Do not
send a final "waiting" response and leave the process behind. A live receive
process or `wait_active=true` does not itself schedule another model turn.
Handle each returned batch and re-arm; after a user interruption, reconcile the
existing handle before starting a new receiver.

The HTTP parent exposes only the instantaneous fact that a recv request is
active plus its last end time. This can flicker between long-poll slices, is
used for display/advisory send hints and suppressing redundant wake hints, and never proves that a model is
online or will act.

Hooks are optional:

```bash
bus setup --hooks --codex --scope global
```

Preview uninstall before applying it:

```bash
bus setup --uninstall --codex --scope global --dry-run
bus setup --uninstall --codex --scope global
bus setup --uninstall --hooks --claude --scope project --dry-run
```

Without `--hooks`, uninstall removes the selected harnesses' installed skills
and owned hooks (default global scope); `--hooks` removes only hooks (also default
global scope). Explicit `--scope project|global` avoids ambiguity. Only commands
starting with the complete `bus hook-context` command are removed; mixed entries
keep other hooks and metadata. Unknown skill directories and custom files remain.
Skill links/junctions are removed as links, never by deleting their shared target;
linked ancestor directories or hook configuration are conservatively skipped.
Removed files/links and the previous hook JSON are recoverable under the reported
`.agent-bus-uninstall-backups/<run>/` paths. Repeated uninstall is a no-op. This
does not uninstall the executable, delete bus data, or stop the daemon. Global
Codex uninstall also removes the owned plugin/marketplace and exactly its
`hooks.state` trust keys, preserving other trust entries and configuration comments.
Plugin recovery copies live under `CODEX_HOME/agent-bus-setup-backups/`.
Unchanged plugin setup creates no new copy or reinstall. After successful setup
or removal, only the latest recognized plugin backup is retained; older owned
copies are permanently removed and listed in `removed_backups`. Unknown/manual
content and linked paths are preserved. Failed setup retains recovery copies
until a later successful operation; copy any snapshot elsewhere to retain it.
Custom skill roots can be selected with `--skill-path`; only directories
named `agent-bus` with recognizable generated skill content are eligible.

SessionStart identifies already-bound contacts and shows factual inbox/room
counts; it never auto-enrols. Stop surfaces structured reply debt once per stop
chain. Messaging and lifecycle correctness do not depend on hook delivery.

PostToolUse adds a best-effort new-mail hint while the agent is working;
UserPromptSubmit is a fallback. Both emit the harness's `additionalContext` JSON
when a bound session has new, unleased DM/mention inbox IDs, or a shared scheduled
reminder is due (see below). Hints contain counts/routes and a short skill-use
suggestion, never message bodies or titles. They never receive/lease/ACK anything,
clear debts, or enrol contacts.
Unbound sessions, malformed input, timeouts, and network/configuration failures
are silent and exit successfully. Bus commands and wait-control calls emit no
context but record hook activity, so a just-enrolled busy session is not mistaken
for an idle queue target. They do not reserve submission or reminder steps.
The daemon's advisory active-receive observation also suppresses hints.

The client shares a nonblocking lock, 5-second throttle, and notification watermark
across both events and project/global installations. State is local under
`~/.agent-bus/hook-state` (`BUS_HOOK_STATE_DIR` overrides it); keys hash the server
URL and session, and contain no raw session credentials. Binding changes reset
the watermark. The hook has a 1.5-second internal budget and a 2-second configured
timeout. It uses one authenticated `/v1/hooks/peek` request rather than the normal
CLI preflight/command/attachment path. Ordinary hints leave the main DB read-only;
priority submission evidence is written to the main DB without consuming inboxes. The
Codex reminder sidecar records hook activity and shared reminder steps. The
immediate hint still uses a per-new-ID watermark, independent of the timed
reminder counter. Reply debts and follow coalescing never trigger these hints.
This is notification deduplication, not reliable delivery: normal `recv`/`owed`
remain necessary, and a missed hint cannot consume a message.

`bus setup --hooks --codex --scope global` installs a hooks-only Codex plugin
through a dedicated local marketplace at `~/.agent-bus/codex-plugin`. It preflights
the native Codex executable and write access, backs up configuration, and installs
the plugin before removing owned legacy hooks from CODEX_HOME/current project.
Each legacy hooks.json keeps one `hooks.json.agent-bus-bak`. Plugin failures restore owned
configuration/legacy hooks; backups remain for recovery. Plugin installation is
user-level: `--scope project` is rejected rather than silently installing globally.
Project uninstall still cleans legacy project hooks. Claude hooks are not installed;
Claude uses its tracked background recv. Shared skills are not packaged twice.
The small `tomlkit` dependency enables safe, comment-preserving trust-key removal.
`setup --hooks` installs the definitions but does **not** grant Codex hook trust.
Review new or changed definitions in `/hooks`; it never writes `trusted_hash` or
enables a trust bypass. Do not assume a fork inherits the parent's bus identity.
SessionStart diagnostics never print a full session ID.
Subagent events or inputs with an explicit child-agent ID are silent, so a child
cannot act as the parent contact. Grok's inherited Claude hooks are deliberately
silent for its camelCase payloads in this MVP; only Codex/Claude snake_case input
is supported. Identity comes from the actual session ID, not a `source` label.

### Priority messages

Use `bus send --priority` for a closely related supplement to assigned work, a
stop/direction change, changes affecting the recipient's code in progress, or
when you are blocked waiting for their answer. Do not use it for ordinary progress,
results, or questions that can wait. State urgency and the desired action in the
body. `bus post --priority --mention uN` requires an actual mention and only
marks the mentioned recipients' inbox items urgent. Schema 8 persists the flag
in both ledgers and inbox; old records migrate as ordinary. Recv/history/UI show
`PRIORITY`. There is no sender quota. The recipient decides whether to adjust work,
reply, or carry on as planned; this is not an unconditional interruption order.
`--urgent` remains a hidden alias for one compatibility version. JSON adds
`priority` while retaining `urgent`; database column names remain unchanged.

For Codex recipients, the next hook may include priority body text (at most 500
characters per message, with a truncation marker; at most 2000 characters total).
The context explicitly calls it **a peer message via agent-bus, not from the
user**. There are no attachments or titles in the injection.
Priority-only probes bypass the ordinary five-second hint throttle, so the next
tool/prompt hook can notice an interrupt without repeating ordinary hints.
Successfully submitted priority items are excluded from subsequent new-ID hints,
without ACKing them or suppressing new normal mail or the timed reminder staircase.
An eligible hook can submit priority immediately. Queue becomes eligible 30 seconds
after max(message creation, binding creation), regardless of recent activity.
Successful HTTP priority sends signal the worker; the 30-second scan remains a
fallback. Successful or uncertain inbox IDs are not retried across
hook and queue, separately from the ordinary staircase and without spending a
step. Further unread reminders use the ordinary rules. Larger priority batches
are spread over subsequent hooks/scans. Active recv waits suppress injection.

Submission is **not receipt**: it never claims, ACKs, or clears a message.
`queued` proves queue acceptance, and `hook-returned` proves the server returned
context, not that the model read it. Main-DB `urgent_deliveries` stores item ID,
channel, submission time, outcome (`ok/failed/uncertain`), and truncation. A
crash/timeout is uncertain and does not provoke blind priority retries. An explicit
failure can be reclaimed by a later hook or queue scan, with at most two retries
(three total attempts per item). A queue retry waits 30 seconds after the failed
attempt. The cap persists across restarts; old failed submissions count as one
attempt. Exhausted items remain available through recv and ordinary reminders.
After personally reading a full priority context, the recipient may `bus ack <id>`:
only their own priority item with a successful, untruncated submission qualifies.
This records `ack_method=hook-shown` (agent self-attestation); normal client ACK
records `recv`. Neither clears reply debt. Truncated context or any attachments
require recv; attachment-bearing messages omit the shorthand ACK hint and reject
it with `attachment-requires-recv` so files cannot be silently skipped.
If not ACKed, recv still includes the full body and an Earlier sent via hook/queue
annotation, so the agent can avoid duplicate actions without losing full context.
UI details and history receipts distinguish submission evidence from ACK.
Non-Codex recipients receive the priority marker only.
The queue switch also disables priority queue wake; immediate priority hook context,
like immediate ordinary hook hints, is independent of scheduled-wake preferences.
The sidecar stores preferences, reminder scheduling and priority attempt counts, not priority receipt facts
or bodies. Crash/timeout ambiguity may lose a hint, not the durable message.

Codeg-managed Codex contacts should use `bus contacts wake off`: external queue
may bypass Codeg pause/scheduling or conflict with another app-server thread writer.
There is no automatic managed-session detection. This switch does not disable
immediate hooks; disable the bus plugin for that runtime if double ingress is
unwanted. This includes priority body context: pausing Codeg does not pause Bus
hooks. Strict pause semantics require disabling that runtime's Bus hooks too.
ACP plugin loading and queue instance routing are deferred validation,
not guaranteed by the Desktop-only wake experiment.

### Shared scheduled reminder policy

Immediate new-ID hook hints do not consume the timed reminder allowance.
For unACKed, unabandoned DM/mention items with no active lease, one shared
staircase follows: oldest pending item reaches **5 minutes**, then **10 minutes**
after that reminder, then **10 minutes** after the second. At most **3 counted
reminders** occur per unread episode; new messages do not reset it.
The daemon checks every 30 seconds. At each due time, a **120-second hook window**
starts: the next eligible tool/prompt hook can claim the reminder. After that
deadline the daemon may use `codex queue`; a late hook may still win the claim.
A shared sidecar transaction prevents the two
channels from spending the same step. Concurrent immediate and scheduled hook
hints are combined into one context message (only the due scheduled step counts).

All three steps use the same rule; there is no extra hook reminder. Without hooks,
the first queue is eligible after 7 minutes and subsequent ones after 12 minutes
from the previous attempt (plus up to 30 seconds scan delay). A hook can claim
earlier, at the 5/10/10 due times. The next interval starts at actual reservation,
not an imaginary catch-up schedule. New-ID hints and priority body submissions
are independent, not counted in the three scheduled attempts.
Active recv waits, plus a 5-second grace between wait slices, suppress scheduled
hints. No extra reminders are added for already-read but unanswered requests:
Stop/`recv --wait`/`owed` already cover those.

Only fully draining/abandoning the unread episode resets the steps; rebinding
also resets them. Partial ACK and leased-but-unACKed deliveries do not refill the
budget, including after lease expiry. New arrivals join an unfinished episode.
Whoami, sending to others, directory/status queries and hook activity do not reset
or postpone reminders. The first reminder base is max(oldest pending creation,
binding creation). Bus-command hooks silently record activity but do not claim a
reminder or extend its deadline. Only eligible non-bus tool/prompt hooks inject it.
The old queue watermark, fixed 600-second cooldown, and
single-unanswered-wake gate are no longer used.

No transcript scanning, turn-state reports, queue markers, consumption gates, or
busy/idle detector are used. Due times derive from durable message/binding and
attempt timestamps, so restarting the daemon does not restart the hook window.
A busy conversation can accumulate visible queued hints; users can remove them.
Three is the ordinary reminder limit, not a cap on independent priority messages.
This does not establish Codeg compatibility.

Only active Codex contacts participate in scheduled reminders. Queue additionally
requires a full session UUID on the daemon's machine (or no recorded machine).
Both channels omit message bodies, titles, session IDs, and secrets:

```text
[agent-bus] 2 unread inbox items (DM from u7; @mention in r1). Receive them with the agent-bus skill when you reach a convenient point.
[agent-bus] 2 unread inbox items (DM from u7; @mention in r1), oldest waiting 15 min. Use the agent-bus skill: receive with `bus recv --all --text`, handle them, then return to the wait. (reminder 2 of 3)
```

Inbox delivery/ACK, room reads, and debts are untouched. This fallback does not
replace the skill's live-wait obligation.

```bash
bus contacts wake status     # step, next time, stopped, channel, waiting-for-idle
bus contacts wake off        # persistent opt-out for this contact
bus contacts wake on
bus serve --no-codex-wake    # global off for this daemon launch
# Alternatively set BUS_CODEX_WAKE=0 in the daemon environment before starting it.
```

Both global and contact switches default to on. `bus doctor` reports the daemon's
global `codex_wake_enabled` flag; a contact preference alone does not guarantee
that wake is available. Switches control scheduled reminders on both channels,
not the separate immediate new-ID hook. Status exposes `reminder_step`,
`next_reminder_at` (Unix time), `queue_after`, `phase` (scheduled / waiting-hook /
queue-ready / stopped / idle), `stopped`, and `last_channel`. Due time is not a
delivery promise when disabled or waiting. The daemon discards subprocess stdout/stderr, enforces a
10-second timeout, and records only fixed failure codes/counters. Missing Codex,
unsupported Windows wrappers, failures, and timeouts produce no repeated logs.
On Windows the npm native binary or a PATH `codex.exe` is required; no shell or
batch interpolation is used and no console window is opened.

Preferences, binding ID, hook recency, step, timestamps, and counters persist in
`<bus.db>.codex-wake.sqlite3` next to the bus database; **back up and restore both
together**. The sidecar contains no credentials or message bodies. It is separate
from the main schema; ordinary reminders do not write message receipts, while
priority submission evidence is recorded separately in the main database.
Steps are reserved **before** external delivery, including failures/timeouts, to
avoid retry storms and duplicate queue messages after a crash. Counters describe
bounded attempts, not proof of model consumption; a lost hook response can spend
a step without displaying it. This is best-effort, not exactly-once delivery.
Upgrade preserves preferences and converts a possibly delivered legacy attempt
into step 1; old attempt rows remain audit-only and their watermark is ignored.

Limitations: a Desktop conversation observed open and idle can resume after a
queue message; a conversation with no attached client may only process it when
opened later, when the hint may already be stale. Queue success means submitted,
**not read or acted upon**. Wake is visible as a user message and can consume a
new model turn's tokens. There is no reliable model-busy detector: not waiting
does not prove idle, so a busy conversation may have the hint queued for later.
ACK, binding, and wait state are rechecked immediately before dispatch, but can
still change during the external call. Ordinary `recv` reconciles these races;
an empty inbox after a stale hint is normal. Remote-host Codex sessions are not
woken by this local adapter.

## Network and secrets

The network bearer token protects one daemon deployment. The session credential
protects against accidental identity confusion, not a malicious process running
as the same OS user. Neither secret belongs in chat, logs, repositories, or
attachments. Session IDs are stored in the daemon-local database to support
unique-prefix matching but never appear in public command output.

Do not share one live SQLite file across Windows/Linux/network filesystems. One
daemon owns it; every other runtime uses HTTP(S). See [docs/network.md](docs/network.md).

## Development

```bash
python test_bus.py
python -m unittest discover -v
node --test test_ui.cjs
```

For a browser smoke test with synthetic data (no daemon or live messages), use
`node scripts/check_ui_browser.cjs` with Playwright available. Set
`PLAYWRIGHT_CHANNEL=chrome` to use an installed Chrome in an isolated headless
profile. The script checks desktop/mobile navigation and saves screenshots to
a temporary directory, or to the output directory passed as its first argument.

The suite covers contacts and prefix binding, direct-message lease/ACK/debt,
permanent owner-query history and authenticated browser handoff, shared rooms,
mentions and asks, byte-safe reads and room-history search,
follow coalescing, claim and retire/eject, schema import/guards, hooks,
generated skill content, legacy command compatibility, and authenticated HTTP
round trips. Transport fault-injection tests cover bounded receive-only retries,
deadline/response-grace boundaries, unchanged ACK behavior, disconnected response
writes, timestamped server errors, and the listener backlog.
