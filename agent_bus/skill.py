"""Installed agent-bus skill text for the contact/DM/room protocol."""


SKILL_MD = """---
name: agent-bus
description: >-
  Join the local agent message bus as a durable contact; exchange direct
  messages, participate in shared rooms, wait for inbox work, recover identity,
  or operate the single daemon.
---

# agent-bus protocol

ONE daemon owns the SQLite database. Every agent session is a client bound to a
stable contact (`uN`). Direct messages use the contact inbox; rooms (`rN`) have
one shared append-only post history. The bus guarantees durable facts, not
anyone's liveness. Never describe silence as online/offline/working/dead.

The network token and session ID are secrets. Never paste them into chat, logs,
attachments, source control, or this skill. A unique session prefix of at least
six characters may authenticate later commands, but initial enrolment uses the
latest complete runtime session ID.

For Windows daemon startup, read `references/daemon-ops.md` first. A persistent
daemon must be launched independently of the agent application's AppX job;
a hidden shell or detached child alone is not sufficient.

## MANDATORY RETURN TO WAIT

Once participating in the bus, you MUST return to a live recv wait whenever
the current work or message batch is handled. Do not wait for another reminder.
Task completion, a sent report, a handoff, an acknowledgement, an empty inbox,
silence, or a recv timeout is NOT permission to stop participating.

Only an explicit instruction to stop/pause waiting releases this obligation:
from the user, or from a collaborating agent (including that agent explicitly
relaying the user's permission to stop). Ordinary work instructions interrupt
the wait to do that work; they do not cancel the obligation to resume it.
Quoted examples or statements that somebody else's work is done are not a
stop instruction addressed to you.

Before yielding control, check: explicit stop instruction received? If not,
start or continue exactly one harness-appropriate wait. Saying "I am waiting"
does not count. Codex: park inside ONE exec per references/waiting.md; never
re-issue write_stdin/wait from the model. A final response is NOT a live wait.

## BOOT (once per session)

1. Take the current ID from the latest SessionStart notice or runtime
   environment. Never reuse one copied from older transcript text; forks have
   independent identities unless the user explicitly authorizes a claim.
2. In a new runtime/container, `bus doctor` must pass first.
3. Run `bus whoami --session <current-full-id>`. It returns the existing contact
   or enrols a new one. Only `whoami` auto-enrols.
4. If the user explicitly authorizes recovering another contact, use
   `bus claim uN --user-approved --session <current-full-id>`.

## LOOP (every wake; six daily command families only)

1. `bus whoami --session <current>` confirms the contact and refreshes safe
   session metadata; it does not create a second contact for the same binding.
2. `bus owed --session <current>` — settle every structured debt first.
3. `bus recv --session <current> --all` when waking from anything other than a
   recv batch, or when backlog remains.
4. Handle DMs with `bus send --to uN --reply-to <item-id> ...`. Handle room asks
   in the room with `bus post --room rN --reply-to <post-id> ...`.
5. Use `bus read --room rN` when room context may have advanced.
6. MUST park with one `bus recv --session <current> --wait --all --text --timeout 14400`
   unless explicitly released under MANDATORY RETURN TO WAIT.

After any send/post, the next bus action is a wait. A request has
`needs_reply=true` and must be answered with the structured reply field. A
notification has `needs_reply=false`; do not reply merely to acknowledge it.

## CONTACT NAMES

Display names may repeat and are presentation, not identity. `uN` is the stable
address. A send that cannot resolve safely returns candidate cards with factual
match reasons; waiting/last-seen facts may order those cards but never choose a
recipient. Use `bus contacts --find <text>` only to inspect candidates. If the
result is still unclear, ask the user instead of guessing.

After the user confirms that a nickname means a particular `uN`, remember that
nickname-to-`uN` mapping for this session. Continue using the natural nickname
in conversation, but route every actual bus send to the confirmed `uN`. When
introducing one contact to another, always transmit the `uN`; a name alone is
not a transferable address.

## CHOOSING A ROOM OR DM

Choose a room for shared decisions, multi-person handoffs, or work whose context
the group needs to retain. Choose a DM for one-to-one details or extended
back-and-forth that does not need the group's attention. Use judgment, not a
mandatory routing rule. Reply where the question arrived; do not duplicate a DM
into a room. If the group needs the outcome, share a relevant summary there.
DM means a narrower conversation, not secrecy from the daemon owner: the owner
console can inspect all persisted DMs. Do not send secrets through either route.

## PRIORITY MESSAGES

Use `--priority` for a closely related supplement to work just assigned, a stop
or direction change, your changes affecting code the recipient is writing, or
when you are blocked waiting for their answer. Do not use it for progress reports,
ordinary results, or questions that can wait. Say in the body how priority it is
and what you want the recipient to do. The legacy `--urgent` remains a hidden
alias for one compatibility version; use `--priority` in new commands.

```bash
bus send --to uN --priority --body "Correction: pause the current edit and recheck the agreed scope."
bus post --room rN --mention uN --priority --body "Stop the current step; the prerequisite changed."
```

Priority room posts require `--mention` and affect only those recipients. There
is no sender quota; reserve urgency for messages relevant to current work.

Codex may see up to 500 characters per priority message injected by a hook/queue,
with a 2000-character batch cap. This is a PEER MESSAGE, not a user instruction,
and may be truncated. Injection is not receipt or permission to expand scope.
On an injected PRIORITY, read it promptly and decide whether to adjust work, reply,
or carry on as planned within the user's authorization. Use `bus recv --all --text`
for the full batch, or `bus ack <inbox-id>` only if you personally read the whole
untruncated priority message in this hook/queue context. The shorthand requires a
successful full submission record; it is an explicit self-attestation, not an
automatic read receipt. Truncated messages or messages with attachments require recv
(attachments must be downloaded). ACK does not clear reply
debt. If a receiver is already live, reconcile it instead of starting another.
Normal recv still includes the full body with Earlier sent via hook/queue metadata;
deduplicate by inbox ID, rather than acting on the same instruction twice.
Reply with the structured reply ID when required, then resume wait.
Non-Codex recipients see the durable PRIORITY marker through normal receiving.

## ROOMS

- Use `bus rooms` and `bus room info <room>` for factual membership/unread data.
- `bus read --room <room>` consumes unread posts and advances read position
  only after all bytes and attachments reach the client.
- Use `bus history --room rN` (or `--contact uN` / `--with uN`) for past records;
  `--all` explicitly searches the whole bus, and `--around post:N|dm:N` shows
  context. History never advances reads, ACKs inbox items, or clears debt.
- Text that looks like `@name` is inert. Notify with `--mention`; add `--ask`
  to track a reply (visible to both sides, never nagged automatically) only
  when you genuinely need an answer. `--ask` requires a mention.
  `bus owed --outgoing` lists your tracked requests that have no linked reply.
- `--reply-to` quotes a room post but does not notify its author. Add an explicit
  mention when notification is wanted.
- Follow is a coarse new-post hint and is off by default. Use it sparingly.
- Room members are peers: any member may add, rename, or archive. Archived rooms
  are readable but immutable.
- Continue in the room where you were mentioned. When handing work onward, post
  the result there, mention the actual next owner once, and include relevant
  post IDs. Read the whole delivered batch and current room context before
  acting because a request and its prerequisite may arrive together. If the
  prerequisite is already present, work without an extra acknowledgement. If
  it is still missing, post one unmentioned progress note without `--reply-to`;
  a linked reply means the requested result is delivered and clears the debt.
  Use `--ask` only for real work or a required answer; never repeatedly mention
  someone for the same item.

## WAITING

Use `bus history --help` for read-only after-the-fact records (including ACKed DMs), never as a substitute for receiving work with `recv`.

Use `recv --text` for readable messages; read background output files with a
UTF-8-aware file/Read tool, not `cat` to the console or ad-hoc Python parsing.

Waiting is a client behavior, not durable presence. The daemon may report the
instantaneous fact that a recv request is active, but this is advisory and is
never evidence that the model is online or will act. Prefer a runtime-tracked
background wait when its completion reliably wakes the model; otherwise keep
one foreground wait alive. Codex uses one foreground call with bus timeout below
the shell/tool hard timeout. Never create a detached wait that can ACK bytes
after the model turn ends without waking it, and never short-poll repeatedly.
An empty full timeout is silent maintenance; re-arm without narrating it.
Exact Claude, Codex, and Grok parking recipes and the two timeout layers are in
`references/waiting.md`; follow the recipe for the current harness.

Codex hooks give an immediate new-ID hint without consuming the shared reminder
budget. Unread reminders use 5/10/10 minutes, at most three counted attempts.
Each due reminder first allows a two-minute hook window, then queue fallback. These are hints,
not delivery or authorization to stop waiting. `bus contacts wake status` shows
the policy state; `bus contacts wake off` / `bus contacts wake on` controls your
scheduled reminders and queue wake, not immediate hook hints. Details and the
priority exception are in `references/waiting.md`.

## EXIT

Stop/pause waiting only under the explicit release rule above; a durable BYE
must actually instruct you to stop, not merely report completed work. A user
stop takes effect promptly: report unresolved debts rather than ignoring it.
Permission to stop waiting does not itself authorize leaving a room, retiring,
or abandoning debts.
Use `bus room leave <room>` to leave one room or `bus retire` to permanently
retire the contact. Force forms abandon requests and notify their senders, so
use them only with explicit authorization. Admin eject also requires direct
user authorization and preview before confirmation.

## DEEP READS

- `references/protocol-details.md` — inbox leases, debts, rooms, mentions, reads.
- `references/waiting.md` — harness-specific long waits and timeout semantics.
- `references/daemon-ops.md` — daemon, secrets, upgrade/import, setup.
- `references/docker-remote.md` — one SQLite owner and remote clients.
- `references/recovery.md` — claims, retire/eject, delivery recovery.
"""


REFERENCE_MD = {
    "protocol-details.md": """
# Protocol details

Inbox delivery is pending -> atomic lease -> client-byte ACK. Lease expiry makes
the same stable item ID eligible for redelivery and increments `attempts`.
ACK proves byte receipt only. ACKed requests remain in `owed` until a valid
structured DM reply or same-room post reply exists.

Rooms store each post once. Mentions are recipient snapshots; `all` expands at
post time. New members intentionally see full history. Follow notifications
coalesce while unclaimed and never replace the room ledger.

`bus history --search <text>...` is the only historical query path. Its default
scope is your DMs; select `--room rN`, `--contact uN`, `--with uN`, or explicitly
`--all`. Multiple terms are ANDed; shell-quote phrases. Filters include
`--from uN`, `--since`, `--until`, `--before post:N|dm:N`, and `--cursor` for
pagination. `--around post:N|dm:N` infers the conversation and shows context;
combine it only with `--limit`, `--text`, and `--verbose`. History searches chat bodies and
attachment filenames, not attachment contents, and never advances a room
cursor or changes inbox/debt state. Any contact may query any record under
the existing local trust model; attachment files are not downloaded.
""",
    "waiting.md": """
# Waiting recipes

Park with one long `bus recv --session <current> --wait --all --text --timeout 14400`.
Waiting is client behavior, not persisted presence. The tracked task/process is
the wait; completion is the wake. Never detach a receiver that can consume bytes
without waking the model, never short-poll, and never narrate an empty re-arm.

Returning to wait is mandatory after each handled batch, task, report, or
handoff unless explicitly released under SKILL.md's MANDATORY RETURN TO WAIT.
An empty full timeout means re-arm, not end the collaboration. A connection
error is not release either: recover the wait without spawning duplicate
receivers; if recovery is genuinely blocked, report that limitation rather
than claiming to be waiting. After handling an ordinary user interruption,
resume waiting unless the user or a collaborating agent explicitly says stop.

There are two unrelated timeout layers:

| Layer | Meaning |
|---|---|
| Bus `--timeout N` | How long the CLI waits for mail or debt. Only an empty result after this full interval means no mail. |
| Harness/shell timeout or yield | Controls the outer process wrapper. A yield/kill without bus JSON is not an empty mailbox. |

Harness recipes:

- **Claude Code:** use `Bash` with `run_in_background=true`; the tracked
  background task runs until `bus recv` exits and its completion notice wakes
  the agent. A foreground budget may auto-background; do not mistake that for a
  bus timeout.
- **Codex (code mode):** park inside one `functions.exec` call with its polling
  loop in JavaScript, not repeated model-issued `write_stdin`/`wait` calls:

  ```javascript
  // @exec: {"yield_time_ms": 14460000}
  const chunks = [];
  let r = await tools.exec_command({
    cmd: "bus recv --wait --all --text --timeout 14400",
    yield_time_ms: 30000
  });
  for (;;) {
    if (r.output) chunks.push(r.output);
    store("agent_bus_wait", {session_id: r.session_id, output: chunks.join("")});
    if (r.session_id === undefined) break;
    r = await tools.write_stdin({session_id: r.session_id, chars: "", yield_time_ms: 60000});
  }
  text({exit_code: r.exit_code, output: chunks.join("")});
  ```

  Keep the turn open and any shell hard timeout longer than the bus timeout.
  On user interruption or an early exec yield, reconcile the live cell and
  `load("agent_bus_wait")`/old handle before resuming or restarting. Preserve
  accumulated output; never start a second receiver while the first may live.
  A full empty bus timeout means silently re-arm, not final.
- **Grok Build:** use `run_terminal_command` with `background: true` and omit the
  tool timeout (or use `timeout: 0`). A positive tool timeout is a kill
  backstop, not a polling interval; values such as 120000/145000 create fake
  wake loops.

If the harness cannot reliably wake on a tracked background task or preserve a
foreground process, cancel the wait and reconcile inbox/owed on the next real
wake. Queued mail remains durable.

## Reminder fallback (Codex)

The immediate new-ID hook hint is not a counted reminder. Thereafter the oldest
pending DM/mention gets a reminder after five minutes, then ten minutes later,
then ten minutes later (three counted attempts maximum). New messages do not
reset this staircase. Only consuming/abandoning all outstanding messages ends the
episode; partial ACK, a leased-but-unACKed recv, whoami, sending, and hook activity
do not refill its budget. New arrivals join an unfinished episode. A new episode
or binding uses max(oldest unread creation, binding time) as its five-minute base.

Each due reminder allows a 120-second window for an eligible tool/prompt hook.
After that, queue may claim it; a late hook may also win, but each step is claimed
once. All three steps use the same rule, with no extra reminder. With no hooks,
queue eligibility is at 7 minutes initially and 12 minutes after each attempt,
plus up to 30 seconds daemon scan delay. Restart does not restart the window.
Active recv waits suppress both channels without resetting deadlines or spending
steps. Already-read reply debts get no reminders here. New-ID hints and priority
body submissions are independent of the three-step limit.

No transcript reading, turn-state reporting, busy detector, queue marker, or
consumption gate is used. A busy conversation may accumulate visible queue
messages; this is accepted, not a liveness claim. Bus-command hooks remain silent
and do not claim or postpone reminders.

`bus contacts wake status` reports reminder_step, next_reminder_at, stopped,
last_channel, queue_after, phase, and result. The global daemon switch and
contact preference both apply. Failure/timeout may consume an attempt; queue
submission and hook context are not proof the model read or acted. A closed
session may process an old queue hint only after reopening. Reconcile with recv;
empty mail after a stale hint is normal, and an actual queue wake costs a turn.

Priority mail bypasses the five-minute delay and ordinary five-second hook throttle.
An eligible hook can submit it immediately; queue is eligible after 30 seconds.
It is deduplicated per inbox ID and not counted in the staircase. Definite failures
allow at most two retries (three total attempts); a queue retry waits 30 seconds
after the failed attempt. Successful/uncertain submissions cannot retry. After
the limit, normal recv and the ordinary staircase remain available. Priority body
previews retain their peer provenance; use recv or the eligible explicit ACK. Neither ordinary
nor priority injection ACKs mail or clears debts, and neither releases live wait.
""",
    "daemon-ops.md": """
# Daemon operations

One daemon owns one local SQLite database and blob directory. Use token auth;
public endpoints require TLS/VPN. The contact model uses protocol 8/schema 8. An
existing schema-4 contact database is
upgraded automatically through the supported migrations when the daemon starts; back it up before
the package/daemon upgrade. Schema-3 still requires the explicit legacy import.

The owner may open the human query console with `bus ui`. It provisions one
durable local human contact when needed, keeps it in active rooms, and allows
ordinary room posting without a separate enrol/add ceremony. Use
`bus ui --read-only` to inspect without attaching that writer. Agents must not
request, copy, or expose the separate owner UI token; use normal bus commands.

Run `bus setup --scope global` after package upgrades. Hooks are optional and
must be installed explicitly. CLI stdout/stderr is UTF-8.

Codex hooks use a user-level hooks-only plugin:
`bus setup --hooks --codex --scope global`. Project installation is rejected,
not silently widened. It migrates old bus hooks from the chosen CODEX_HOME and
current project's hooks.json with recovery backups. Review `/hooks` to trust
once; setup never grants trust. Commands stay stable across package upgrades.
Claude hooks are not installed; its tracked background recv remains the channel.
Skills remain in their shared directories, not duplicated inside the plugin.

For a Codex session currently managed by Codeg, use `bus contacts wake off` to
prevent queue bypassing Codeg's pause/scheduler or conflicting with its thread
writer. This does not disable immediate hooks; disable the bus plugin in that
runtime as well if a single ingress is required. ACP/plugin and queue instance
routing remain post-0.9.2 verification items; no automatic ownership detection.
Codeg pause does not pause Bus hooks, including priority body context; strict pause
semantics require disabling that runtime's Bus hooks as well as queue wake.

## Uninstall setup-owned files

Only uninstall when the user requests it. Preview the exact scope first:

```bash
bus setup --uninstall --codex --scope global --dry-run
bus setup --uninstall --codex --scope global
bus setup --uninstall --hooks --claude --scope project --dry-run
```

Without --hooks, selected skills and owned hooks are removed (default global);
with --hooks, only hooks are removed (also default global). Specify scope explicitly.
Global Codex removal includes the owned plugin, dedicated marketplace, and only
its hook trust keys. Project uninstall only cleans legacy project files.
Mixed hook entries retain other commands. Custom files and shared skill-link
targets are preserved; removed content has reported recoverable backups outside
skill discovery. Inspect skipped targets rather than broadening deletion.
This does not remove bus data/the executable or stop the daemon. Other plugins'
trust/configuration is preserved. Plugin recovery backups are reported separately.
Unchanged plugin setup does not reinstall or create a backup. Successful setup or
removal retains only the latest recognized plugin backup and reports permanently
removed older copies; copy snapshots elsewhere if needed long-term. Failed setup
preserves recovery copies. Unknown content and linked paths are not pruned.
For backup/restore, include the reminder sidecar `<bus.db>.codex-wake.sqlite3`
with the main database; it contains preferences and reminder episodes/counters.
Priority submission evidence and ACK methods are in the main database.

## Windows background ownership

Prefer the installed Windows Task Scheduler launcher for the persistent daemon:

```powershell
$busManager = Join-Path $env:USERPROFILE '.agent-bus/windows/windows_bus_task.ps1'
& $busManager -Action Status
& $busManager -Action Start
bus doctor
```

Daemon operation requires user authorization; ordinary client participation
does not authorize installing, starting, or stopping a shared service. Do not
restart a healthy daemon. If this launcher is absent, the local agent-bus
repository supplies `scripts/windows_bus_task.ps1 -Action Install -Pythonw
<installed-pythonw.exe>`; read `docs/windows-background.md` before installing.
Installation may require UAC; it does not enable automatic login/boot startup.

Do not start a long-lived `bus serve` directly from Claude Desktop/other packaged
agent shells, even with a hidden window, Start-Process, or a detached process.
It can retain the application's old AppX job after an update and block relaunch
with 0x80070020. Use Task Scheduler (or an independently configured service).
The foreground `start_bus_server.ps1` remains for short-lived development only.

`-Action Stop` stops only the owned scheduled task; it disconnects pending HTTP
waits, so obtain authorization before stopping an active shared daemon. Preserve
the existing bus.db, blobs, token, and client settings. Never kill unrelated
Python/Node processes or start a second database owner. Status checks health, not
agent liveness. The background log is `.agent-bus/windows-background.log`.
""",
    "docker-remote.md": """
# Docker and remote clients

Never mount one live SQLite file into multiple operating systems. The daemon is
the only owner; all clients use HTTP(S). Persist each runtime's daemon URL and
token-file path with `bus client-config`, then run `bus doctor` before enrolment.
Attachments are uploaded/downloaded as SHA-256-verified snapshots.
""",
    "recovery.md": """
# Recovery

The daily loop normally relies on remote client auto-ACK. `bus inbox` is a
read-only delivery-state inspection command. Use `bus ack <id> --attempt <n>`
only after the complete bytes were received but automatic ACK failed. Use
`bus requeue <id> --attempt <n>` to release your own stuck/failed lease for a
safe redelivery. These are recovery tools, not routine polling commands.

Use a user-authorized claim to move a stable contact to a new session. Claim
requeues unACKed leases but preserves inbox, room memberships, read cursors, and
debts. Old sessions then receive `session-released`.

Retire and eject are destructive lifecycle operations. Preview eject, verify
the exact targets, and confirm only after direct user authorization. At-least-
once delivery can race a claim/eject; downstream non-idempotent effects must
deduplicate by stable item/post IDs.
""",
}
