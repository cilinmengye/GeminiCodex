# Troubleshooting & Battle-Tested Edge Cases

## 1. `codex queue` Fails to Find Thread ID

**Symptom**: `codex queue --thread <id> ...` exits non-zero or says thread not
found.

**Cause**: Codex threads belong to the host where their session file lives
(`~/.codex/sessions/`). If the user opened an SSH-attached Codex Desktop window
for `dev_server`, the thread lives on `dev_server`, NOT on local Windows.

**Fix**:
1. Run `conductor.ps1 discover -Mode remote-ssh -HostAlias <host>` (or
   `conductor.py discover --mode remote-ssh --host <host>`) to inspect threads
   on the remote host.
2. Always invoke `send` in `remote-ssh` mode when the thread lives remotely.

## 2. `codex` Binary Not Found Over Non-Interactive SSH

**Symptom**: `FileNotFoundError: Could not locate 'codex' CLI binary` when
invoked via `ssh host "python3 ..."` without a login shell.

**Cause**: `nvm`, `~/.local/bin`, or custom PATH exports in `~/.bashrc` /
`~/.profile` are not loaded in non-login SSH commands.

**Fix**:
- `scripts/remote_bridge.py` automatically searches `PATH`, `~/.local/bin`,
  `/usr/local/bin`, `/opt/homebrew/bin`, and `~/.nvm/versions/node/*/bin`.
- `conductor.ps1` / `conductor.py` wrap `send-to-codex` in `bash -lc` and also
  accept `--codex-bin /exact/path/to/codex` if installed in a non-standard path.

## 3. Windows CRLF Corrupting Remote Python Scripts or Briefs

**Symptom**: `/usr/bin/env: 'python3\r': No such file or directory` after
copying a script from Windows to Linux via `scp`.

**Fix**:
- Always deploy via `conductor.ps1 deploy` / `conductor.py deploy` (which
  strips `\r` automatically with `sed -i 's/\r$//'`).
- Keep `.gitattributes` enforcing `eol=lf` for `*.py`, `*.sh`, and `*.md`.

## 4. Loopback HTTP Callback Fails Due to `HTTP_PROXY` / `HTTPS_PROXY`

**Symptom**: Worker runs `reply` and sees HTTP 502/503 or connection error to
`127.0.0.1:<port>` while a local proxy (e.g., Clash on `127.0.0.1:17890`) is
exported in the shell.

**Fix**:
- Both `remote_bridge.py` (`urllib.request.ProxyHandler({})`) and
  `codex_bridge.ps1` (`$req.Proxy = $null`) bypass all proxies automatically.
- Even if loopback HTTP is still blocked by a firewall or crashed listener,
  `reply` automatically falls back to atomic inbox drop
  (`<bus_dir>/inbox/reply_<msg_id>.done.json`).

## 5. `wait-reply` Immediately Returns an Old Reply

**Symptom**: `arm` exits immediately with yesterday's JSON payload.

**Cause**: Reusing a `msg_id` whose `<bus_dir>/inbox/reply_<msg_id>.done.json`
already exists on disk.

**Fix**:
- Use a unique `msg_id` per round (`step1`, `step1_fix1`, `step2`, ...), OR
- Delete the old file before arming (or pass `--clean` to `wait-reply`).

## 6. SSH Drops Mid-Round During a Long Task

**Symptom**: The background `arm` SSH command exits with code `255` (`broken
pipe` / connection reset) while Codex is still working on the remote host.

**Fix**:
1. Ensure `-o ServerAliveInterval=30 -o ServerAliveCountMax=6` is used
   (default in `conductor.ps1` / `conductor.py`).
2. Do **NOT** re-send the task! Simply re-run `arm` with the exact same
   `--msg-id` and `--port`.
   - If Codex already finished while SSH was down, Codex's `reply` fell back to
     atomic inbox drop (`inbox/reply_<msg_id>.done.json`), so the new `arm`
     immediately prints the reply and exits `0`.
   - If Codex is still running, the new `arm` binds the port and watches
     `inbox/` again seamlessly.

## 7. Port Already in Use (`Address already in use`)

**Symptom**: `wait-reply` fails to bind `--port 18923`.

**Cause**: An orphaned `wait-reply` process from an earlier run is still
listening on `18923`, or two concurrent sessions share the same host.

**Fix**:
- Pick a distinct port per active session (e.g. `18924`), OR pass `--port 0`
  (ephemeral port) and tell Codex to reply with `--port auto` (which reads
  `<bus_dir>/listeners/port_<msg_id>.txt`), OR kill the stale background task.

## 8. Worker Replies `status=blocked`

**Action**:
1. Never blindly retry the exact same brief.
2. Read `summary` and `report_body` (plus any remote log paths referenced).
3. If the blocker is environmental/technical and within authorized scope (e.g.,
   busy GPU 0 → switch to idle GPU 1), issue a new round (`<msg_id>_v2`) with
   updated constraints.
4. If the blocker requires a user decision, credential, or policy exception,
   stop and present clear options to the user.
