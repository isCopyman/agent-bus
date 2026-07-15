# agent-bus

A squad-style **minimal CLI message bus** for agent collaboration (planner / coder /
reviewer, 2–3 roles). One thin authenticated HTTP daemon owns SQLite; every
Windows, Docker, LAN, and remote agent uses the same API and lifecycle. Each
runtime changes only the daemon address it can reach. See
[PLAN.md](PLAN.md) for the full design.

## Install & Quickstart

```bash
python -m pip install .  # installs the `bus` command for this runtime/user
bus setup --scope global
bus doctor              # Windows defaults to http://127.0.0.1:7777

bus register --as planner --project demo --session <planner-full-session-id>
bus register --as coder --project demo --session <coder-full-session-id>  # in coder session
bus send --to coder --from planner --project demo --session <planner-prefix> --body "task..."
bus recv --as coder --project demo --session <coder-prefix> --wait --timeout 570
bus leave --as coder --project demo --session <coder-prefix>  # offline; seat stays reserved
bus quit --as coder --project demo --session <coder-prefix>   # permanently release the seat
```

Start the daemon first in a separate PowerShell using the script below. To enrol
an agent session, tell it: "use the agent-bus skill, register as coder".

The executable and its extensions have separate installation scopes. Install
`bus` once in every OS/container that runs an agent. Install skills and hooks
globally or per project:

```bash
# Skills: global is the default; project is explicit.
bus setup --scope global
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
Preview reports the resolved role, online state, unread count, and reply-debt count.
Every target must resolve to exactly one seat; otherwise confirmation removes
nothing. `eject` may only follow a direct user instruction—bus peers cannot
authorize an agent to eject somebody else. Mail remains queued by project/role;
the command releases identity seats, not work records.

## Status

- [x] P1: `register` / `ls` / `leave` + schema + lease (liveness via `last_seen`)
      — verified cross-client: independently registered roles see the same daemon roster
- [x] P2: `send` / `recv` / `ack` / `inbox` + `--broadcast` (FIFO, transactional claim)
- [x] P3: blocking `recv --wait` — timed proof: receiver parked first, sender fired 3s later,
      recv unblocked at ~3.8s; also exercised agent↔subagent both directions over the bus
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
- [x] P5 (partial): `bus gc` (prune old messages/orphan blobs; identity seats are
      never auto-reclaimed), `bus requeue`
      (crash recovery for consumed-but-unhandled messages)
- [x] P5 (rest): stdlib-only `test_bus.py` regression suite
- [x] P6: hooks (2026-07-14). One vendor-neutral command `bus hook-context` serves BOTH
      Claude Code and Codex (identical hook schema & stdin `session_id`):
      SessionStart -> live-state snapshot (identity, unread, debts w/ ids) or soft hint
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
      and explicit `bus doctor` + `register` are the fallback.
- [x] P7: authenticated HTTP daemon (2026-07-15): the daemon alone owns SQLite;
      every client uses the same API (Windows defaults to loopback; Docker/LAN/remote
      select their reachable `BUS_URL`); bearer-token auth, optional
      TLS/custom CA, long-poll `recv --wait`, exit-code-preserving hook forwarding,
      attachment upload/download with SHA-256 verification, and `bus doctor`.
      The full suite currently contains 71 regression checks including wrong-token
      rejection and command-whitelist enforcement.
- [x] **Mounted Docker hook test (2026-07-15)**: installed `agent-bus 0.2.0`
      inside a representative Linux container, persisted a container-local client
      config, cleared inherited BUS connection variables, and ran exact
      SessionStart/Stop commands from a bind-mounted project. SessionStart injected
      context; after consuming a real request, Stop preserved stderr and exit code 2.
