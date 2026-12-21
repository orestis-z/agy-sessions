"""CLI & real-PTY TUI smoke tests for agy-sessions."""

import io
import json
import os
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agy_sessions.cli import main, parse_args
from tests.test_store import _build_fixture_store


class TestCLIAndPTY(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = _build_fixture_store(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_args_flags(self):
        opts = parse_args(["-arvv", "--sort", "steps", "--limit", "5", "--max-len", "60", "--grep", "stripe", "auth"])
        self.assertTrue(opts["show_all"])
        self.assertTrue(opts["recursive"])
        self.assertEqual(opts["verbosity"], 2)
        self.assertTrue(opts["plain"])
        self.assertEqual(opts["sort_by"], "steps")
        self.assertEqual(opts["limit"], 5)
        self.assertEqual(opts["max_len"], 60)
        self.assertEqual(opts["grep_words"], ["stripe", "auth"])

    def test_cli_json_and_plain_and_prefix_lookup(self):
        env = {"AGY_BASE_DIR": str(self.paths["gdir"]), "XDG_CACHE_HOME": str(Path(self.tmp.name) / "cache")}
        with mock.patch.dict(os.environ, env):
            # JSON output scoped to ws_app
            buf = io.StringIO()
            with redirect_stdout(buf):
                main([str(self.paths["ws_app"]), "--json"])
            data = json.loads(buf.getvalue())
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["title"], "Stripe Webhook Fix")

            # Plain table on ws_other hydrates untitled session from transcript
            buf = io.StringIO()
            with redirect_stdout(buf):
                main([str(self.paths["ws_other"]), "--plain", "--no-color"])
            self.assertIn("Untitled session first prompt fallback", buf.getvalue())

            # Short 8-char UUID prefix renders transcript in plain mode
            buf = io.StringIO()
            with redirect_stdout(buf):
                with self.assertRaises(SystemExit) as cm:
                    main(["11111111", "--plain", "--no-color"])
            self.assertEqual(cm.exception.code, 0)
            out = buf.getvalue()
            self.assertIn("USER #1", out)
            self.assertIn("Added idempotency key persistence", out)

    def test_moved_or_deleted_folder_still_lists_sessions(self):
        env = {"AGY_BASE_DIR": str(self.paths["gdir"]), "XDG_CACHE_HOME": str(Path(self.tmp.name) / "cache")}
        # Remove ws_other from disk to simulate a moved/deleted folder
        ws_other = self.paths["ws_other"]
        ws_other.rmdir()
        self.assertFalse(ws_other.exists())

        with mock.patch.dict(os.environ, env):
            buf = io.StringIO()
            with redirect_stdout(buf):
                main([str(ws_other), "--plain", "--no-color"])
            out = buf.getvalue()
            self.assertIn("(moved/missing)", out)
            self.assertIn("Untitled session first prompt fallback", out)

    def test_tui_pty_smoke(self):
        """Launch the real curses TUI inside a PTY, navigate, open transcript, and quit cleanly."""
        repo_root = str(Path(__file__).resolve().parent.parent)
        master_fd, slave_fd = pty.openpty()
        env = os.environ.copy()
        env["AGY_BASE_DIR"] = str(self.paths["gdir"])
        env["XDG_CACHE_HOME"] = str(Path(self.tmp.name) / "cache")
        env["TERM"] = "xterm-256color"
        env["COLUMNS"] = "120"
        env["LINES"] = "32"
        env["PYTHONPATH"] = repo_root

        proc = subprocess.Popen(
            [sys.executable, "-m", "agy_sessions", str(self.paths["ws_app"])],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)

        captured = bytearray()

        def drain(wait_s: float) -> None:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                r, _, _ = select.select([master_fd], [], [], 0.05)
                if r:
                    try:
                        chunk = os.read(master_fd, 4096)
                        if not chunk:
                            break
                        captured.extend(chunk)
                    except OSError:
                        break

        try:
            drain(0.35)
            # Cycle scope w -> sort s (now 33333333 first, 11111111 second) -> subagents i/i
            # -> help ? -> dismiss -> filter / + Esc -> move j to 11111111 (has plan.md)
            # -> artifacts f -> Esc -> transcript v -> thoughts t -> tools o -> expand e -> Esc -> quit q
            for key in (
                b"w",
                b"s",
                b"i",
                b"i",
                b"?",
                b" ",
                b"/",
                b"stripe",
                b"\x1b",
                b"j",
                b"f",
                b"\x1b",
                b"v",
                b"t",
                b"o",
                b"e",
                b"\x1b",
                b"q",
            ):
                os.write(master_fd, key)
                drain(0.08)
            proc.wait(timeout=5)
        finally:
            os.close(master_fd)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

        self.assertEqual(proc.returncode, 0)
        text = captured.decode("utf-8", errors="ignore")
        self.assertIn("agy-sessions", text)
        self.assertIn("Stripe Webhook Fix", text)
        self.assertIn("Keyboard Shortcuts", text)
        self.assertIn("plan.md", text)


if __name__ == "__main__":
    unittest.main()
