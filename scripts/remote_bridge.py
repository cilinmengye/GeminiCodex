#!/usr/bin/env python3
"""Zero-polling event-driven Conductor <-> Codex bridge for Linux/macOS.

Uses OS kernel select() over:
  1) Loopback TCP HTTP POST server (127.0.0.1:<port>/reply)
  2) Linux kernel inotify (IN_MOVED_TO | IN_CLOSE_WRITE) on <bus_dir>/inbox

Zero busy loops, zero sleep polling on Linux, zero third-party dependencies.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
DEFAULT_BUS_DIR = "~/.codex_bus"
DEFAULT_PORT = 18923


def ensure_bus_dirs(bus_dir: Path) -> tuple[Path, Path, Path, Path]:
    tasks_dir = bus_dir / "tasks"
    outbox_dir = bus_dir / "outbox"
    inbox_dir = bus_dir / "inbox"
    listeners_dir = bus_dir / "listeners"
    for d in (bus_dir, tasks_dir, outbox_dir, inbox_dir, listeners_dir):
        d.mkdir(parents=True, exist_ok=True)
    return tasks_dir, outbox_dir, inbox_dir, listeners_dir


def resolve_codex_bin(explicit: str = "") -> str:
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        raise FileNotFoundError(f"Specified --codex-bin is not executable: {explicit}")

    found = shutil.which("codex")
    if found:
        return found

    candidates = [
        Path.home() / ".local/bin/codex",
        Path("/usr/local/bin/codex"),
        Path("/opt/homebrew/bin/codex"),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    nvm_dir = Path.home() / ".nvm/versions/node"
    if nvm_dir.is_dir():
        for p in sorted(nvm_dir.glob("*/bin/codex"), reverse=True):
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)

    raise FileNotFoundError(
        "Could not locate 'codex' CLI binary. Pass --codex-bin or ensure codex is on PATH."
    )


def _safe_msg_id(msg_id: str) -> str:
    if not msg_id or any(ch in msg_id for ch in ("/", "\\", "..", "\x00")):
        raise SystemExit(f"Invalid --msg-id: {msg_id!r}")
    return msg_id


def cmd_send_to_codex(args: argparse.Namespace) -> int:
    _, outbox_dir, _, _ = ensure_bus_dirs(Path(args.bus_dir).expanduser())
    if args.message_file:
        msg = Path(args.message_file).expanduser().read_text(encoding="utf-8")
    elif args.message:
        msg = args.message
    else:
        raise SystemExit("Must pass --message or --message-file")

    msg_id = _safe_msg_id(args.msg_id or time.strftime("%Y%m%d_%H%M%S"))
    out_log = outbox_dir / f"sent_{msg_id}.md"
    out_log.write_text(msg, encoding="utf-8")

    codex_bin = resolve_codex_bin(args.codex_bin)
    cmd = [codex_bin, "queue", "--thread", args.thread, "--message", msg]
    if args.resume:
        cmd.append("--resume")

    print(f"CODEX_BIN={codex_bin}", flush=True)
    print(f"OUTBOX_LOG={out_log}", flush=True)
    proc = subprocess.run(cmd, text=True, capture_output=True)
    if proc.stdout:
        print(proc.stdout.rstrip(), flush=True)
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr, flush=True)
    print(f"QUEUE_EXIT_CODE={proc.returncode}", flush=True)
    return proc.returncode


def _init_inotify(inbox_dir: Path) -> tuple[int | None, int | None]:
    if not sys.platform.startswith("linux"):
        return None, None
    try:
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        libc = ctypes.CDLL(libc_name, use_errno=True)
        fd = libc.inotify_init1(0o0004000 | 0o2000000)  # IN_NONBLOCK | IN_CLOEXEC
        if fd < 0:
            return None, None
        wd = libc.inotify_add_watch(
            fd,
            os.fsencode(str(inbox_dir)),
            ctypes.c_uint32(IN_MOVED_TO | IN_CLOSE_WRITE),
        )
        if wd < 0:
            os.close(fd)
            return None, None
        return fd, wd
    except Exception:
        return None, None


def _read_http_request(conn: socket.socket) -> tuple[str, bytes]:
    conn.settimeout(15.0)
    buf = bytearray()
    while b"\r\n\r\n" not in buf and len(buf) < 65536:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    sep_idx = buf.find(b"\r\n\r\n")
    if sep_idx == -1:
        return "", b""
    header_text = buf[:sep_idx].decode("ascii", errors="replace")
    body = bytearray(buf[sep_idx + 4 :])
    lines = header_text.split("\r\n")
    req_line = lines[0] if lines else ""
    content_length = 0
    for line in lines[1:]:
        if line.lower().startswith("content-length:"):
            try:
                content_length = int(line.split(":", 1)[1].strip())
            except ValueError:
                content_length = 0
    while len(body) < content_length:
        chunk = conn.recv(min(65536, content_length - len(body)))
        if not chunk:
            break
        body.extend(chunk)
    return req_line, bytes(body[:content_length])


def _payload_matches_msg_id(payload: str, expected_msg_id: str) -> tuple[bool, str | None]:
    try:
        parsed = json.loads(payload)
    except Exception:
        return True, None
    if isinstance(parsed, dict) and "msg_id" in parsed and parsed["msg_id"]:
        got = str(parsed["msg_id"])
        return got == expected_msg_id, got
    return True, None


def cmd_wait_reply(args: argparse.Namespace) -> int:
    msg_id = _safe_msg_id(args.msg_id)
    _, _, inbox_dir, listeners_dir = ensure_bus_dirs(Path(args.bus_dir).expanduser())
    target_file = inbox_dir / f"reply_{msg_id}.done.json"
    saved_file = inbox_dir / f"reply_{msg_id}.json"
    port_file = listeners_dir / f"port_{msg_id}.txt"

    if args.clean:
        for stale in (target_file, saved_file):
            if stale.exists():
                stale.unlink()

    if target_file.exists():
        payload = target_file.read_text(encoding="utf-8")
        saved_file.write_text(payload, encoding="utf-8")
        print(f"=== CODEX_REPLY_BEGIN msg_id={msg_id} ===", flush=True)
        print(payload, flush=True)
        print(f"=== CODEX_REPLY_END msg_id={msg_id} ===", flush=True)
        return 0

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen(8)
    bound_port = srv.getsockname()[1]

    inotify_fd, _ = _init_inotify(inbox_dir)
    watch_fds = [srv] + ([inotify_fd] if inotify_fd is not None else [])

    port_file.write_text(str(bound_port), encoding="utf-8")
    print(
        f"READY port={bound_port} msg_id={msg_id} inbox={inbox_dir} inotify={inotify_fd is not None}",
        flush=True,
    )

    deadline = time.monotonic() + args.timeout
    payload: str | None = None
    try:
        if target_file.exists():
            payload = target_file.read_text(encoding="utf-8")
            saved_file.write_text(payload, encoding="utf-8")

        while payload is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(f"TIMEOUT waiting for msg_id={msg_id}", file=sys.stderr, flush=True)
                return 124
            # On Linux (inotify armed), block for full remaining timeout (true zero polling).
            # On non-Linux Unix without inotify, wake every 1s solely to check atomic inbox drop.
            wait_sec = remaining if inotify_fd is not None else min(remaining, 1.0)
            readable, _, _ = select.select(watch_fds, [], [], wait_sec)
            if not readable:
                if inotify_fd is None and target_file.exists():
                    payload = target_file.read_text(encoding="utf-8")
                    saved_file.write_text(payload, encoding="utf-8")
                    break
                continue

            if srv in readable:
                conn, _ = srv.accept()
                with conn:
                    req_line, body = _read_http_request(conn)
                    if req_line.upper().startswith("GET /HEALTH"):
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK"
                        )
                    else:
                        candidate = body.decode("utf-8", errors="replace")
                        matched, got_id = _payload_matches_msg_id(candidate, msg_id)
                        if not matched:
                            err_body = json.dumps(
                                {"ok": False, "error": "msg_id_mismatch", "expected": msg_id, "got": got_id}
                            ).encode("utf-8")
                            resp = (
                                b"HTTP/1.1 409 Conflict\r\n"
                                b"Content-Type: application/json\r\n"
                                + f"Content-Length: {len(err_body)}\r\n".encode("ascii")
                                + b"Connection: close\r\n\r\n"
                                + err_body
                            )
                            conn.sendall(resp)
                            print(
                                f"WARN: ignored HTTP reply for msg_id={got_id} (waiting for {msg_id})",
                                file=sys.stderr,
                                flush=True,
                            )
                        else:
                            conn.sendall(
                                b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{"ok":true}'
                            )
                            payload = candidate
                            saved_file.write_text(payload, encoding="utf-8")
                            break

            if inotify_fd is not None and inotify_fd in readable:
                try:
                    raw = os.read(inotify_fd, 65536)
                except BlockingIOError:
                    raw = b""
                offset = 0
                while offset + 16 <= len(raw):
                    _, _, _, name_len = struct.unpack_from("iIII", raw, offset)
                    offset += 16 + name_len
                if target_file.exists():
                    payload = target_file.read_text(encoding="utf-8")
                    saved_file.write_text(payload, encoding="utf-8")
                    break
    finally:
        srv.close()
        if inotify_fd is not None:
            os.close(inotify_fd)
        try:
            if port_file.exists():
                port_file.unlink()
        except OSError:
            pass

    print(f"=== CODEX_REPLY_BEGIN msg_id={msg_id} ===", flush=True)
    print(payload, flush=True)
    print(f"=== CODEX_REPLY_END msg_id={msg_id} ===", flush=True)
    return 0


def _resolve_reply_port(port_arg: str, listeners_dir: Path, msg_id: str) -> int:
    if str(port_arg).lower() == "auto":
        pf = listeners_dir / f"port_{msg_id}.txt"
        if pf.exists():
            try:
                return int(pf.read_text(encoding="utf-8").strip())
            except ValueError:
                return 0
        return 0
    try:
        return int(port_arg)
    except ValueError as exc:
        raise SystemExit(f"Invalid --port value: {port_arg!r}") from exc


def cmd_reply(args: argparse.Namespace) -> int:
    msg_id = _safe_msg_id(args.msg_id)
    _, _, inbox_dir, listeners_dir = ensure_bus_dirs(Path(args.bus_dir).expanduser())

    report_body = ""
    if args.report_file:
        rp = Path(args.report_file).expanduser()
        if rp.exists():
            report_body = rp.read_text(encoding="utf-8")

    obj: dict[str, Any] = {
        "msg_id": msg_id,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "status": args.status,
        "summary": args.summary,
        "report_file": str(args.report_file or ""),
        "report_body": report_body,
    }
    if args.extra_json:
        try:
            obj["extra"] = json.loads(args.extra_json)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"Invalid --extra-json: {exc}") from exc

    data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    port = _resolve_reply_port(args.port, listeners_dir, msg_id)

    delivered_via = ""
    if port > 0:
        url = f"http://127.0.0.1:{port}/reply"
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(
                url,
                data=data,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with opener.open(req, timeout=5) as resp:
                if resp.status == 200:
                    _ = resp.read()
                    delivered_via = url
        except Exception as exc:
            print(
                f"WARN: HTTP callback to {url} failed ({exc}); falling back to atomic inbox drop.",
                file=sys.stderr,
            )

    if not delivered_via:
        tmp_path = inbox_dir / f"reply_{msg_id}.tmp.{os.getpid()}.{time.time_ns()}"
        final_path = inbox_dir / f"reply_{msg_id}.done.json"
        tmp_path.write_bytes(data)
        os.replace(tmp_path, final_path)
        delivered_via = str(final_path)

    print(f"DELIVERED via={delivered_via} msg_id={msg_id} status={args.status}", flush=True)
    return 0


def cmd_discover_threads(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    index_path = codex_home / "session_index.jsonl"
    records: list[dict[str, Any]] = []

    if index_path.is_file():
        for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("id"):
                records.append(
                    {
                        "id": str(rec.get("id")),
                        "updated_at": str(rec.get("updated_at", "")),
                        "thread_name": str(rec.get("thread_name", "")),
                        "source": "session_index.jsonl",
                    }
                )

    if not records:
        sessions_dir = codex_home / "sessions"
        if sessions_dir.is_dir():
            files = sorted(
                sessions_dir.rglob("rollout-*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[: args.limit]
            for f in files:
                # rollout-YYYY-MM-DDTHH-MM-SS-<uuid>.jsonl
                stem = f.stem
                parts = stem.split("-")
                tid = "-".join(parts[-5:]) if len(parts) >= 5 else stem
                records.append(
                    {
                        "id": tid,
                        "updated_at": time.strftime(
                            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(f.stat().st_mtime)
                        ),
                        "thread_name": str(f.name),
                        "source": "sessions",
                    }
                )

    # Sort newest first and deduplicate by id
    records.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for rec in records:
        if rec["id"] not in seen:
            seen.add(rec["id"])
            unique.append(rec)
    unique = unique[: args.limit]

    if args.json:
        print(json.dumps(unique, ensure_ascii=False, indent=2), flush=True)
    else:
        if not unique:
            print(f"No Codex threads found under {codex_home}", flush=True)
        for rec in unique:
            title = rec["thread_name"].replace("\n", " ")[:90]
            print(f"{rec['id']}  |  {rec['updated_at']}  |  {title}", flush=True)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    bus_dir = Path(args.bus_dir).expanduser()
    tasks_dir, outbox_dir, inbox_dir, listeners_dir = ensure_bus_dirs(bus_dir)
    codex_bin = ""
    codex_ver = ""
    try:
        codex_bin = resolve_codex_bin(args.codex_bin)
        ver_proc = subprocess.run([codex_bin, "--version"], text=True, capture_output=True)
        codex_ver = (ver_proc.stdout or ver_proc.stderr).strip()
    except Exception as exc:
        codex_ver = f"unavailable ({exc})"

    info = {
        "bus_dir": str(bus_dir),
        "codex_bin": codex_bin,
        "codex_version": codex_ver,
        "tasks": sorted(p.name for p in tasks_dir.glob("*")),
        "outbox": sorted(p.name for p in outbox_dir.glob("*")),
        "inbox": sorted(p.name for p in inbox_dir.glob("*")),
        "active_listeners": {
            p.stem.removeprefix("port_"): p.read_text(encoding="utf-8").strip()
            for p in sorted(listeners_dir.glob("port_*.txt"))
        },
    }
    print(json.dumps(info, ensure_ascii=False, indent=2), flush=True)
    return 0


def cmd_selftest(_args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="codex_bridge_selftest_") as tmp:
        bus_dir = Path(tmp)
        _, _, inbox_dir, listeners_dir = ensure_bus_dirs(bus_dir)

        # 1) Loopback HTTP + auto port discovery + msg_id mismatch protection
        rc_http: list[int] = []

        def run_wait_http() -> None:
            ns = argparse.Namespace(
                msg_id="st_http",
                port=0,
                timeout=10,
                bus_dir=str(bus_dir),
                clean=True,
            )
            rc_http.append(cmd_wait_reply(ns))

        t1 = threading.Thread(target=run_wait_http, daemon=True)
        t1.start()
        port_file = listeners_dir / "port_st_http.txt"
        deadline = time.monotonic() + 5.0
        while not port_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not port_file.exists():
            print("SELFTEST FAIL: listener did not publish ephemeral port", file=sys.stderr)
            return 1
        bound_port = int(port_file.read_text(encoding="utf-8").strip())

        # Send mismatched msg_id first -> must NOT unblock st_http, must fall back to inbox drop
        cmd_reply(
            argparse.Namespace(
                msg_id="st_other",
                port=str(bound_port),
                status="done",
                summary="other-round",
                report_file="",
                extra_json="",
                bus_dir=str(bus_dir),
            )
        )
        if not (inbox_dir / "reply_st_other.done.json").exists():
            print("SELFTEST FAIL: mismatched msg_id did not fall back to inbox", file=sys.stderr)
            return 1

        # Send matching msg_id via --port auto
        cmd_reply(
            argparse.Namespace(
                msg_id="st_http",
                port="auto",
                status="done",
                summary="http-ok",
                report_file="",
                extra_json="",
                bus_dir=str(bus_dir),
            )
        )
        t1.join(timeout=5.0)
        if rc_http != [0]:
            print(f"SELFTEST FAIL: HTTP wait-reply rc={rc_http}", file=sys.stderr)
            return 1

        # 2) Atomic inbox drop fallback (port=0 forces inbox drop; Linux wakes via inotify)
        rc_fs: list[int] = []

        def run_wait_fs() -> None:
            ns = argparse.Namespace(
                msg_id="st_fs",
                port=0,
                timeout=10,
                bus_dir=str(bus_dir),
                clean=True,
            )
            rc_fs.append(cmd_wait_reply(ns))

        t2 = threading.Thread(target=run_wait_fs, daemon=True)
        t2.start()
        pf2 = listeners_dir / "port_st_fs.txt"
        deadline = time.monotonic() + 5.0
        while not pf2.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        cmd_reply(
            argparse.Namespace(
                msg_id="st_fs",
                port="0",
                status="done",
                summary="fs-ok",
                report_file="",
                extra_json="",
                bus_dir=str(bus_dir),
            )
        )
        t2.join(timeout=5.0)
        if rc_fs != [0]:
            print(f"SELFTEST FAIL: atomic inbox wait-reply rc={rc_fs}", file=sys.stderr)
            return 1

    print("SELFTEST_OK http=pass mismatch_guard=pass atomic_inbox=pass", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Zero-polling event-driven Conductor <-> Codex bridge (Linux/macOS)"
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_send = sub.add_parser("send-to-codex", help="Queue a brief into a Codex thread")
    p_send.add_argument("--thread", required=True, help="Target Codex thread UUID")
    p_send.add_argument("--msg-id", default="", help="Round/message identifier")
    p_send.add_argument("--message", default="", help="Inline brief text")
    p_send.add_argument("--message-file", default="", help="Path to UTF-8 brief Markdown file")
    p_send.add_argument("--resume", action="store_true", default=True)
    p_send.add_argument("--no-resume", action="store_false", dest="resume")
    p_send.add_argument("--codex-bin", default="", help="Explicit path to codex executable")
    p_send.add_argument("--bus-dir", default=DEFAULT_BUS_DIR)

    p_wait = sub.add_parser("wait-reply", help="Block with zero polling until Codex replies")
    p_wait.add_argument("--msg-id", required=True, help="Expected round/message identifier")
    p_wait.add_argument("--port", type=int, default=DEFAULT_PORT, help="Loopback TCP port (0 for ephemeral)")
    p_wait.add_argument("--timeout", type=int, default=2400, help="Timeout in seconds")
    p_wait.add_argument("--clean", action="store_true", help="Remove stale reply files for msg-id before arming")
    p_wait.add_argument("--bus-dir", default=DEFAULT_BUS_DIR)

    p_reply = sub.add_parser("reply", help="Push structured reply from Worker back to Conductor")
    p_reply.add_argument("--msg-id", required=True, help="Round/message identifier")
    p_reply.add_argument("--port", default=str(DEFAULT_PORT), help="Loopback port int, 'auto', or '0' for inbox drop")
    p_reply.add_argument("--status", default="done", choices=["done", "blocked", "partial", "error"])
    p_reply.add_argument("--summary", default="", help="Concise round summary")
    p_reply.add_argument("--report-file", default="", help="Optional Markdown report path to inline")
    p_reply.add_argument("--extra-json", default="", help="Optional JSON object string for extra metadata")
    p_reply.add_argument("--bus-dir", default=DEFAULT_BUS_DIR)

    p_disc = sub.add_parser("discover-threads", help="List recent Codex threads on this host")
    p_disc.add_argument("--codex-home", default="~/.codex")
    p_disc.add_argument("--limit", type=int, default=15)
    p_disc.add_argument("--json", action="store_true")

    p_stat = sub.add_parser("status", help="Inspect bus directory state and codex CLI availability")
    p_stat.add_argument("--bus-dir", default=DEFAULT_BUS_DIR)
    p_stat.add_argument("--codex-bin", default="")

    sub.add_parser("selftest", help="Run loopback HTTP + mismatch guard + atomic inbox self-test")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "send-to-codex": cmd_send_to_codex,
        "wait-reply": cmd_wait_reply,
        "reply": cmd_reply,
        "discover-threads": cmd_discover_threads,
        "status": cmd_status,
        "selftest": cmd_selftest,
    }
    return handlers[args.action](args)


if __name__ == "__main__":
    raise SystemExit(main())
