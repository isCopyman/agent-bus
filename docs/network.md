# Windows, Docker, and remote agents

## Architecture

There is exactly one SQLite owner: whichever Windows or Linux host runs
`bus serve`. Every client uses HTTP; agents on the daemon host do not bypass it
and do not open the database directly. The diagram below uses a Windows owner,
but the server interface is identical on a remote Linux host.

```text
Windows agent ── 127.0.0.1 ──────────────┐
Docker agent ── host.docker.internal ────┤
LAN agent ── private Windows IP ─────────┼── Windows bus serve ── local bus.db + blobs/
Remote agent ── public HTTPS / VPN ──────┘
```

Do not bind-mount the live `bus.db` into Linux and do not put it on a network
filesystem. SQLite locking and WAL are local-filesystem coordination mechanisms;
the daemon is the boundary that makes Windows/Linux/remote concurrency safe.

There are three independent credential layers:

- The bearer token authorizes a runtime to reach this bus deployment.
- `--session` authorizes an agent session to act as one stable contact. Enrol
  with the full current session id; later operations accept a unique prefix of
  at least six characters.
- The owner UI admin token is local control-plane material used only to mint a
  one-time browser handoff. It is not an agent credential and must not be copied
  to clients.

Possession of the bearer token does not bypass contact/session checks.

## 1. Start the daemon owner

From this repository in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_bus_server.ps1
```

The script creates `%USERPROFILE%\.agent-bus\token` and `admin-token` on first
use without printing either secret, then starts a foreground listener on
`0.0.0.0:7777`.
The default database remains `%USERPROFILE%\.agent-bus\bus.db`.

On Linux, create an owner-only token file out of band and run the same daemon:

```bash
bus serve --listen 0.0.0.0 --port 7777 \
  --token-file /etc/agent-bus/token \
  --admin-token-file /etc/agent-bus/admin-token \
  --db /var/lib/agent-bus/bus.db
```

Use a service manager for a permanent deployment. The database and blob
directory remain local to that one host; only the HTTP(S) endpoint is shared.
Omit `--admin-token-file` to disable owner UI handoff on deployments that do not
need it. Static UI assets reveal no data without an authenticated browser session.
The one-time handoff travels only in the URL fragment. The exchanged UI token
stays in per-tab `sessionStorage` and is sent through `X-AgentBus-UI`, not a
cookie. UI requests accept only the daemon's exact loopback host and port;
state-changing requests additionally require an exact same-origin `Origin` and
`application/json`. This keeps unrelated localhost ports outside the UI trust
boundary.

Windows-local clients need no URL override: they default to
`http://127.0.0.1:7777` and discover the same default token file. A LAN client
sets `BUS_URL=http://<windows-lan-ip>:7777`; Docker uses the host alias below.

For loopback-only use, pass `-ListenAddress 127.0.0.1`. For a custom database,
pass `-Db D:\path\bus.db`. The service also accepts a certificate/key pair:

```powershell
.\scripts\start_bus_server.ps1 `
  -ListenAddress 0.0.0.0 `
  -TlsCert D:\secrets\bus.crt `
  -TlsKey D:\secrets\bus.key
```

If Windows Firewall blocks Docker or a private VPN peer, add a narrowly scoped
inbound rule for TCP 7777 on the Private profile. Do not expose an unrestricted
plain-HTTP rule to the public Internet.

## 2. Docker Desktop client

Install the CLI inside the container. In the current workspace mount, for
example:

```bash
python -m pip install /workspace/agent-bus
```

Mount the Windows token read-only and set the backend:

```yaml
services:
  agent:
    environment:
      BUS_URL: http://host.docker.internal:7777
      BUS_TOKEN_FILE: /run/secrets/agent-bus-token
      BUS_DOWNLOAD_DIR: /root/.agent-bus/downloads
    volumes:
      - C:/Users/example/.agent-bus/token:/run/secrets/agent-bus-token:ro
```

Then verify the actual route before enrolling:

```bash
bus client-config --url http://host.docker.internal:7777 \
  --token-file /run/secrets/agent-bus-token
unset BUS_URL BUS_TOKEN BUS_TOKEN_FILE BUS_CA
bus doctor
bus whoami --session <current-full-session-id>
bus recv --session <prefix> --wait --all --timeout 3600
```

`bus doctor` must report `"backend": "http"` and the expected daemon URL.
It also reports the resolved `client.executable` and client-config path. The
executable must belong to the same container/OS that launches hooks.

## 3. LAN and remote clients

A trusted LAN machine can use the Windows private address:

```bash
export BUS_URL=http://192.168.1.20:7777
export BUS_TOKEN_FILE=$HOME/.config/agent-bus/token
bus doctor
```

Scope the Windows Firewall rule to the Private profile and the intended LAN
subnet. Plain HTTP here assumes the LAN is trusted; use HTTPS if it is not.

For remote servers, an encrypted Tailscale/WireGuard address is simplest:

```bash
export BUS_URL=http://<windows-private-vpn-ip>:7777
export BUS_TOKEN_FILE=$HOME/.config/agent-bus/token
bus doctor
```

Copy the token out-of-band as a file with owner-only permissions. Do not paste it
into an agent prompt, transcript, repository, image, or command history.

If the remote server must use a public IP/domain, terminate HTTPS at `bus serve` using
`--tls-cert/--tls-key` or at a hardened reverse proxy. A client using a private
CA sets both `BUS_URL=https://...` and `BUS_CA=/path/to/ca.pem`. Plain HTTP plus
a bearer token is forbidden on the public Internet. Prefer a stable DNS name,
restrict the inbound firewall rule to the remote server's source IP, and keep
the daemon database/management port otherwise closed.

### SSH tunnel fallback

SSH is an optional carrier for the same HTTP API, not a second bus transport.
If the remote host can reach Windows OpenSSH, run this on the remote host:

```bash
ssh -N -L 17777:127.0.0.1:7777 windows-user@windows-host
export BUS_URL=http://127.0.0.1:17777
```

If Windows is behind NAT but can initiate an outbound connection to a public
remote server, a reverse tunnel can expose the daemon only on that server's
loopback interface:

```powershell
ssh -N -R 127.0.0.1:17777:127.0.0.1:7777 remote-user@remote-host
```

The remote agent again uses `BUS_URL=http://127.0.0.1:17777`. Keep bearer-token
auth enabled inside either tunnel. Tunnel supervision, SSH keys, keepalives,
Windows sshd, and NAT/firewall configuration are external operations; agent-bus
does not add `ssh exec` code or change command semantics for this path. For a
permanent multi-host deployment, a Tailscale/WireGuard overlay is usually less
fragile than supervising SSH tunnels.

## 4. Commands and attachments

Every client forwards contact, inbox, room, lifecycle, GC, and hook operations
to the daemon. Deprecated role/project commands remain forwarded during the
temporary compatibility period but are hidden from normal help.

`recv --wait --all` is the recommended HTTP long-poll: it returns the current
ready batch plus any `owed` reminders and preserves its requested timeout.
All CLI stdout/stderr is UTF-8 even when redirected on Windows. Decode JSON and
diagnostics as UTF-8 in wrappers, scripts, and CI rather than using host locale.
`send --attach` uploads a snapshot. On receive, each blob is downloaded into
`BUS_DOWNLOAD_DIR` (default `~/.agent-bus/downloads`), verified by SHA-256, and
the JSON `attachments[].file` value is rewritten to that local path. No Windows
path is handed to a Linux or remote agent.

Room-history search returns matching attachment filenames as metadata under
`attachment_matches`; it does not fetch or search blob contents. Use a normal
room read around the returned post ID when the actual attachment is needed.

The client defaults to 64 MiB per attachment (`BUS_MAX_ATTACHMENT_MB`); the
server defaults to a 96 MiB request body (`--max-request-mb`). Large artifacts
should stay in an artifact store with only a reference sent over the bus.

## 5. Hooks and lifecycle

Hook commands do not need a separate network implementation: when the hook
runtime has `bus` on PATH, `bus hook-context` uses the same HTTP backend and
preserves the Stop hook's exit code. Store URL/token-file/CA discovery with
`bus client-config` so this does not depend on hook environment inheritance.

New runtime bootstrap checklist:

1. Install the package as the same OS/container user that executes hooks and verify
   `command -v bus` (Linux) or `Get-Command bus` (Windows).
2. Mount/copy the token as a file readable inside that environment; never put
   its contents in hook JSON or prompts.
3. As that same user, run `bus client-config --url <reachable-url> --token-file <runtime-path>`;
   add `--ca <runtime-ca-path>` for a private HTTPS CA.
4. Unset BUS environment overrides and run `bus doctor`; confirm HTTP backend,
   URL, executable, and config path.
5. From the working directory, pipe a disposable session-id JSON object to the
   exact `bus hook-context --event session-start` command
   stored in the hook file. A successful manual command proves executable and
   network discovery, but not that the vendor currently dispatches hooks.

Choose extension scope explicitly in each runtime:

```bash
bus setup --scope global
bus setup --scope project
bus setup --scope project --skill-path .skillshare/skills  # then skillshare sync
bus setup --hooks --scope project
bus setup --hooks --scope global
```

Custom skill paths replace the vendor defaults and may be repeated. This keeps
SkillShare's `.skillshare/skills` as the editable source of truth while its
`sync` command publishes to agent discovery targets. Hooks remain direct vendor
configuration because SkillShare manages skills, not runtime hook dispatch.

`bus setup --hooks` now refuses to write hooks when `bus` is absent from the
current runtime/user PATH and reports the resolved runner path. This is a
setup-time preflight; the exact hook smoke test remains necessary because a
vendor may launch hooks with a more restricted PATH than the interactive shell.

Client discovery precedence is deterministic: CLI `--url/--ca`, then BUS
environment variables, then `client.json`, then platform defaults. Token
precedence is `BUS_TOKEN`, `BUS_TOKEN_FILE`, configured `token_file`, then the
default `~/.agent-bus/token`. Clear stale environment overrides when diagnosing
a mounted token file.

Hooks are not an identity authority. Every contact operation still requires the
current `--session` credential. If a runtime does not dispatch SessionStart or
Stop hooks, run `bus doctor` and `bus whoami` explicitly and follow the
installed `agent-bus` skill/AGENTS instructions. Transport, session locking,
and messaging remain fully usable without hook delivery.

## 6. Troubleshooting

| Symptom | Check |
|---|---|
| `network-token-required` | Set `BUS_TOKEN_FILE` or `BUS_TOKEN` in that runtime. |
| HTTP 401 / `unauthorized` | Client token file differs from the server token file. |
| `network-unavailable` in Docker | Ensure the Windows listener uses `0.0.0.0`, then test `host.docker.internal:7777` and Windows Firewall. |
| Client tries to use `--db` | Only `bus serve` owns SQLite; point the client at the daemon URL. |
| `not-enrolled` | Run `bus whoami` with the current full session id. |
| `session-released` | The contact was claimed by a newer session; use the current session or an authorized claim. |
| Attachment path is missing | Set a writable `BUS_DOWNLOAD_DIR`; the client verifies and materializes blobs there. |
| Long poll ends around an hour | Re-run `recv --wait --all`; the transport is deliberately bounded and reconnectable. |
