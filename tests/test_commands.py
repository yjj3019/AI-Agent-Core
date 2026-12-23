"""CommandPolicy and the command tools (lacore.commands): what is refused, what runs, what the child sees."""
import os
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

from lacore import PolicyGate, ToolRegistry
from lacore.commands import CommandPolicy, CommandRule, OutputLimitError, clean_env, command_tools, run_checked

PY = sys.executable
PRINT_OK = r"print\('ok'\)"


def alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        h = k.OpenProcess(0x1000, False, pid)                       # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k.CloseHandle(ctypes.c_void_p(h))
        return code.value == 259                                    # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as f:                        # a zombie is not running
            return f.read().split(") ")[-1].split()[0] != "Z"
    except OSError:
        return True


def read_rule(**kw):
    return CommandRule(PY, ("-c", PRINT_OK), readonly=True, **kw)


class Refusals(unittest.TestCase):
    def setUp(self):
        self.p = CommandPolicy([read_rule(), CommandRule(PY, ("-c", r"print\('write'\)"), readonly=False)])

    def ok(self, argv):
        return self.p.check(argv)[0]

    def test_exact_vector_is_allowed(self):
        ok, why, rule = self.p.check([PY, "-c", "print('ok')"])
        self.assertTrue(ok, why)
        self.assertTrue(rule.readonly)

    def test_program_off_the_list_is_refused(self):
        self.assertFalse(self.ok(["python3.99", "-c", "print('ok')"]))
        self.assertFalse(self.ok([PY + "x", "-c", "print('ok')"]))
        self.assertFalse(self.ok(["rm", "-rf", "/"]))
        self.assertIn("allow-list", self.p.check(["rm", "-rf", "/"])[1])                  # said as such, not as a pattern miss

    def test_arguments_must_match_the_rule(self):
        self.assertFalse(self.ok([PY, "-c", "print('other')"]))
        self.assertFalse(self.ok([PY]))
        self.assertFalse(self.ok([PY, "-c", "print('ok')", "extra"]))               # no `rest` pattern: nothing extra

    def test_rest_pattern_allows_only_matching_extras(self):
        p = CommandPolicy([CommandRule("df", ("-h",), rest=r"/[a-z]{1,10}")])
        self.assertTrue(p.check(["df", "-h", "/var", "/home"])[0])
        self.assertFalse(p.check(["df", "-h", "/var", "../etc"])[0])

    def test_callable_rule_and_a_broken_rule(self):
        p = CommandPolicy([CommandRule("ls", lambda a: len(a) == 1 and a[0].startswith("/var"))])
        self.assertTrue(p.check(["ls", "/var/log"])[0])
        self.assertFalse(p.check(["ls", "/etc"])[0])
        p = CommandPolicy([CommandRule("ls", lambda a: 1 / 0)])
        self.assertFalse(p.check(["ls"])[0])                                         # a rule that raises refuses

    def test_shell_metacharacters_and_line_breaks_are_refused_in_any_argument(self):
        loose = CommandPolicy([CommandRule("echo", (), rest=r".*", readonly=True)])
        for bad in ("a;b", "a|b", "a&b", "$HOME", "`id`", "a>b", "a<b", "a\nb", "a\rb", "a\x00b"):
            self.assertFalse(loose.check(["echo", bad])[0], repr(bad))
        self.assertTrue(loose.check(["echo", "plain text (ok)"])[0])

    def test_secret_shaped_arguments_are_refused(self):
        loose = CommandPolicy([CommandRule("cat", (), rest=r".*", readonly=True)])
        for bad in ("/home/u/.ssh/id_rsa", "server.pem", "/root/.aws/credentials", "api_token.txt", "client.key",
                    "/etc/shadow", "--password=x", "app/.env", "~/.netrc", "secrets.yaml"):
            ok, why, _ = loose.check(["cat", bad])
            self.assertFalse(ok, bad)
            self.assertIn("secret", why)
        self.assertTrue(loose.check(["cat", "/var/log/messages"])[0])

    def test_shape_limits(self):
        loose = CommandPolicy([CommandRule("echo", (), rest=r".*")], max_args=3, max_len=10)
        self.assertTrue(loose.check(["echo", "a", "b"])[0])
        self.assertFalse(loose.check(["echo", "a", "b", "c"])[0])
        self.assertFalse(loose.check(["echo", "x" * 11])[0])
        for bad in (None, "echo hi", [], ["echo", 1], ["echo", None], {"a": 1}):
            self.assertFalse(loose.check(bad)[0], repr(bad))


class Environment(unittest.TestCase):
    def test_secret_named_variables_are_dropped(self):
        env = {"PATH": "/bin", "MY_API_TOKEN": "x", "DB_PASSWORD": "x", "AWS_SECRET_ACCESS_KEY": "x", "SSH_AUTH_SOCK": "x",
               "LANG": "C", "HOME": "/h", "GH_CREDENTIAL": "x"}
        self.assertEqual(clean_env(env), {"PATH": "/bin", "LANG": "C", "HOME": "/h"})

    def test_the_child_does_not_receive_them(self):
        rule = CommandRule(PY, ("-c", r"print\(sorted\(__import__\('os'\)\.environ\)\)"), readonly=True)
        policy = CommandPolicy([rule])
        with mock.patch.dict(os.environ, {"MY_API_TOKEN": "s3cret-value", "KEEP_ME_PLAIN": "1"}):
            out = run_checked(policy, [PY, "-c", "print(sorted(__import__('os').environ))"])
        self.assertIn("KEEP_ME_PLAIN", out)
        self.assertNotIn("MY_API_TOKEN", out)
        self.assertNotIn("s3cret-value", out)


class Tools(unittest.TestCase):
    def build(self, rules):
        policy = CommandPolicy(rules)
        reg = ToolRegistry(allow_mutating=True)
        for t in command_tools(policy):
            reg.register(t)
        return policy, reg

    def test_a_read_rule_runs_and_returns_exit_code_and_output(self):
        policy, reg = self.build([read_rule()])
        self.assertEqual([t.name for t in command_tools(policy)], ["run_command_read"])
        spec = reg.get("run_command_read")
        self.assertEqual(PolicyGate().check(spec, {"argv": []})[0].name, "ALLOW")         # read: no approval needed
        res = reg.call(spec, {"argv": [PY, "-c", "print('ok')"]}, 1000)
        self.assertTrue(res.ok, res.content)
        self.assertEqual(res.content.split("\n")[0], "exit code: 0")
        self.assertIn("ok", res.content)

    def test_a_write_rule_cannot_run_through_the_read_tool_and_needs_approval(self):
        w = CommandRule(PY, ("-c", r"print\('write'\)"), readonly=False)
        policy, reg = self.build([read_rule(), w])
        read, exe = reg.get("run_command_read"), reg.get("run_command")
        res = reg.call(read, {"argv": [PY, "-c", "print('write')"]}, 1000)
        self.assertFalse(res.ok)
        self.assertIn("not allowed through this tool", res.content)
        res = reg.call(exe, {"argv": [PY, "-c", "print('ok')"]}, 1000)
        self.assertFalse(res.ok)
        self.assertIn("run_command_read", res.content)
        self.assertEqual(PolicyGate().check(exe, {})[0].name, "DENY")                      # unattended: refused
        self.assertEqual(PolicyGate(approver=lambda s, a: "pending").check(exe, {})[0].name, "PENDING")
        self.assertTrue(reg.call(exe, {"argv": [PY, "-c", "print('write')"]}, 1000).ok)

    def test_a_refused_vector_never_starts_a_process(self):
        _, reg = self.build([read_rule()])
        with mock.patch("lacore.commands.subprocess.Popen") as popen:
            for argv in ([PY, "-c", "print('x')"], ["rm", "-rf", "x"], [PY, "-c", "print('ok');1"]):
                self.assertFalse(reg.call(reg.get("run_command_read"), {"argv": argv}, 1000).ok)
            popen.assert_not_called()

    def test_only_the_classes_that_exist_get_a_tool(self):
        self.assertEqual([t.name for t in command_tools(CommandPolicy([CommandRule(PY, (), readonly=False)]))], ["run_command"])
        self.assertEqual(command_tools(CommandPolicy([])), [])

    def test_long_output_is_cut(self):
        rule = CommandRule(PY, ("-c", r"print\('x' \* 20000\)"), readonly=True)
        out = run_checked(CommandPolicy([rule]), [PY, "-c", "print('x' * 20000)"])
        self.assertIn("characters cut", out)
        self.assertLess(len(out), 7000)

    def test_a_missing_program_is_reported_not_run(self):
        policy = CommandPolicy([CommandRule("definitely-not-installed-xyz", (), readonly=True)])
        with self.assertRaises(PermissionError):
            run_checked(policy, ["definitely-not-installed-xyz"])


class Timeout(unittest.TestCase):
    def test_a_command_that_runs_too_long_is_really_stopped(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            script = os.path.join(d, "slow.py")
            pidfile = os.path.join(d, "pid.txt")
            with open(script, "w") as f:
                f.write("import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
            rule = CommandRule(PY, (re.escape(script), re.escape(pidfile)), readonly=False, max_runtime=8)         # well above a slow interpreter start on a busy machine
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                run_checked(CommandPolicy([rule]), [PY, script, pidfile])
            self.assertLess(time.monotonic() - started, 30)
            pid = int(open(pidfile).read())
            for _ in range(30):
                if not alive(pid):
                    break
                time.sleep(0.1)
            self.assertFalse(alive(pid), "the timed-out process is still running")

    def test_a_timeout_of_a_write_command_counts_as_unknown_in_the_ledger(self):
        from lacore import SideEffectLedger
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "slow.py")
            with open(script, "w") as f:
                f.write("import time\ntime.sleep(60)\n")
            rule = CommandRule(PY, (re.escape(script),), readonly=False, max_runtime=1)
            led = SideEffectLedger(os.path.join(d, "ledger.jsonl"))
            reg = ToolRegistry(allow_mutating=True, ledger=led)
            for t in command_tools(CommandPolicy([rule])):
                reg.register(t)
            res = reg.call(reg.get("run_command"), {"argv": [PY, script]}, 1000)
            self.assertFalse(res.ok)
            self.assertEqual(len(led.unknown()), 1)


class OutputLimit(unittest.TestCase):
    def test_a_command_that_floods_its_output_is_stopped_while_it_runs(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            script = os.path.join(d, "flood.py")
            pidfile = os.path.join(d, "pid.txt")
            with open(script, "w") as f:
                f.write("import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\n"
                        "line = 'x' * 999 + '\\n'\nfor _ in range(200000):\n    sys.stdout.write(line)\n"
                        "    sys.stdout.flush()\ntime.sleep(60)\n")
            rule = CommandRule(PY, (re.escape(script), re.escape(pidfile)), readonly=False, max_runtime=20)
            policy = CommandPolicy([rule], max_output=300_000)
            started = time.monotonic()
            with self.assertRaises(OutputLimitError) as cm:
                run_checked(policy, [PY, script, pidfile])
            self.assertLess(time.monotonic() - started, 19, "it ran into the time limit instead")
            self.assertTrue(cm.exception.outcome_unknown)
            self.assertIn("300000", str(cm.exception))
            with open(pidfile) as pf:
                pid = int(pf.read())
            for _ in range(30):
                if not alive(pid):
                    break
                time.sleep(0.1)
            self.assertFalse(alive(pid), "the process is still running")

    def test_the_end_of_a_big_output_is_read_without_reading_the_middle(self):
        from lacore import commands
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "out")
            with open(path, "wb") as f:
                f.write(b"a" * 3_000_000 + b"END")
            got = []

            class Spy:
                def __init__(self, f):
                    self.f = f

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    self.f.close()

                def read(self, n=-1):
                    data = self.f.read(n)
                    got.append(len(data))
                    return data

                def seek(self, *a):
                    return self.f.seek(*a)
            real = open
            with mock.patch.object(commands, "open", lambda p, m="r": Spy(real(p, m)), create=True):
                text, cut = commands._head_and_tail(path)
        self.assertTrue(cut)
        self.assertTrue(text.endswith("END"))
        self.assertLess(sum(got), 8 * (commands.OUTPUT_HEAD + commands.OUTPUT_TAIL))

    def test_the_end_of_a_large_output_is_the_real_end(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            script = os.path.join(d, "big.py")
            with open(script, "w") as f:
                f.write("import sys\nsys.stdout.write(('x' * 999 + '\\n') * 6000)\nprint('END-MARKER')\n")
            rule = CommandRule(PY, (re.escape(script),), readonly=True, max_runtime=30)
            out = run_checked(CommandPolicy([rule]), [PY, script])                # 6 MB: more than the old 4 MB read
        self.assertIn("END-MARKER", out)
        self.assertIn("bytes cut", out)
        self.assertLess(len(out), 7000)


if __name__ == "__main__":
    unittest.main()
