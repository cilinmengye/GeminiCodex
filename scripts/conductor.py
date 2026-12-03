#!/usr/bin/env python3
"""Cross-platform Conductor CLI for the Gemini + Codex collaboration workflow.

Supports `remote-ssh` (Linux worker over SSH/SCP) and `local-unix` (local
Linux/macOS worker) using stdlib only, with safe SSH flags, CRLF->LF cleanup,
and zero-polling listener arming.
"""
from __future__ import annotations

import argparse
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REMOTE_BRIDGE = SCRIPT_DIR / "remote_bridge.py"
SSH_BASE = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ConnectTimeout=10",
]
SSH_KEEPALIVE = [
    "-o",
    "ServerAliveInterval=30",
    "-o",
    "ServerAliveCountMax=6",
]


def _safe_msg_id(msg_id: str) -> str:
    if not msg_id or any(ch in msg_id for ch in ("/", "\\", "..", "\x00")):
        raise SystemExit(f"Invalid or missing --msg-id: {msg_id!r}")
    return msg_id


def _expand_remote_tilde(remote_path: str) -> str:
    if remote_path == "~":
        return "$HOME"
    if remote_path.startswith("~/"):
        return "$HOME/" + remote_path[2:]
    return remote_path


def _run_remote_bash(host: str, script: str, keepalive: bool = False) -> int:
    cmd = ["ssh", *SSH_BASE, *(SSH_KEEPALIVE if keepalive else []), host, "bash -s"]
    normalized = script.replace("\r\n", "\n").replace("\r", "")
    proc = subprocess.run(cmd, input=normalized, text=True)
    return proc.returncode


def _copy_to_remote_lf(host: str, local_path: Path, remote_path: str) -> None:
    if not local_path.is_file():
        raise SystemExit(f"Local file not found: {local_path}")
    scp_cmd = ["scp", *SSH_BASE, "--", str(local_path), f"{host}:{remote_path}"]
    proc = subprocess.run(scp_cmd)
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)
    rpath = _expand_remote_tilde(remote_path)
    rc = _run_remote_bash(host, f'sed -i \'s/\\r$//\' "{rpath}"\n')
    if rc != 0:
        raise SystemExit(rc)


def _run_local_bridge(bridge_args: list[str]) -> int:
    cmd = [sys.executable, str(REMOTE_BRIDGE), *bridge_args]
    return subprocess.run(cmd).returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Conductor CLI for event-driven Gemini <-> Codex collaboration"
    )
    parser.add_argument(
        "action",
        choices=["check", "discover", "deploy", "stage", "arm", "send", "status", "selftest"],
    )
    parser.add_argument("--mode", choices=["remote-ssh", "local-unix"], default="remote-ssh")
    parser.add_argument("--host", default="", help="SSH host alias (required for remote-ssh)")
    parser.add_argument("--bus-dir", default="", help="Bus directory (default: ~/.codex_bus)")
    parser.add_argument("--thread", default="", help="Target Codex thread UUID")
    parser.add_argument("--msg-id", default="", help="Round/message identifier")
    parser.add_argument("--local-brief", default="", help="Local brief file path for stage/send")
    parser.add_argument("--port", default="18923", help="Loopback TCP port (int, 'auto', or '0')")
    parser.add_argument("--timeout", type=int, default=2400, help="Wait timeout in seconds")
    parser.add_argument("--limit", type=int, default=15, help="Max threads listed by discover")
    parser.add_argument("--codex-bin", default="", help="Explicit path to codex executable")
    parser.add_argument("--clean", action="store_true", help="Remove stale reply before arming")
    parser.add_argument("--no-resume", action="store_true", help="Omit --resume on codex queue")
    parser.add_argument("--json", action="store_true", help="JSON output for discover")
    args = parser.parse_args(argv)

    bus_dir = args.bus_dir or "~/.codex_bus"

    if args.mode == "local-unix":
        bus_path = Path(bus_dir).expanduser()
        if args.action == "check":
            extra = ["--codex-bin", args.codex_bin] if args.codex_bin else []
            rc = _run_local_bridge(["status", "--bus-dir", str(bus_path), *extra])
            if args.thread:
                sessions = Path.home() / ".codex" / "sessions"
                found = bool(list(sessions.rglob(f"*{args.thread}*"))) if sessions.is_dir() else False
                print(f"THREAD_FOUND={found}", flush=True)
            return rc
        if args.action == "discover":
            extra = ["--json"] if args.json else []
            return _run_local_bridge(["discover-threads", "--limit", str(args.limit), *extra])
        if args.action == "deploy":
            for sub in ("tasks", "inbox", "outbox", "listeners"):
                (bus_path / sub).mkdir(parents=True, exist_ok=True)
            shutil.copy2(REMOTE_BRIDGE, bus_path / "remote_bridge.py")
            return _run_local_bridge(["selftest"])
        if args.action == "stage":
            msg_id = _safe_msg_id(args.msg_id)
            if not args.local_brief:
                raise SystemExit("--local-brief is required for stage")
            src = Path(args.local_brief).expanduser()
            if not src.is_file():
                raise SystemExit(f"Brief file not found: {src}")
            tasks_dir = bus_path / "tasks"
            tasks_dir.mkdir(parents=True, exist_ok=True)
            dst = tasks_dir / f"{msg_id}_brief.md"
            shutil.copy2(src, dst)
            print(f"STAGED={dst}", flush=True)
            return 0
        if args.action == "arm":
            msg_id = _safe_msg_id(args.msg_id)
            extra = ["--clean"] if args.clean else []
            return _run_local_bridge(
                [
                    "wait-reply",
                    "--msg-id",
                    msg_id,
                    "--port",
                    str(args.port),
                    "--timeout",
                    str(args.timeout),
                    "--bus-dir",
                    str(bus_path),
                    *extra,
                ]
            )
        if args.action == "send":
            msg_id = _safe_msg_id(args.msg_id)
            if not args.thread:
                raise SystemExit("--thread is required for send")
            tasks_dir = bus_path / "tasks"
            brief_path = tasks_dir / f"{msg_id}_brief.md"
            if args.local_brief:
                tasks_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(args.local_brief).expanduser(), brief_path)
            if not brief_path.is_file():
                raise SystemExit(f"Staged brief not found: {brief_path}")
            cmd = [
                "send-to-codex",
                "--thread",
                args.thread,
                "--msg-id",
                msg_id,
                "--message-file",
                str(brief_path),
                "--bus-dir",
                str(bus_path),
            ]
            if args.no_resume:
                cmd.append("--no-resume")
            if args.codex_bin:
                cmd.extend(["--codex-bin", args.codex_bin])
            return _run_local_bridge(cmd)
        if args.action == "status":
            extra = ["--codex-bin", args.codex_bin] if args.codex_bin else []
            return _run_local_bridge(["status", "--bus-dir", str(bus_path), *extra])
        if args.action == "selftest":
            return _run_local_bridge(["selftest"])
        return 2

    # --- remote-ssh mode ---
    if not args.host:
        raise SystemExit("--host is required in remote-ssh mode")
    rbus = _expand_remote_tilde(bus_dir)
    rbridge = f"{rbus}/remote_bridge.py"

    if args.action == "check":
        tcheck = ""
        if args.thread:
            qt = shlex.quote(f"*{args.thread}*")
            tcheck = f"echo '=== THREAD ==='\nfind ~/.codex -maxdepth 5 -name {qt} 2>/dev/null | head -n 5 || true\n"
        script = (
            "set -e\n"
            'echo "HOST=$(hostname)"\n'
            'echo "PYTHON3=$(which python3 || true)"\n'
            "python3 --version || true\n"
            "bash -lc 'echo \"CODEX_BIN=$(which codex || true)\"; codex --version 2>&1 || true'\n"
            f'echo "BRIDGE_EXISTS=$(test -f "{rbridge}" && echo yes || echo no)"\n'
            f"{tcheck}"
        )
        return _run_remote_bash(args.host, script)

    if args.action == "discover":
        jflag = "--json" if args.json else ""
        script = (
            "set -e\n"
            f'if [ -f "{rbridge}" ]; then\n'
            f'  python3 "{rbridge}" discover-threads --limit {args.limit} {jflag}\n'
            "else\n"
            "  python3 - <<'PY'\n"
            "import json, pathlib\n"
            "idx = pathlib.Path.home() / '.codex' / 'session_index.jsonl'\n"
            "recs = []\n"
            "if idx.is_file():\n"
            "    for line in idx.read_text(encoding='utf-8', errors='replace').splitlines():\n"
            "        if not line.strip(): continue\n"
            "        try:\n"
            "            r = json.loads(line)\n"
            "            if r.get('id'): recs.append({'id': r['id'], 'updated_at': r.get('updated_at',''), 'thread_name': r.get('thread_name','')})\n"
            "        except Exception: pass\n"
            "recs.sort(key=lambda x: x['updated_at'], reverse=True)\n"
            "seen, out = set(), []\n"
            "for r in recs:\n"
            "    if r['id'] not in seen:\n"
            "        seen.add(r['id']); out.append(r)\n"
            f"out = out[:{args.limit}]\n"
            f"if {bool(args.json)!r}:\n"
            "    print(json.dumps(out, ensure_ascii=False, indent=2))\n"
            "else:\n"
            "    for r in out:\n"
            "        t = r['thread_name'].replace('\\n', ' ')[:90]\n"
            "        print(f\"{r['id']}  |  {r['updated_at']}  |  {t}\")\n"
            "PY\n"
            "fi\n"
        )
        return _run_remote_bash(args.host, script)

    if args.action == "deploy":
        rc = _run_remote_bash(
            args.host,
            f'mkdir -p "{rbus}/tasks" "{rbus}/inbox" "{rbus}/outbox" "{rbus}/listeners"\n',
        )
        if rc != 0:
            return rc
        _copy_to_remote_lf(args.host, REMOTE_BRIDGE, f"{bus_dir}/remote_bridge.py")
        return _run_remote_bash(
            args.host, f'set -e\nchmod +x "{rbridge}"\npython3 "{rbridge}" selftest\n'
        )

    if args.action == "stage":
        msg_id = _safe_msg_id(args.msg_id)
        if not args.local_brief:
            raise SystemExit("--local-brief is required for stage")
        rc = _run_remote_bash(args.host, f'mkdir -p "{rbus}/tasks"\n')
        if rc != 0:
            return rc
        _copy_to_remote_lf(
            args.host, Path(args.local_brief).expanduser(), f"{bus_dir}/tasks/{msg_id}_brief.md"
        )
        print(f"STAGED={args.host}:{bus_dir}/tasks/{msg_id}_brief.md", flush=True)
        return 0

    if args.action == "arm":
        msg_id = _safe_msg_id(args.msg_id)
        cflag = "--clean" if args.clean else ""
        remote_cmd = (
            f'python3 "{rbridge}" wait-reply '
            f"--msg-id {shlex.quote(msg_id)} "
            f"--port {shlex.quote(str(args.port))} "
            f"--timeout {args.timeout} "
            f'--bus-dir "{rbus}" {cflag}'
        )
        return subprocess.run(["ssh", *SSH_BASE, *SSH_KEEPALIVE, args.host, remote_cmd]).returncode

    if args.action == "send":
        msg_id = _safe_msg_id(args.msg_id)
        if not args.thread:
            raise SystemExit("--thread is required for send")
        if args.local_brief:
            rc = _run_remote_bash(args.host, f'mkdir -p "{rbus}/tasks"\n')
            if rc != 0:
                return rc
            _copy_to_remote_lf(
                args.host, Path(args.local_brief).expanduser(), f"{bus_dir}/tasks/{msg_id}_brief.md"
            )
        rflag = "--no-resume" if args.no_resume else "--resume"
        cflag = f"--codex-bin {shlex.quote(args.codex_bin)}" if args.codex_bin else ""
        inner = (
            f'python3 "{rbridge}" send-to-codex '
            f"--thread {shlex.quote(args.thread)} "
            f"--msg-id {shlex.quote(msg_id)} "
            f'--message-file "{rbus}/tasks/{msg_id}_brief.md" '
            f'--bus-dir "{rbus}" {rflag} {cflag}'
        )
        return _run_remote_bash(args.host, f"set -e\nbash -lc {shlex.quote(inner)}\n")

    if args.action == "status":
        cflag = f"--codex-bin {shlex.quote(args.codex_bin)}" if args.codex_bin else ""
        inner = f'python3 "{rbridge}" status --bus-dir "{rbus}" {cflag}'
        return _run_remote_bash(args.host, f"bash -lc {shlex.quote(inner)}\n")

    if args.action == "selftest":
        return _run_remote_bash(args.host, f'python3 "{rbridge}" selftest\n')

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
