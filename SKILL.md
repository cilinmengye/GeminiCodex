---
name: gemini-codex
description: >-
  Orchestrate event-driven, zero-polling collaboration between Antigravity/Gemini
  (Conductor) and Codex (Worker, local or remote SSH) using bounded task briefs,
  a kernel-interrupt reply bus, and independent audit gates. Use when the user
  wants Gemini and Codex to co-develop, debug, benchmark, research, or ship
  changes across multi-step engineering tasks; do not use for simple one-turn
  questions or single-agent edits that do not involve Codex.
metadata:
  short-description: Event-driven Gemini (Conductor) + Codex (Worker) collaboration workflow
  workflow_pattern: conductor-worker-zero-polling
  supports:
    - remote-ssh-linux-codex
    - local-windows-codex
    - local-unix-codex
---

# Gemini + Codex Collaboration Skill

## Core Rule

Treat **Gemini (Antigravity)** as the **Conductor** (architecture, scoping,
verification, and decision gates) and **Codex** as the **Worker** (heavy
execution, coding, testing, and profiling inside a persistent thread on the
target host). Communicate exclusively through **bounded single-round briefs**
and the **zero-polling event-driven bridge** in `scripts/`. Never poll with
`sleep` loops, never bundle an entire multi-stage project into one unchecked
Codex turn, and never trust a summary without inspecting raw artifacts.

## Operating Modes

Select the mode matching where the active Codex thread lives:

- **`remote-ssh`** *(most common for GPU/Linux dev servers)*: Conductor runs
  locally (Windows/macOS/Linux); Codex thread runs on a remote Linux host via
  SSH (`scripts/remote_bridge.py` deployed on remote + `scripts/conductor.ps1`
  or `scripts/conductor.py` invoked locally).
- **`local-windows`**: Conductor and Codex Desktop both run on the same Windows
  machine (`scripts/codex_bridge.ps1` + `scripts/conductor.ps1`).
- **`local-unix`**: Conductor and Codex CLI/Desktop both run on the same Linux
  or macOS machine (`scripts/remote_bridge.py` + `scripts/conductor.py`).

> **Thread-Host Invariant**: A Codex thread belongs to the host where its
> session file lives (`~/.codex/sessions/`). If a Codex Desktop window is
> connected to an SSH host, `codex queue` MUST run on that remote SSH host,
> never locally.

## Supporting References (Load On Demand)

Do not load every reference upfront; read only the file needed for the current
phase:

- Methodology & staged de-risking (how to split work into gated rounds and when
  to pivot): [references/methodology.md](./references/methodology.md)
- Zero-polling bus architecture, SSH flags, and thread discovery:
  [references/protocol-and-bus.md](./references/protocol-and-bus.md)
- Copy-ready Conductor Task Brief template & safety guardrails:
  [references/brief-template.md](./references/brief-template.md)
- Independent Conductor audit & acceptance checklist (diffs, tests, metrics,
  Git hygiene): [references/review-checklist.md](./references/review-checklist.md)
- Failure recovery & troubleshooting (timeouts, stale replies, CRLF, proxies,
  blocked workers): [references/troubleshooting.md](./references/troubleshooting.md)

## Scripts Quick Reference

Run any script with `--help` (Python) or `-Help` (PowerShell) before reading
its source:

- `scripts/conductor.ps1` — Windows PowerShell Conductor CLI (`check`,
  `discover`, `deploy`, `stage`, `arm`, `send`, `status`, `selftest`; zero
  local Python required).
- `scripts/conductor.py` — Cross-platform Python Conductor CLI (same commands,
  stdlib-only).
- `scripts/remote_bridge.py` — Zero-dependency Linux/macOS Worker/Bus bridge
  (`send-to-codex`, `wait-reply`, `reply`, `discover-threads`, `status`,
  `selftest`).
- `scripts/codex_bridge.ps1` — Zero-dependency Windows Worker/Bus bridge
  (`send-to-codex`, `wait-reply`, `reply`, `discover-threads`, `status`,
  `selftest`).
- `scripts/test_bridge.py` — Automated regression test suite for the bridge.

## Standard Round Workflow

Follow this exact invariant sequence for every collaboration session and round:

### 1. Session Bootstrap (Once per Host / Project)

1. Identify the mode (`remote-ssh`, `local-windows`, or `local-unix`), target
   host (SSH alias if remote), target workspace, isolated bus/work directory
   (outside the clean target repo, e.g. `~/work/<task>/.codex_bus`), and Codex
   `THREAD_ID`.
2. If the user has not provided `THREAD_ID`, run `discover` to list recent
   threads on the target host and confirm which thread to reuse (or ask the
   user to open/confirm the thread).
3. Run `check` and `deploy` (which creates `tasks/`, `outbox/`, `inbox/`,
   `listeners/`, uploads `remote_bridge.py` with LF line endings in remote
   mode, and runs `selftest` verifying both HTTP loopback and atomic inbox
   fallback).

### 2. Draft & Stage a Bounded Task Brief

Read [references/brief-template.md](./references/brief-template.md) when
composing the first brief. Every brief MUST specify:

1. **Single-round scope** (`msg_id`, e.g., `step0`, `step1`, `impl_v1`) and an
   explicit stop rule: execute ONLY this round, then call back and wait.
2. **Prior round verdict** (what passed, what failed, and any strategy pivot).
3. **Hard safety constraints**: isolated output paths, repo cleanliness rules,
   environment/hardware pinning, and explicit forbidden actions (by default:
   **NO `git push`**, **NO unapproved commits**, **NO editing unrelated files**,
   **NO fabricating or hiding failures**).
4. **Verification-first deliverables**: correctness checks before performance
   numbers, machine-readable JSON + Markdown report paths, and negative/baseline
   checks where applicable.
5. **Exact callback command** invoking `reply` with `--msg-id`, `--port`,
   `--status done|blocked`, `--summary`, and `--report-file`.

Stage the brief to `<bus_dir>/tasks/<msg_id>_brief.md` via `stage`.

### 3. Arm Listener FIRST, Then Queue Task (Zero-Race, Zero-Polling)

1. **Arm `wait-reply` in a background task first** (`WaitMsBeforeAsync: 3000`,
   `NotificationTimeoutSeconds: <timeout>`):
   - Windows Conductor → Remote Linux:
     ```powershell
     powershell -NoProfile -ExecutionPolicy Bypass -File "<skill>/scripts/conductor.ps1" `
       arm -Mode remote-ssh -HostAlias <host> -BusDir <remote_bus> -MsgId <msg_id> -Port 18923 -TimeoutSec 2400
     ```
   - Unix/Python Conductor → Remote Linux:
     ```bash
     python3 "<skill>/scripts/conductor.py" arm --mode remote-ssh --host <host> \
       --bus-dir <remote_bus> --msg-id <msg_id> --port 18923 --timeout 2400
     ```
2. **Only after `arm` is running**, queue the brief into the Codex thread:
   - Windows Conductor:
     ```powershell
     powershell -NoProfile -ExecutionPolicy Bypass -File "<skill>/scripts/conductor.ps1" `
       send -Mode remote-ssh -HostAlias <host> -BusDir <remote_bus> -ThreadId <thread_id> -MsgId <msg_id>
     ```
   - Verify `QUEUE_EXIT_CODE=0`.
3. **End your turn and wait reactively**. Do NOT poll in a loop or call `sleep`.
   The host notifies you automatically as soon as `wait-reply` prints
   `=== CODEX_REPLY_BEGIN msg_id=<msg_id> ===` and exits `0`.

### 4. Independent Audit & Decision Gate

When woken by Codex's reply:

1. Parse the JSON payload (`status`, `summary`, `report_file`, `report_body`).
2. If `status` is `blocked` or `error`, read the error artifacts, decide whether
   to re-scope/unblock in a follow-up round or escalate cleanly to the user.
3. If `status` is `done`, perform an **independent Conductor audit** using
   [references/review-checklist.md](./references/review-checklist.md): verify
   raw logs/diffs/metrics directly rather than accepting summaries at face
   value.
4. Decide whether to:
   - Advance to the next bounded round (updating prior conclusions),
   - Pivot approach based on empirical evidence,
   - Request a focused fix-up round, or
   - Present the verified artifacts to the user for approval before any
     irreversible action (`git commit`, `git push`, PR creation, deployment).

## Output Contract

At the end of each completed round (or session handoff to the user), summarize
concisely using this structure:

```text
Round / msg_id:
Mode & Target:        (remote-ssh:<host> | local-windows | local-unix, thread_id)
Worker Status:        (done | blocked | error)
Verified Artifacts:   (exact paths checked independently by Conductor)
Audit Verdict:        (pass | pivot | fix-required | user-decision-needed)
Key Findings:         (concise, evidence-backed bullets with exact numbers/diffs)
Next Action:          (next bounded round or explicit approval requested from user)
```

## Non-Negotiable Guardrails

- **Never poll** with shell `sleep` loops; always use kernel-interrupt
  `wait-reply` + reactive task wakeup.
- **Arm before send**: start `wait-reply` before calling `send-to-codex`.
- **One bounded round per dispatch**: forbid Codex from jumping ahead to later
  phases without Conductor verification.
- **Isolate scratch artifacts**: keep `.codex_bus/`, benchmark scripts, logs,
  and reports outside the target Git repository so `git status` stays clean.
- **Human gate on external mutations**: never let either agent run `git push`,
  open public PRs, or perform destructive mutations unless the user explicitly
  approves that exact action.
