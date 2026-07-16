# agent-bus

A squad-style **minimal CLI message bus** for agent collaboration (planner / coder /
reviewer, 2–3 roles). One thin authenticated HTTP daemon owns SQLite; every
Windows, Docker, LAN, and remote agent uses the same API and lifecycle. Each
runtime changes only the daemon address it can reach. See
[docs/lifecycle-design.md](docs/lifecycle-design.md) for the current GUI-first
design and [PLAN.md](PLAN.md) for historical context.

## Install & Quickstart

```bash
python -m pip install .  # installs the `bus` command for this runtime/user
bus setup --scope global
bus doctor              # Windows defaults to http://127.0.0.1:7777

bus register --as planner --project demo --session <planner-full-session-id>
bus register --as coder --project demo --session <coder-full-session-id>  # in coder session
bus send --to coder --from planner --project demo --session <planner-prefix> --body "task..."
bus recv --as coder --project demo --session <coder-prefix> --wait --all --timeout 570
bus leave --as coder --project demo --session <coder-prefix>  # explicit departure; seat stays reserved
bus quit --as coder --project demo --session <coder-prefix>   # permanently release the seat
```

The daemon is a durable role mailbox, not a runtime supervisor. `send` commits
mail to `(project, role)` and never probes or repeatedly pushes to a receiver.
`recv --wait --all` is the recommended client-owned pull: while active it checks an empty mailbox
once per second by default (`--poll` is configurable), atomically leases a
batch of all currently ready messages, downloads the response/attachments, and
auto-ACKs byte receipt. The same response also includes any already-read but
unanswered requests as `owed`; if only debt exists, wait returns immediately.
The single-message FIFO form remains available by omitting `--all`. With no
wait call, mail simply remains pending until the next recv. No wait, online,
working, or dead state is persisted or inferred.

Parking is a foreground behavioral contract, not a background job. Keep the
current agent turn open until `recv --wait --all` returns; if the tool exposes a
process/session handle, poll that same handle before finalizing. Never end the
turn while wait continues or claim that a detached wait will wake the model.
If foreground blocking cannot be maintained, cancel wait before returning and
reconcile `owed` plus `inbox` on the next real wake.

Start the daemon first in a separate PowerShell using the script below. To enrol
an agent session, tell it: "use the agent-bus skill, register as coder".

The executable and its extensions have separate installation scopes. Install
`bus` once in every OS/container that runs an agent. This deployment uses the
global skill in each runtime; project and SkillShare copies are unnecessary
unless an explicitly isolated variant is wanted. Updating the Python package
does **not** update an existing skill copy, so rerun `bus setup --scope global`
after every package upgrade. Hooks are optional, never installed by
`pip install` or plain `bus setup`, and are not required for messaging or
lifecycle:

```bash
# Preferred deployment: refresh the global skill after installing/upgrading bus.
bus setup --scope global

# Optional isolated copies; do not use these for the normal shared deployment.
bus setup --scope project

# A custom skills root may be repeated. This also supports SkillShare sources.
bus setup --scope project --skill-path .skillshare/skills
skillshare sync   # only when .skillshare/skills is managed by SkillShare

# Hooks: project is the default; global is explicit.
bus setup --hooks --scope project --project demo
bus setup --hooks --scope global
```

Without `--skill-path`, Claude uses `.claude/skills` (project) or
`~/.claude/skills` (global), while current Codex discovery uses `.agents/skills`
(project) or `~/.agents/skills` (global). A custom path may name a skills root,
an `agent-bus` directory, or the exact `SKILL.md`; it replaces vendor defaults.
Project hooks use `.claude/settings.local.json` and `.codex/hooks.json`; global
hooks use `~/.claude/settings.json` and `~/.codex/hooks.json`. Global hooks do
not hard-code one bus project; bound sessions are resolved by session id.

The daemon database defaults to `~/.agent-bus/bus.db`; only `bus serve` accepts
`--db`. Agent and admin commands never open SQLite directly. Windows-local
clients default to `http://127.0.0.1:7777`; other runtimes set `$BUS_URL`.

Every command acting as a role requires its current session credential. Use the
full id from the latest SessionStart notice when registering; subsequent commands
accept a prefix of at least six characters (or `$BUS_SESSION`). Never copy a
session id from older transcript text: forks receive a different id. This protects
against accidental role confusion on one machine, not a malicious local process
that can read the same SQLite database. One app session binds exactly one bus role.

## Windows + Docker + remote daemon

Do **not** mount one live `bus.db` into both Windows and Linux. Choose exactly
one daemon host for the database and expose commands through the authenticated
service. This Windows example creates a token and starts the owner:

```powershell
# Creates ~/.agent-bus/token on first run without printing it, then serves in foreground.
powershell -ExecutionPolicy Bypass -File .\scripts\start_bus_server.ps1
```

Install the same package in Docker, on another LAN machine, or on a remote host,
then select the reachable daemon URL. The session credential remains mandatory
on every role operation; the network token is a separate deployment credential.

```bash
python -m pip install -e /path/to/agent-bus
export BUS_URL=http://host.docker.internal:7777   # Docker Desktop -> Windows
export BUS_TOKEN_FILE=/run/secrets/agent-bus-token
bus doctor
bus register --as docker-coder --project demo --session <current-full-session-id>
```

LAN clients use the Windows private address, such as `http://192.168.1.20:7777`.
A public remote server may use the Windows public IP/domain, but that endpoint
must be HTTPS with token auth (and preferably a source-IP firewall rule); set
`BUS_CA` for a private CA. Never send a bearer token over public plain HTTP.
Attachments are uploaded and downloaded as verified snapshots,
so returned `attachments[].file` paths are local to each recipient. Full setup,
Docker Compose wiring, TLS, and troubleshooting are in
[docs/network.md](docs/network.md).

`bus doctor` must report the shared `http` backend. `$BUS_URL`,
`$BUS_TOKEN_FILE`, `$BUS_TOKEN`, `$BUS_CA`,
and `$BUS_DOWNLOAD_DIR` are honored by every normal CLI command.
CLI stdout/stderr is always UTF-8, including redirected Windows output; scripts
and CI must decode it as UTF-8 rather than the host locale.
For hooks and other sanitized runtimes, persist discovery instead of relying on
environment inheritance:

```bash
bus client-config --url http://host.docker.internal:7777 \
  --token-file /run/secrets/agent-bus-token
bus doctor
```

The `bus` executable itself must be installed on PATH for the same OS/container
user that actually launches the hook; that user's home owns `client.json`. A
Windows absolute path is never reused in Linux.
`bus setup --hooks` performs a PATH preflight and reports the runner it found;
the skill then requires an exact manual hook smoke test in the target runtime.

## User-admin bulk eject

Stale, closed, or otherwise unreachable sessions cannot run their own `quit`.
A user can preview and then atomically release several session seats across projects:

```bash
bus eject --target demo-a:abc123 --target demo-b:def456
bus eject --target demo-a:abc123 --target demo-b:def456 --confirm
```

Each target is a `project:session-prefix` pair with a minimum six-character prefix.
Preview reports only binding/mailbox facts (`explicitly_left`, pending, leased,
and owed); it never guesses whether a GUI runtime is online or working.
Every target must resolve to exactly one seat; otherwise confirmation removes
nothing. `eject` may only follow a direct user instruction—bus peers cannot
authorize an agent to eject somebody else. Pending mail remains queued by
project/role. UnACKed leases return to the mailbox; ACKed unanswered requests
are marked abandoned and their senders are notified. A rare in-flight response
can still be acted on by the old GUI while a successor later receives the same
stable `msgid`; exactly-once side effects require downstream fencing.

## Status

- [x] P1: `register` / factual `ls` / explicit `leave`; seats never expire from
      silence and no online/working/wait state is inferred.
- [x] P2: durable `send`, FIFO single recv plus `--all` batch recv, short delivery lease, attempts,
      client-byte `ack`, `inbox`, `owed`, and `--broadcast`. ACK happens only
      after the response and attachment snapshots reach the client.
- [x] P3: client-owned blocking `recv --wait --all`. It returns the ready batch
      and existing owed reminders together. With no wait, messages remain pending;
      the next wait pulls backlog. Wait/runtime state is not persisted.
- [x] P4: no double-consume — two concurrent `recv --wait` on one message: exactly one wins,
      the other times out with `msg: null`
- [x] **Live two-app test (2026-07-13)**: a second real Claude Code session (separate window,
      Opus 4.8) followed a pasted protocol prompt with zero code changes:
      register → park in `recv --wait` → answer identity ping → execute a real task
      (line-count command, correct answer) → reply over the bus → **auto re-park**
      (age_s 0.1) → received `BYE` sentinel → clean `leave` (the pre-split lifecycle;
      current protocol uses `quit` for permanent release). Full lifecycle
      validated across two independent app sessions.
- [x] **Skill-driven enrollment test (2026-07-13)**: after `bus setup`, a fresh Sonnet
      subagent was told ONLY "use the agent-bus skill, register as coder". It autonomously
      found the skill, registered, parked with the correct `--timeout 570`, answered an
      identity query, opened an image attachment via Read and described it correctly
      (claim-check works for vision), then obeyed `BYE` -> clean `leave` under the
      pre-split protocol (now `quit`). Zero pasted protocol.
- [x] **Project isolation (2026-07-14)**: identity is now `(project, role)` — projects are
      isolated groups (WeChat-group semantics). Two groups can each have their own `coder`.
      send/broadcast/ls/inbox/owed scoped to own group; explicit cross-group DM via
      `--to project:role` (from/reply_hint auto carry full addresses). v0 db auto-migrates.
- [x] P5 (partial): `bus gc` prunes old terminal messages/orphan blobs but never
      seats, pending mail, or reply debts; `bus requeue` releases one unACKed
      delivery attempt.
- [x] P5 (rest): stdlib-only `test_bus.py` regression suite
- [x] P6: hooks (2026-07-14). One vendor-neutral command `bus hook-context` serves BOTH
      Claude Code and Codex (identical hook schema & stdin `session_id`):
      SessionStart -> factual mailbox snapshot (identity, pending/leased, debts) or soft hint
      with the session id for unbound sessions; Stop -> exit-2 reply-debt gate
      (honors `stop_hook_active` anti-loop; silent & never blocks non-participants).
      Identity = persistent session_id binding created at `register --session <id>`;
      all role operations validate it, `leave` keeps the seat, `quit` releases it,
      and only explicit `--takeover` can rebind it to another session.
      `bus setup --hooks --scope project` writes project-scoped configs:
      `.claude/settings.local.json` (+ env BUS_PROJECT) and `.codex/hooks.json`
      (Codex: trust once via /hooks; project .codex layer must be trusted). Global
      user hooks are also supported. Hook delivery remains best-effort: if a
      runtime does not dispatch a configured hook, the skill/AGENTS instructions
      and explicit `bus doctor` + `register` are the fallback. This is an optional
      capability only; the current Windows/project deployment has no bus hooks installed.
- [x] P7: authenticated HTTP daemon (2026-07-15): the daemon alone owns SQLite;
      every client uses the same API (Windows defaults to loopback; Docker/LAN/remote
      select their reachable `BUS_URL`); bearer-token auth, optional
      TLS/custom CA, long-poll `recv --wait --all`, exit-code-preserving hook forwarding,
      attachment upload/download with SHA-256 verification, and `bus doctor`.
      The full suite contains 96 regression checks for delivery
      lease/redelivery, mailbox inheritance, protocol mismatch, wrong-token
      rejection, and command-whitelist enforcement.
- [x] **Windows + Docker protocol-4 smoke test (2026-07-15)**: upgraded both
      runtimes and their global skills to `agent-bus 0.4.0`, reached the one
      Windows daemon from Docker through `host.docker.internal`, and received two
      Windows-sent messages in one Docker `recv --wait --all` batch. Temporary
      roles were then quit and released.
- [x] **Mounted Docker hook test (2026-07-15)**: installed `agent-bus 0.2.1`
      inside a representative Linux container, persisted a container-local client
      config, cleared inherited BUS connection variables, and ran exact
      SessionStart/Stop commands from a bind-mounted project. SessionStart injected
      context; after consuming a real request, Stop preserved stderr and exit code 2.
