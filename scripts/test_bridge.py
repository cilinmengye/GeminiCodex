#!/usr/bin/env python3
"""Automated regression tests for remote_bridge.py and conductor.py."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
REMOTE_BRIDGE = SCRIPTS_DIR / "remote_bridge.py"
CONDUCTOR = SCRIPTS_DIR / "conductor.py"


def _run_py(script: Path, args: list[str], timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _extract_reply_json(stdout: str, msg_id: str) -> dict:
    begin = f"=== CODEX_REPLY_BEGIN msg_id={msg_id} ==="
    end = f"=== CODEX_REPLY_END msg_id={msg_id} ==="
    s = stdout.index(begin) + len(begin)
    e = stdout.index(end, s)
    return json.loads(stdout[s:e].strip())


class TestRemoteBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_gemini_codex_")
        self.tmp = Path(self._tmp.name)
        self.bus = self.tmp / ".codex_bus"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _wait_for_port_file(self, msg_id: str, timeout: float = 5.0) -> int:
        pf = self.bus / "listeners" / f"port_{msg_id}.txt"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pf.is_file():
                txt = pf.read_text(encoding="utf-8").strip()
                if txt.isdigit():
                    return int(txt)
            time.sleep(0.02)
        self.fail(f"Port file not created for {msg_id}")

    def test_selftest_subcommand(self) -> None:
        proc = _run_py(REMOTE_BRIDGE, ["selftest"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("SELFTEST_OK", proc.stdout)

    def test_http_health_mismatch_and_auto_reply(self) -> None:
        report = self.tmp / "round1_report.md"
        report.write_text("# Round 1\nAll checks passed.\n", encoding="utf-8")

        wait_proc = subprocess.Popen(
            [
                sys.executable,
                str(REMOTE_BRIDGE),
                "wait-reply",
                "--msg-id",
                "round1",
                "--port",
                "0",
                "--timeout",
                "15",
                "--bus-dir",
                str(self.bus),
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            port = self._wait_for_port_file("round1")

            # Health endpoint should respond OK without unblocking wait-reply
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/health", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"OK")

            # Wrong msg_id must get HTTP 409 -> fall back to atomic inbox file
            wrong = _run_py(
                REMOTE_BRIDGE,
                [
                    "reply",
                    "--msg-id",
                    "other_round",
                    "--port",
                    str(port),
                    "--status",
                    "done",
                    "--summary",
                    "wrong-target",
                    "--bus-dir",
                    str(self.bus),
                ],
            )
            self.assertEqual(wrong.returncode, 0, wrong.stderr)
            self.assertTrue((self.bus / "inbox" / "reply_other_round.done.json").is_file())
            self.assertIsNone(wait_proc.poll(), "Mismatched msg_id prematurely woke listener")

            # Matching msg_id via --port auto with extra JSON and report file
            ok = _run_py(
                REMOTE_BRIDGE,
                [
                    "reply",
                    "--msg-id",
                    "round1",
                    "--port",
                    "auto",
                    "--status",
                    "done",
                    "--summary",
                    "round1-ok",
                    "--report-file",
                    str(report),
                    "--extra-json",
                    '{"tests_passed": 12}',
                    "--bus-dir",
                    str(self.bus),
                ],
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn(f"http://127.0.0.1:{port}/reply", ok.stdout)

            stdout, stderr = wait_proc.communicate(timeout=10)
            self.assertEqual(wait_proc.returncode, 0, stderr)
            payload = _extract_reply_json(stdout, "round1")
            self.assertEqual(payload["status"], "done")
            self.assertEqual(payload["summary"], "round1-ok")
            self.assertIn("All checks passed.", payload["report_body"])
            self.assertEqual(payload["extra"]["tests_passed"], 12)
            # Listener port file must be cleaned up after exit
            self.assertFalse((self.bus / "listeners" / "port_round1.txt").exists())
        finally:
            if wait_proc.poll() is None:
                wait_proc.kill()
                wait_proc.wait()

    def test_atomic_inbox_fallback_and_clean_flag(self) -> None:
        # Deliver before listener starts (simulates SSH drop recovery)
        pre = _run_py(
            REMOTE_BRIDGE,
            [
                "reply",
                "--msg-id",
                "recover1",
                "--port",
                "0",
                "--status",
                "blocked",
                "--summary",
                "gpu-busy",
                "--bus-dir",
                str(self.bus),
            ],
        )
        self.assertEqual(pre.returncode, 0, pre.stderr)

        # wait-reply should consume pre-existing .done.json immediately
        got = _run_py(
            REMOTE_BRIDGE,
            [
                "wait-reply",
                "--msg-id",
                "recover1",
                "--port",
                "0",
                "--timeout",
                "5",
                "--bus-dir",
                str(self.bus),
            ],
        )
        self.assertEqual(got.returncode, 0, got.stderr)
        payload = _extract_reply_json(got.stdout, "recover1")
        self.assertEqual(payload["status"], "blocked")
        self.assertEqual(payload["summary"], "gpu-busy")

        # --clean must ignore the old file and time out with exit code 124
        timed_out = _run_py(
            REMOTE_BRIDGE,
            [
                "wait-reply",
                "--msg-id",
                "recover1",
                "--port",
                "0",
                "--timeout",
                "1",
                "--clean",
                "--bus-dir",
                str(self.bus),
            ],
            timeout=10.0,
        )
        self.assertEqual(timed_out.returncode, 124)

    def test_send_to_codex_and_conductor_local_unix(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX mock executable test runs on Unix")

        # Create a deterministic fake `codex` binary that logs its argv
        argv_log = self.tmp / "fake_codex_argv.json"
        fake_codex = self.tmp / "fake_codex"
        fake_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"open({str(argv_log)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n"
            "print('QUEUED_OK')\n",
            encoding="utf-8",
        )
        fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

        brief = self.tmp / "brief.md"
        brief.write_text("# Brief\nRun step0 only.\n", encoding="utf-8")

        # Deploy, stage, send via conductor.py in local-unix mode
        dep = _run_py(CONDUCTOR, ["deploy", "--mode", "local-unix", "--bus-dir", str(self.bus)])
        self.assertEqual(dep.returncode, 0, dep.stderr)

        stg = _run_py(
            CONDUCTOR,
            [
                "stage",
                "--mode",
                "local-unix",
                "--bus-dir",
                str(self.bus),
                "--msg-id",
                "step0",
                "--local-brief",
                str(brief),
            ],
        )
        self.assertEqual(stg.returncode, 0, stg.stderr)

        snd = _run_py(
            CONDUCTOR,
            [
                "send",
                "--mode",
                "local-unix",
                "--bus-dir",
                str(self.bus),
                "--thread",
                "11111111-2222-3333-4444-555555555555",
                "--msg-id",
                "step0",
                "--codex-bin",
                str(fake_codex),
            ],
        )
        self.assertEqual(snd.returncode, 0, snd.stderr)
        self.assertIn("QUEUE_EXIT_CODE=0", snd.stdout)

        recorded = json.loads(argv_log.read_text(encoding="utf-8"))
        self.assertEqual(recorded[0], "queue")
        self.assertIn("--thread", recorded)
        self.assertIn("11111111-2222-3333-4444-555555555555", recorded)
        self.assertIn("--resume", recorded)
        self.assertIn("Run step0 only.", recorded[recorded.index("--message") + 1])
        self.assertTrue((self.bus / "outbox" / "sent_step0.md").is_file())

    def test_discover_threads(self) -> None:
        fake_home = self.tmp / "fake_codex_home"
        fake_home.mkdir()
        (fake_home / "session_index.jsonl").write_text(
            json.dumps({"id": "tid-old", "updated_at": "2026-12-01T00:00:00Z", "thread_name": "Old"})
            + "\n"
            + json.dumps({"id": "tid-new", "updated_at": "2026-12-03T10:00:00Z", "thread_name": "New"})
            + "\n",
            encoding="utf-8",
        )
        proc = _run_py(
            REMOTE_BRIDGE,
            ["discover-threads", "--codex-home", str(fake_home), "--json"],
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        items = json.loads(proc.stdout)
        self.assertEqual([x["id"] for x in items], ["tid-new", "tid-old"])


if __name__ == "__main__":
    unittest.main()
