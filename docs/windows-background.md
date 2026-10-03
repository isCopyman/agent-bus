# Windows independent background launcher

Use `scripts/windows_bus_task.ps1` when starting Agent Bus from Claude Desktop,
Codex, or another packaged app. The older `start_bus_server.ps1` is a foreground
development helper: hiding/detaching that shell alone does **not** guarantee
escape from its parent's AppX job/container.

The new launcher asks Windows Task Scheduler to create the daemon independently.
Task `AgentBus-Background` runs the installed `agent_bus.cli` in `pythonw.exe`,
without a console, password storage, or administrator runtime privileges.
Registration can require one administrator/UAC approval. S4U is appropriate for
local files and loopback HTTP; it does not supply credentials for network shares.
Use a local database, not an encrypted/network-share deployment.

## Install and operate

Run Install as the same Windows user (elevate that user if required), pointing to
`pythonw.exe` in the environment where `agent-bus` is already installed:

```powershell
.\scripts\windows_bus_task.ps1 -Action Install -Pythonw 'C:\path\to\pythonw.exe'
& "$env:USERPROFILE\.agent-bus\windows\windows_bus_task.ps1" -Action Start
& "$env:USERPROFILE\.agent-bus\windows\windows_bus_task.ps1" -Action Status
& "$env:USERPROFILE\.agent-bus\windows\windows_bus_task.ps1" -Action Stop
```

Install copies the manager and worker into `~/.agent-bus/windows`; repository
moves do not invalidate the installed task. `bus.db` and `token` must already
exist. Install creates a separate owner-only `admin-token` when absent; it is
used by `bus ui` only and is never sent to agents. The listener remains
`127.0.0.1:7777`; client settings are unchanged.
Double-click `start_bus_background.cmd`, `stop_bus_background.cmd`, or
`status_bus_background.cmd` in that installed directory for manual control.
The command window is only a short-lived client; the actual daemon has no window.
Log: `~/.agent-bus/windows-background.log`. No automatic login/boot trigger is
installed. Task execution has no three-day time limit or battery-stop setting.

After Start, run `bus ui` for the communication explorer. On first use it
creates the durable local `Owner` contact when needed and joins that contact to
all active rooms, so the composer works without separate enrolment or room-add
commands. Use `bus ui --read-only` to inspect without a human writer.

Repeated Start uses the existing healthy task (`IgnoreNew`). An occupied port
from an unmanaged daemon fails closed instead of killing/adopting that daemon.
Stop addresses only the named, ownership-checked task; pending HTTP waits may
disconnect. Committed SQLite messages/configuration remain on disk; an in-flight
request may need retry. This wrapper adds no message-delivery guarantees.
Uninstall requires a stopped task and unregisters it only, keeping all files.

## Regression checks

Run `python -m unittest test_windows_launcher`, then parse the PowerShell script
with `System.Management.Automation.Language.Parser`. Real Windows smoke tests:
install, start, authenticated `bus doctor`, repeated Start with unchanged listener
PID, Stop with no listener, and Start again. Verify the live daemon is not a member
of any `Container_Claude_*` job; absence of a package identity alone is not proof.
Do not close a user's active Claude/Code sessions merely to test independence.

On 2026-10-03 an old Claude Desktop 2.16120 container contained exactly the bus
launcher, its Python child, and its console. Stopping that specific daemon caused
AppModel event 217 for the old container; 2.19675 then launched with event 201.
This motivates independent ownership, not blanket process cleanup.

Skill maintenance: `agent_bus/skill.py` is the generated skill's source. Install
the updated Python package, then generate into the configured Skillshare source
with `bus setup --scope global --skill-path <source>/agent-bus` and preview/sync.
Do not edit only a CLI's installed SKILL.md: the next setup would overwrite it.
