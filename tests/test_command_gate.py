"""goal.command_gate: a check that runs too long or writes too much is stopped with what it started, and secrets stay out."""
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import proc_helpers as H
from lacore import commands, tools
from lacore.goal import command_gate

PY = sys.executable
# like proc_helpers.TREE, but the child is handed the output: whoever waits for the end of the output waits for the child
HOLDS_OUTPUT = ("import os, subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=sys.stdout, stderr=sys.stderr)\n"
                "with open(sys.argv[1] + '.tmp', 'w') as f:\n    f.write(f'{os.getpid()} {p.pid}')\n"
                "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
                "if sys.argv[2:] == ['flood']:\n    while True:\n        sys.stdout.write('x' * 1000)\n        sys.stdout.flush()\n"
                "        time.sleep(0.001)\n"
                "if sys.argv[2:] != ['leave']:\n    time.sleep(60)\n")


def run(code, **kw):
    return command_gate([PY, "-c", code], **kw)("answer", None)


class Stopping(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-gatetest-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.pidfile = os.path.join(self.d, "pids")
        self.script = os.path.join(self.d, "tree.py")
        with open(self.script, "w") as f:
            f.write(HOLDS_OUTPUT)

    def check(self, *extra, **kw):
        """(result, [check, its child], seconds)"""
        started = time.monotonic()
        r = command_gate([PY, self.script, self.pidfile, *extra], **kw)("answer", None)
        took = time.monotonic() - started
        ids = H.pids(self.pidfile)
        self.addCleanup(H.end, H.marks(ids))
        return r, ids, took

    def test_the_time_limit_stops_the_child_too_and_does_not_wait_for_its_output(self):
        r, ids, took = self.check(timeout=8)
        self.assertTrue(H.all_gone(ids), "the child of the check is still running")
        self.assertLess(took, 40)                                           # the child would hold the output for 60 s
        self.assertFalse(r.ok)
        self.assertIn("after 8 s", r.feedback)
        self.assertIn(tools.TREE_KILLED, r.feedback)

    def test_too_much_output_stops_the_check(self):
        r, ids, _ = self.check("flood", timeout=50, max_output=20_000)
        self.assertTrue(H.all_gone(ids), "the child of the check is still running")
        self.assertFalse(r.ok)
        self.assertIn("20000 bytes", r.feedback)

    def test_a_stop_that_is_not_confirmed_is_said(self):
        with mock.patch.object(tools._ProcessTree, "kill", lambda t: tools.TREE_UNSURE):
            r, ids, _ = self.check(timeout=8)
        H.end(H.marks(ids))
        self.assertFalse(r.ok)
        self.assertIn("NOT confirmed", r.feedback)
        self.assertNotIn("stopped after", r.feedback)

    @unittest.skipUnless(os.name == "nt", "job objects are Windows only")
    def test_without_a_job_object_the_child_is_still_stopped(self):
        with H.windows_call_fails("AssignProcessToJobObject"):
            r, ids, _ = self.check(timeout=8)
        self.assertTrue(H.all_gone(ids), "the child of the check is still running")
        self.assertIn("taskkill", r.feedback)
        self.assertNotIn(tools.TREE_KILLED, r.feedback)

    def test_a_check_that_ended_does_not_wait_for_what_it_left_behind(self):
        r, ids, took = self.check("leave", timeout=50)
        self.assertTrue(r.ok, r.feedback)
        self.assertLess(took, 40)

    def test_an_interrupt_stops_the_check_and_its_child(self):
        real = os.path.getsize

        def getsize(p):
            if os.path.exists(self.pidfile):
                raise KeyboardInterrupt
            return real(p)
        with mock.patch.object(commands.os.path, "getsize", getsize), self.assertRaises(KeyboardInterrupt):
            command_gate([PY, self.script, self.pidfile], timeout=50)("answer", None)
        ids = H.pids(self.pidfile)
        self.addCleanup(H.end, H.marks(ids))
        self.assertTrue(H.all_gone(ids), "still running after an interrupt")


class OutputFolder(unittest.TestCase):
    """The folder with the output of a command is gone afterwards, also when the command had to be stopped."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-gatetest-")
        self.addCleanup(shutil.rmtree, self.d, True)
        p = mock.patch.object(tempfile, "tempdir", self.d)
        p.start()
        self.addCleanup(p.stop)

    def test_nothing_stays_after_a_stop(self):
        for _ in range(3):
            self.assertFalse(run("import time; time.sleep(60)", timeout=1).ok)
            with self.assertRaises(TimeoutError):
                commands.run_checked(commands.CommandPolicy([commands.CommandRule(PY, lambda a: True, max_runtime=1)]),
                                     [PY, "-c", "__import__('time').sleep(60)"])
        self.assertEqual(os.listdir(self.d), [])

    def locked(self, times):
        """TemporaryDirectory.cleanup does nothing the first `times` times, as when a file in it is still in use."""
        real, calls = tempfile.TemporaryDirectory.cleanup, []

        def cleanup(folder):
            calls.append(1)
            if len(calls) > times:
                return real(folder)
            folder._finalizer.detach()                                      # as the real one: nothing else removes it later
        return mock.patch.object(tempfile.TemporaryDirectory, "cleanup", cleanup), calls

    def test_a_folder_in_use_for_a_moment_is_tried_again(self):
        patch, calls = self.locked(3)
        with patch, commands.output_folder("x-") as d:
            pass
        self.assertFalse(os.path.exists(d))
        self.assertEqual(len(calls), 4)

    def test_a_folder_that_stays_in_use_is_given_up_after_the_limit(self):
        patch, calls = self.locked(10 ** 9)
        started = time.monotonic()
        with patch, mock.patch.object(commands, "CLEAN_WAIT", 0.3), commands.output_folder("x-") as d:
            pass
        self.assertGreater(len(calls), 1)
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertLess(time.monotonic() - started, 20)
        self.assertTrue(os.path.isdir(d))

    def test_the_folder_is_removed_right_away_after_an_error(self):
        patch, calls = self.locked(0)
        with patch, self.assertRaises(TimeoutError), commands.output_folder("x-"):
            raise TimeoutError
        self.assertEqual(len(calls), 1)                                     # not left to the garbage collector

    def test_a_failed_removal_does_not_replace_the_real_error(self):
        def cleanup(folder):
            raise PermissionError("in use")
        with mock.patch.object(tempfile.TemporaryDirectory, "cleanup", cleanup), mock.patch.object(commands, "CLEAN_WAIT", 0.1):
            with self.assertRaises(TimeoutError) as cm, commands.output_folder("x-"):
                raise TimeoutError("the real one")
            self.assertEqual(str(cm.exception), "the real one")
            r = run("import time; time.sleep(60)", timeout=1)
        self.assertIn("after 1 s", r.feedback)


class Environment(unittest.TestCase):
    SHOW = ("import os; print('seen', os.environ.get('DEMO_API_TOKEN') == 'fake-value-123', os.environ.get('DEMO_API_TOKEN'), "
            "os.environ.get('DEMO_PLAIN')); raise SystemExit(1)")

    def setUp(self):
        p = mock.patch.dict(os.environ, {"DEMO_API_TOKEN": "fake-value-123", "DEMO_PLAIN": "plain"})
        p.start()
        self.addCleanup(p.stop)

    def test_a_secret_looking_variable_does_not_reach_the_check(self):
        self.assertIn("seen False None plain", run(self.SHOW).feedback)

    def test_the_host_can_name_the_variables_a_check_needs(self):
        r = run(self.SHOW, env_allow=["DEMO_API_TOKEN", "DEMO_PLAIN", "DEMO_NOT_SET"])
        self.assertIn("seen True [REDACTED] plain", r.feedback)             # it got the value; only the feedback hides it

    @unittest.skipUnless(os.name == "nt", "variable names ignore case on Windows only")
    def test_a_name_in_another_case_is_the_same_variable(self):
        seen = []
        with mock.patch("lacore.goal.run_limited", lambda argv, env, *a: seen.append(env) or 0):
            self.assertTrue(run("pass", env_allow=["Demo_Api_Token", "Demo_Plain"]).ok)
        self.assertEqual(sorted(k for k in seen[0] if k.upper().startswith("DEMO_")), ["DEMO_API_TOKEN", "DEMO_PLAIN"])
        self.assertEqual(seen[0]["DEMO_API_TOKEN"], "fake-value-123")

    def test_one_string_is_not_a_list_of_names(self):
        with self.assertRaises(TypeError):
            command_gate([PY], env_allow="DEMO_API_TOKEN")


class HiddenValues(unittest.TestCase):
    """The value of an allowed variable with a secret-looking name does not reach the feedback, whatever stands around it."""

    def tail(self, output, *secrets, chars=3000):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "out")
            with open(path, "wb") as f:
                f.write(output.encode())
            return commands.redacted_tail(path, chars, secrets)

    def test_the_bare_value_is_hidden_in_both_streams(self):
        with mock.patch.dict(os.environ, {"DEMO_API_TOKEN": "fake-value-123", "DEMO_AUTH": "second-one-456"}):
            r = run("import os, sys; print('a', os.environ['DEMO_API_TOKEN']); print('b' + os.environ['DEMO_AUTH'] + 'c', file=sys.stderr);"
                    " sys.exit(1)", env_allow=["DEMO_API_TOKEN", "DEMO_AUTH"])
        self.assertIn("a [REDACTED]", r.feedback)
        self.assertIn("b[REDACTED]c", r.feedback)

    def test_it_is_hidden_before_the_text_is_cut(self):
        self.assertEqual(self.tail("Q" * 40 + "end", "Q" * 40, chars=8), "CTED]end")
        long = "-".join(str(n) for n in range(1000, 1400))
        out = self.tail(long * 60 + "end", long)                            # what is read starts inside a value
        self.assertRegex(out, r"\A(\[REDACTED\]){30,}end\Z")

    def test_the_longest_value_goes_first(self):
        self.assertEqual(self.tail("x long-secret-and-more y", "long-secret", "long-secret-and-more"), "x [REDACTED] y")

    def test_a_value_with_several_lines_is_hidden_line_by_line(self):
        self.assertEqual(self.tail("BEGIN\r\nline-one-1\r\nline-two-2\r\nok", "line-one-1\nline-two-2\n"),
                         "BEGIN\r\n[REDACTED]\r\n[REDACTED]\r\nok")

    def test_short_values(self):
        self.assertEqual(self.tail("exit 1 of 123", "1", "123", ""), "exit 1 of 123")        # by chance everywhere: left alone
        self.assertEqual(self.tail("got True, null", "True", "null"), "got True, null")     # what a switch holds
        self.assertEqual(self.tail("pin 4821 x_4821 a4821", "4821"), "pin [REDACTED] x_[REDACTED] a4821")
        self.assertEqual(self.tail("a1234567b", "1234567"), "a1234567b")
        self.assertEqual(self.tail("a12345678b", "12345678"), "a[REDACTED]b")

    def test_a_short_value_does_not_break_a_name_that_redact_knows(self):
        self.assertNotIn("hunter", self.tail("password=hunter-two", "pass"))

    def test_a_value_is_taken_as_text_not_as_a_pattern(self):
        self.assertEqual(self.tail("a.c+(d)e|f abcxdxe", "a.c+(d)e|f"), "[REDACTED] abcxdxe")


class Feedback(unittest.TestCase):
    def test_secrets_are_taken_out_of_both_streams(self):
        r = run("import sys; print('password=hunter-out'); print('password=hunter-err', file=sys.stderr); print('kept'); sys.exit(3)")
        self.assertIn("exit code 3", r.feedback)
        self.assertIn("kept", r.feedback)
        self.assertNotIn("hunter", r.feedback)

    def test_the_cut_does_not_separate_a_secret_from_its_name(self):
        r = run("print('password=' + 'Z' * 40); raise SystemExit(1)", tail_chars=20)
        self.assertNotIn("Z", r.feedback)
        r = run("print('password=' + 'Z' * 90000); print('end'); raise SystemExit(1)", tail_chars=20)     # beyond what is read
        self.assertNotIn("Z", r.feedback)
        self.assertIn("end", r.feedback)

    def test_long_output_does_not_push_the_error_out(self):
        r = run("import sys; sys.stderr.write('y' * 9000 + 'REASON'); sys.stderr.flush(); print('x' * 9000); sys.exit(1)", tail_chars=200)
        self.assertIn("REASON", r.feedback)
        self.assertLess(len(r.feedback), 260)

    def test_the_check_runs_where_the_host_says_and_leaves_nothing_there(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("import os; print(os.path.basename(os.getcwd()), os.listdir('.')); raise SystemExit(1)", cwd=d)
            self.assertIn(f"{os.path.basename(d)} []", r.feedback)

    def test_a_check_without_a_time_limit_and_one_that_cannot_start(self):
        self.assertTrue(run("pass", timeout=None).ok)
        r = command_gate(["definitely-not-installed-xyz"])("answer", None)
        self.assertEqual((r.ok, r.feedback), (False, "the check could not run: FileNotFoundError"))


if __name__ == "__main__":
    unittest.main()
