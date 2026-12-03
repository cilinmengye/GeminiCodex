# Zero-Polling Event Bus & Protocol Specification

## 1. Bus Directory Contract

Every collaboration project uses one dedicated bus directory (`<bus_dir>`)
stored **outside** any clean Git repository (for example,
`~/work/<task>/.codex_bus` on Linux or `D:\work\<task>\.codex_bus` on Windows):

```text
<bus_dir>/
├── remote_bridge.py              # Deployed on remote Linux/macOS host
├── tasks/
│   └── <msg_id>_brief.md         # Staged Conductor brief for round <msg_id>
├── outbox/
│   └── sent_<msg_id>.md          # Exact message queued to Codex (audit log)
├── inbox/
│   ├── reply_<msg_id>.json       # Saved copy after wait-reply receives payload
│   └── reply_<msg_id>.done.json  # Atomic drop file used when HTTP callback fails
└── listeners/
    └── port_<msg_id>.txt         # Bound loopback port while wait-reply is armed
```

## 2. Dual-Channel Zero-Polling Wakeup

`wait-reply` blocks on OS kernel interrupts without any busy loop:

- **Linux (`scripts/remote_bridge.py`)**:
  Uses a single `select.select()` call multiplexing:
  1. **Loopback TCP socket (`127.0.0.1:<port>`)**: instant HTTP POST `/reply`
     delivery. Responds `200 OK` on matching `msg_id`, `200 OK` on
     `GET /health`, and `409 Conflict` if a payload carries a different
     `msg_id` (preventing cross-talk between rounds).
  2. **Linux `inotify` (`IN_MOVED_TO | IN_CLOSE_WRITE`)** on `<bus_dir>/inbox`:
     instant kernel wakeup if the Worker falls back to atomic file drop
     (`reply_<msg_id>.tmp.<pid>` → `os.replace()` → `reply_<msg_id>.done.json`).
  - On non-Linux Unix (e.g., macOS where Linux `inotify` is unavailable),
    loopback HTTP still wakes immediately via `select()`, while a light 1-second
    `select` timeout checks `reply_<msg_id>.done.json` as a portable fallback.

- **Windows (`scripts/codex_bridge.ps1`)**:
  Multiplexes:
  1. .NET `TcpListener` on `127.0.0.1:<port>` (HTTP POST `/reply` + `GET /health`
     + `409 Conflict` on `msg_id` mismatch).
  2. .NET `FileSystemWatcher` (`ReadDirectoryChangesW` kernel interrupt) on
     `<bus_dir>\inbox` for `reply_<msg_id>.done.json`.
  Both signal a single `ManualResetEventSlim` with zero polling.

## 3. Reply Payload Schema

Both bridges emit and consume identical UTF-8 JSON:

```json
{
  "msg_id": "step1",
  "timestamp": "2026-12-03T13:30:00+0800",
  "status": "done",
  "summary": "Concise headline metrics, commit/artifact pointers, and blockers if any.",
  "report_file": "/path/to/results/step1_report.md",
  "report_body": "<full UTF-8 contents of report_file if present>"
}
```

Valid `status` values:
- `done`: Round completed and all required checks passed.
- `blocked`: Worker hit an unexpected blocker (missing dep, busy hardware,
  ambiguous requirement, unexpected failure) and stopped safely for Conductor
  guidance.
- `partial`: Partial deliverables saved (only when explicitly authorized).
- `error`: Unrecoverable execution error; inspect `summary` and logs.

When `wait-reply` receives a matching reply, it prints a deterministic wrapper
to stdout and exits `0`:

```text
=== CODEX_REPLY_BEGIN msg_id=<msg_id> ===
{ ... }
=== CODEX_REPLY_END msg_id=<msg_id> ===
```

## 4. Thread-Host Ownership & Discovery

A Codex thread belongs to the machine whose `~/.codex/sessions/` directory
stores its rollout file:

- If Codex Desktop runs locally on a local workspace → thread lives **locally**
  (`local-windows` or `local-unix`).
- If Codex Desktop is attached to a remote SSH server (e.g. `dev_gpu`) → thread
  lives on the **remote SSH host** (`remote-ssh`). Running `codex queue`
  locally will NOT find the remote thread.

Always verify the thread on the target host before the first round:

```powershell
# Windows Conductor -> remote SSH host
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 discover `
  -Mode remote-ssh -HostAlias <host>
```

```bash
# Cross-platform Python Conductor -> remote SSH host
python3 scripts/conductor.py discover --mode remote-ssh --host <host>
```

## 5. Required SSH & Transport Invariants (`remote-ssh` Mode)

1. **Always pass non-interactive & clean-forwarding flags**:
   `-o BatchMode=yes -o ClearAllForwardings=yes -o ConnectTimeout=10`
   (`ClearAllForwardings=yes` avoids port-binding warnings/failures if the
   user's `~/.ssh/config` defines `LocalForward`/`RemoteForward` tunnels.)
2. **Always pass KeepAlive flags on `arm` (`wait-reply`)**:
   `-o ServerAliveInterval=30 -o ServerAliveCountMax=6`
   Prevents NAT/firewall idle disconnects during long 10–40 minute Worker runs.
3. **Strip `\r` (CRLF → LF)** whenever uploading `.py` or `.md` files from
   Windows to Linux (`conductor.ps1` and `conductor.py` do this automatically).
4. **Bypass HTTP proxies on loopback callbacks**:
   Both `remote_bridge.py` (`urllib.request.ProxyHandler({})`) and
   `codex_bridge.ps1` (`$req.Proxy = $null`) ignore `HTTP_PROXY`/`HTTPS_PROXY`
   when posting to `127.0.0.1`, preventing local proxy tools (Clash, Squid,
   etc.) from breaking callbacks.
5. **Arm before send**:
   Always start `arm` as a background command (`WaitMsBeforeAsync: 3000`,
   `NotificationTimeoutSeconds: <timeout>`) BEFORE running `send`. If a reply
   still arrives while the listener is disconnected, the Worker's atomic
   `inbox/reply_<msg_id>.done.json` persists on disk and the next `arm` call
   consumes it immediately.
6. **Unique `msg_id` per round**:
   Never reuse a completed `msg_id` unless you intentionally clean or archive
   its previous `inbox/reply_<msg_id>.done.json` file; otherwise `wait-reply`
   will immediately return the old reply. Prefer monotonic IDs (`step0`,
   `step1`, `step1_fix1`, `impl_v1`, `impl_v2`).
