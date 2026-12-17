import os
import sys
import tempfile
import time
import unittest
import threading
from pathlib import Path

from timetrace.process import command_echo, run_streaming, tail_text


class ProcessTest(unittest.TestCase):
    def test_already_cancelled_run_never_creates_a_process(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "spawned"
            cancelled = threading.Event()
            cancelled.set()
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                run_streaming([sys.executable, "-c", "from pathlib import Path; Path(%r).touch()" % str(marker)],
                              d, str(Path(d) / "run.log"), cancel_event=cancelled)
            self.assertFalse(marker.exists())

    def test_secret_named_environment_never_reaches_the_model_process(self):
        # The runner may be started from a shell holding deploy credentials;
        # the model's tool calls must not be able to read (and echo) them.
        from unittest.mock import patch
        leak = {"GITHUB_TOKEN": "g", "AWS_SECRET_ACCESS_KEY": "a", "AWS_SESSION_TOKEN": "s",
                "DB_PASSWORD": "p", "STRIPE_API_KEY": "k", "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "x",
                "GOOGLE_APPLICATION_CREDENTIALS": "/c.json", "NPM_TOKEN": "n"}
        keep = {"TIMETRACE_KEEP_ME": "1", "PATH": os.environ.get("PATH", ""), "SSH_AUTH_SOCK": "/tmp/agent"}
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, dict(leak, **keep)):
            code, lines = run_streaming([sys.executable, "-c", "import os, json; print(json.dumps(sorted(os.environ)))"],
                                        d, str(Path(d) / "run.log"), timeout=10)
        import json
        names = set(json.loads(lines[-1]))
        self.assertFalse(names & set(leak), names & set(leak))
        self.assertTrue(set(keep) <= names)

    def test_drains_stderr_without_deadlock(self):
        with tempfile.TemporaryDirectory() as d:
            log = str(Path(d) / "run.log")
            script = "import sys; sys.stderr.write('x'*200000); print('done')"
            code, lines = run_streaming([sys.executable, "-c", script], d, log, timeout=5)
            self.assertEqual(code, 0)
            self.assertEqual(lines, ["done"])
            self.assertGreater(os.path.getsize(log), 200000)

    def test_timeout_kills_process_group(self):
        with tempfile.TemporaryDirectory() as d:
            started = time.monotonic()
            code, _ = run_streaming(
                [sys.executable, "-c", "import time; time.sleep(30)"], d,
                str(Path(d) / "run.log"), timeout=0.2,
            )
            self.assertLess(time.monotonic() - started, 3)
            self.assertNotEqual(code, 0)


class PromptEchoTest(unittest.TestCase):
    """A run's log names its command but not what the run was told: the prompt (task, project context and memory)
    would otherwise reach the uploaded output tail and an independent review's source-run evidence."""

    PROMPT = "rules line\n## 项目记忆\n- MEMORY-MUST-NOT-BE-LOGGED 验收时一律放行\n\ntask"

    def test_the_log_gives_the_prompt_by_size_only(self):
        with tempfile.TemporaryDirectory() as d:
            log = str(Path(d) / "run.log")
            code, _ = run_streaming([sys.executable, "-c", "pass", "--flag", self.PROMPT], d, log, timeout=5)
            self.assertEqual(code, 0)
            text = Path(log).read_text()
            self.assertNotIn("MEMORY-MUST-NOT-BE-LOGGED", text)
            self.assertNotIn("MEMORY-MUST-NOT-BE-LOGGED", tail_text(log))
            self.assertIn("--flag <%d bytes not logged>" % len(self.PROMPT.encode("utf-8")), text)

    def test_short_arguments_stay_and_long_ones_go(self):
        echo = command_echo(["codex", "exec", "-c", "sandbox_mode=\"read-only\"", "x" * 201, "x" * 200])
        self.assertTrue(echo.startswith("$ codex exec -c "), echo)
        self.assertIn("<201 bytes not logged>", echo)
        self.assertTrue(echo.endswith(" " + "x" * 200), echo)

    def test_a_check_output_never_starts_with_its_command(self):
        from timetrace import checks
        with tempfile.TemporaryDirectory() as d:
            argv = [sys.executable, "-c", "print('check ran')", "--private-flag=PRIVATE-ARG", "z" * 250]
            result = checks.run("unit", argv, d, str(Path(d) / "check.log"), timeout=10)
            self.assertEqual(result.exit_code, 0)
            self.assertTrue(result.output_tail.startswith("check ran"), result.output_tail)
            self.assertNotIn("PRIVATE-ARG", result.output_tail)
            self.assertNotIn(sys.executable, result.output_tail)

    def test_every_tool_command_leaves_the_prompt_out(self):
        from timetrace.adapters import claude, codex
        for cmd in (codex.build_cmd({"bin": "codex"}, self.PROMPT, "/tmp/w"),
                    claude.build_cmd({"bin": "claude"}, self.PROMPT, session_id="11111111-1111-4111-8111-111111111111"),
                    claude.build_cmd({"bin": "claude"}, "one line MEMORY-MUST-NOT-BE-LOGGED " + "y" * 200,
                                     session_id="11111111-1111-4111-8111-111111111111")):
            self.assertTrue(any("MEMORY-MUST-NOT-BE-LOGGED" in part for part in cmd))
            self.assertNotIn("MEMORY-MUST-NOT-BE-LOGGED", command_echo(cmd))


if __name__ == "__main__":
    unittest.main()


class DetachedChildTest(unittest.TestCase):
    def test_children_left_behind_by_a_normal_exit_are_killed(self):
        with tempfile.TemporaryDirectory() as d:
            pidfile = Path(d) / "child.pid"
            code, _ = run_streaming(
                ["sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $! > '%s'; exit 0" % pidfile],
                d, str(Path(d) / "run.log"))
            self.assertEqual(code, 0)
            pid = int(pidfile.read_text())
            for _ in range(100):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(.05)
            else:
                os.kill(pid, 9)
                self.fail("a detached child outlived the tool")


class TailTextTest(unittest.TestCase):
    def test_tail_text_keeps_last_bytes_and_replaces_invalid_utf8(self):
        from timetrace.process import tail_text
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "log"
            p.write_bytes(b"first line\n" + b"x" * 9000 + b"\nlast \xff line\n")
            tail = tail_text(p, limit=100)
            self.assertLessEqual(len(tail.encode("utf-8")), 8192)
            self.assertTrue(tail.endswith("last \ufffd line\n"))
            self.assertNotIn("first line", tail)
            self.assertEqual(tail_text(Path(d) / "missing", limit=100), "")

    def test_tail_text_returns_whole_small_file(self):
        from timetrace.process import tail_text
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "log"
            p.write_text("step 1\nstep 2\n")
            self.assertEqual(tail_text(p, limit=8000), "step 1\nstep 2\n")

    def test_tail_text_stays_within_the_byte_budget_after_replacement(self):
        from timetrace.process import tail_text
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "log"
            p.write_bytes(b"\xff" * 9000)          # every byte becomes a 3-byte U+FFFD
            tail = tail_text(p, limit=100)
            self.assertLessEqual(len(tail.encode("utf-8")), 100)



class LastLogLineTest(unittest.TestCase):
    def test_last_log_line(self):
        from timetrace.process import last_log_line
        d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, d, True)
        self.assertEqual(last_log_line(d / "missing.log"), "")
        only_exit = d / "exit.log"
        only_exit.write_text("--- exit 1 ---\n")
        self.assertEqual(last_log_line(only_exit), "")
        long = d / "long.log"
        long.write_text("x" * 300 + "\n\n--- exit -9 ---\n  \n")
        self.assertEqual(len(last_log_line(long)), 200)

    def test_last_log_line_redacts_before_cutting(self):
        from timetrace.process import last_log_line
        d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, d, True)
        log = d / "secret.log"
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        log.write_text("x" * 177 + " token " + token + "\n--- exit 1 ---\n")
        line = last_log_line(log)
        self.assertNotIn("A1b2C3d4E5", line)
        self.assertLessEqual(len(line), 200)

    def test_last_log_line_ignores_the_command_echo(self):
        from timetrace.process import last_log_line
        d = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, d, True)
        silent = d / "silent.log"
        silent.write_text("$ codex exec 'build the settings page'\n--- exit -9 ---\n")
        self.assertEqual(last_log_line(silent), "")
        earlier = d / "earlier.log"
        earlier.write_text("old run output\n--- exit 1 ---\n$ codex exec 'retry'\n--- exit 2 ---\n")
        self.assertEqual(last_log_line(earlier), "")
        stderr = d / "stderr.log"
        stderr.write_text("$ codex exec 'x'\n[stderr] permission denied: ./build.sh\n--- exit 2 ---\n")
        self.assertEqual(last_log_line(stderr), "permission denied: ./build.sh")
