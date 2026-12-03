# Gemini + Codex Collaboration Skill (`gemini-codex`)

A general-purpose, zero-polling, event-driven collaboration skill enabling **Gemini / Antigravity (Conductor)** and **Codex (Worker)** to co-execute complex engineering, debugging, research, and open-source tasks reliably across **remote SSH Linux servers** or **local Windows/macOS/Linux machines**.

## Core Architecture

```text
  Antigravity / Gemini (Conductor)                     Codex Thread (Worker)
  ────────────────────────────────                     ─────────────────────
  1. Decompose task into 1 bounded brief
  2. Stage brief → <bus_dir>/tasks/<msg_id>_brief.md
  3. Arm wait-reply (background task, 0% polling)
       ├── Loopback HTTP POST (127.0.0.1:<port>/reply)
       └── Kernel FS watch (Linux inotify / Win FileSystemWatcher)
  4. Queue brief via `codex queue --thread <id> --resume`  ──▶  5. Execute strictly within round scope
  6. Yield turn (reactive wakeup on reply)                      6. Write JSON + Markdown artifacts
                                                           ◀──  7. Run `reply` (HTTP POST → atomic inbox fallback)
  8. Independently audit raw diffs/logs/metrics
  9. Gate next round / pivot / user approval
```

## Directory Layout

```text
gemini-codex/
├── SKILL.md                       # Skill entrypoint (progressive disclosure)
├── agents/
│   └── openai.yaml                # Cross-agent UI metadata (Codex & Antigravity compatible)
├── references/
│   ├── methodology.md             # Conductor–Worker methodology & staged de-risking model
│   ├── protocol-and-bus.md        # Zero-polling bus design, SSH flags & thread discovery
│   ├── brief-template.md          # Reusable Conductor Task Brief template & guardrails
│   ├── review-checklist.md        # Independent Conductor audit & acceptance checklist
│   └── troubleshooting.md         # Failure recovery & battle-tested edge cases
└── scripts/
    ├── remote_bridge.py           # Zero-dependency Linux/macOS zero-polling bridge
    ├── codex_bridge.ps1           # Zero-dependency Windows zero-polling bridge
    ├── conductor.ps1              # Windows PowerShell Conductor CLI (no local Python needed)
    ├── conductor.py               # Cross-platform Python Conductor CLI (stdlib-only)
    └── test_bridge.py             # Automated unittest suite for bridge & conductor
```

## Installation

### Antigravity (Global — Auto-Discovered in Every Project)

```bash
git clone https://github.com/cilinmengye/GeminiCodex.git ~/.gemini/config/skills/gemini-codex
```

On Windows PowerShell:

```powershell
git clone https://github.com/cilinmengye/GeminiCodex.git "$env:USERPROFILE\.gemini\config\skills\gemini-codex"
```

Once installed, Antigravity automatically discovers `gemini-codex`, or you can invoke it explicitly with `/gemini-codex`.

### Codex CLI / Desktop (Optional Mirror)

```bash
git clone https://github.com/cilinmengye/GeminiCodex.git ~/.codex/skills/gemini-codex
```

## Quick Start (Remote SSH Mode)

```powershell
# 1. Discover active Codex threads on the remote SSH host
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 discover `
  -Mode remote-ssh -HostAlias <ssh_host>

# 2. Deploy remote_bridge.py and run HTTP + inotify self-test
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 deploy `
  -Mode remote-ssh -HostAlias <ssh_host> -BusDir ~/work/demo/.codex_bus

# 3. Stage a round brief
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 stage `
  -Mode remote-ssh -HostAlias <ssh_host> -BusDir ~/work/demo/.codex_bus `
  -MsgId step0 -LocalBrief .\step0_brief.md

# 4. Arm zero-polling reply listener FIRST (run as background task)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 arm `
  -Mode remote-ssh -HostAlias <ssh_host> -BusDir ~/work/demo/.codex_bus `
  -MsgId step0 -Port 18923 -TimeoutSec 2400

# 5. Queue the brief into the remote Codex thread
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 send `
  -Mode remote-ssh -HostAlias <ssh_host> -BusDir ~/work/demo/.codex_bus `
  -ThreadId <thread_id> -MsgId step0
```

Equivalent cross-platform Python commands exist via `python3 scripts/conductor.py --help`.

## Running Tests

```bash
python3 -m unittest discover -s scripts -p "test_*.py" -v
```
