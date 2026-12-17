"""Background jobs (lacore.jobs): real short processes, a restarted manager, and a waiting task woken by a job."""
import os
import subprocess
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

from lacore import PolicyGate, ToolRegistry
from lacore.commands import CommandPolicy, CommandRule
from lacore.jobs import JobManager, job_tools, process_identity
from test_taskbot import Base, Model, dm, reply, verdict          # helpers only; Base has no tests of its own

PY = sys.executable
NOTES_JOB = "A background job of this task has ended."


def wait_for(fn, seconds=25.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


class JobBase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-jobtest-")
        self.scripts = {}
        for name, body in {
            "ok": "import time\ntime.sleep(0.3)\nprint('ok')\n",
            "fail": "import sys\nprint('bad')\nsys.exit(3)\n",
            "hold": "import os, sys, time\nwhile not os.path.exists(sys.argv[1]):\n    time.sleep(0.05)\nprint('released')\n",
            "long": "import time\ntime.sleep(120)\n",
            "big": "for i in range(100):\n    print('x' * 999)\nprint('END')\n",
            "leaky": "import os\nprint('pass' + 'word=hunter2hunter2')\nprint('seen=' + str(os.environ.get('LACORE_TEST_API_TOKEN')))\n",
        }.items():
            path = os.path.join(self.d, f"{name}.py")
            with open(path, "w") as f:
                f.write(body)
            self.scripts[name] = path
        names = set(self.scripts.values())
        flag = re.compile(re.escape(self.d) + r"[\\/]flag\d*")
        self.policy = CommandPolicy([
            CommandRule(PY, lambda a: len(a) == 1 and a[0] in names, readonly=False),
            CommandRule(PY, lambda a: len(a) == 2 and a[0] == self.scripts["hold"] and bool(flag.fullmatch(a[1])), readonly=False)])
        self.managers = []

    def manager(self, **kw):
        jm = JobManager(self.d, self.policy, **kw)
        self.managers.append(jm)
        return jm

    def tearDown(self):
        for jm in self.managers:
            for rec in jm._all():
                if rec["status"] == "running":
                    jm.cancel(rec["id"])
        shutil.rmtree(self.d, ignore_errors=True)

    def done(self, jm, jid):
        return wait_for(lambda: (r := jm.status(jid))["status"] != "running" and r)


class Lifecycle(JobBase):
    def test_start_finish_output_and_owner_only_files(self):
        jm = self.manager()
        jid = jm.start([PY, self.scripts["ok"]], "k1")
        self.assertEqual(jm.status(jid)["status"], "running")
        rec = self.done(jm, jid)
        self.assertEqual((rec["status"], rec["exit_code"]), ("done", 0))
        self.assertIn("ok", jm.output(jid, "k1"))
        if os.name == "posix":
            for suffix in (".json", ".out", ".exit"):
                self.assertEqual(os.stat(jm._path(jid, suffix)).st_mode & 0o777, 0o600, suffix)

    def test_a_failing_command_is_failed_with_its_exit_code(self):
        jm = self.manager()
        rec = self.done(jm, jm.start([PY, self.scripts["fail"]]))
        self.assertEqual((rec["status"], rec["exit_code"]), ("failed", 3))

    def test_the_policy_decides_and_a_refusal_leaves_no_job(self):
        jm = self.manager()
        for bad in ([PY, "-c", "print(1)"], ["rm", "-rf", "x"], [PY, self.scripts["ok"] + "x"], [PY, self.scripts["ok"], "extra"]):
            with self.assertRaises(PermissionError):
                jm.start(bad)
        self.assertEqual(jm._all(), [])
        with self.assertRaises(PermissionError):
            jm.start([PY, self.scripts["ok"]], readonly=True)             # a write rule through the read-only entrance

    def test_at_most_max_jobs_run_at_once(self):
        jm = self.manager(max_jobs=2)
        a = jm.start([PY, self.scripts["long"]])
        jm.start([PY, self.scripts["long"]])
        with self.assertRaises(RuntimeError):
            jm.start([PY, self.scripts["long"]])
        self.assertTrue(jm.cancel(a))
        jm.start([PY, self.scripts["long"]])                              # a slot is free again

    def test_output_never_outgrows_its_cap_and_keeps_the_newest(self):
        jm = self.manager(max_output=20000)
        jid = jm.start([PY, self.scripts["big"]])
        self.done(jm, jid)
        self.assertLessEqual(os.path.getsize(jm._path(jid, ".out")), 20000)
        self.assertIn("END", jm.output(jid, tail_lines=5))

    def test_the_output_is_masked_and_the_child_never_sees_a_secret_environment(self):
        jm = self.manager()
        with mock.patch.dict(os.environ, {"LACORE_TEST_API_TOKEN": "visible-if-leaked"}):
            jid = jm.start([PY, self.scripts["leaky"]])
        self.done(jm, jid)
        text = jm.output(jid)
        self.assertNotIn("hunter2hunter2", text)                           # the secret shape is masked on the way out
        self.assertIn("[REDACTED]", text)
        self.assertIn("seen=None", text)                                    # and the job was started without the variable
        with open(jm._path(jid, ".json"), encoding="utf-8") as f:
            self.assertNotIn("visible-if-leaked", f.read())

    def test_a_task_sees_only_its_own_jobs(self):
        jm = self.manager()
        jid = jm.start([PY, self.scripts["long"]], "A")
        self.assertIsNotNone(jm.status(jid, "A"))
        self.assertIsNone(jm.status(jid, "B"))
        self.assertIsNone(jm.output(jid, "B"))
        self.assertFalse(jm.cancel(jid, "B"))
        other = {t.name: t for t in job_tools(jm, "B")}
        self.assertIn("no job", other["job_status"].fn(job_id=jid))
        self.assertIn("no running job", other["job_cancel"].fn(job_id=jid))
        self.assertEqual(jm.status(jid)["status"], "running")
        for bad in ("../x", "a/b", "", "x" * 40):
            self.assertIsNone(jm.status(bad))
        with open(os.path.join(self.d, "x.json"), "w", encoding="utf-8") as f:       # a record just outside the jobs folder
            f.write('{"id": "../x", "task_key": "", "status": "done", "argv": [], "pid": 1}')
        self.assertIsNone(jm.status("../x"))
        self.assertIsNone(jm.output("../x"))

    def test_cancel_really_stops_the_process_and_stays_cancelled(self):
        jm = self.manager()
        jid = jm.start([PY, self.scripts["long"]])
        pid = jm.status(jid)["pid"]
        self.assertIsNotNone(process_identity(pid))
        self.assertTrue(jm.cancel(jid))
        wait_for(lambda: process_identity(pid) is None, 10)
        time.sleep(0.3)
        self.assertEqual(jm.status(jid)["status"], "cancelled")
        self.assertFalse(jm.cancel(jid))

    def test_the_lifetime_limit_stops_a_forgotten_job(self):
        t = [1000.0]
        jm = self.manager(lifetime=60, clock=lambda: t[0])
        jid = jm.start([PY, self.scripts["long"]])
        pid = jm.status(jid)["pid"]
        t[0] += 61
        rec = jm.status(jid)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("lifetime", rec["reason"])
        wait_for(lambda: process_identity(pid) is None, 10)


class Restart(JobBase):
    def flag(self):
        return os.path.join(self.d, "flag")

    def test_a_job_started_before_a_restart_is_followed_and_its_exit_code_survives(self):
        first = self.manager()
        jid = first.start([PY, self.scripts["hold"], self.flag()], "k")
        second = self.manager()                                            # the host restarted
        with mock.patch("lacore.jobs.subprocess.Popen") as popen:
            self.assertEqual(second.status(jid)["status"], "running")
            open(self.flag(), "w").close()
            rec = wait_for(lambda: (r := second.status(jid))["status"] != "running" and r)
            popen.assert_not_called()                                      # nothing is ever started again
        self.assertEqual((rec["status"], rec["exit_code"]), ("done", 0))
        self.assertIn("released", second.output(jid))

    def test_a_job_started_by_a_host_process_that_has_exited_is_followed_by_a_new_one(self):
        src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        host = os.path.join(self.d, "host.py")
        with open(host, "w") as f:
            f.write("import re, sys\nfrom lacore.commands import CommandPolicy, CommandRule\nfrom lacore.jobs import JobManager\n"
                    "py, hold, flag, d = sys.argv[1:5]\n"
                    "jm = JobManager(d, CommandPolicy([CommandRule(py, (re.escape(hold), re.escape(flag)), readonly=True)]))\n"
                    "print(jm.start([py, hold, flag], 'k'))\n")
        env = {**os.environ, "PYTHONPATH": os.path.join(src, "src")}
        done = subprocess.run([PY, host, PY, self.scripts["hold"], self.flag(), self.d], capture_output=True, text=True,
                              env=env, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        jid = done.stdout.strip()
        second = self.manager()                                            # a different process, the first host is gone
        self.assertEqual(second.status(jid)["status"], "running")          # the job outlived the process that started it
        open(self.flag(), "w").close()
        rec = wait_for(lambda: (r := second.status(jid))["status"] != "running" and r)
        self.assertEqual((rec["status"], rec["exit_code"]), ("done", 0))

    def test_a_job_that_vanished_without_an_exit_code_is_lost_and_never_rerun(self):
        first = self.manager()
        jid = first.start([PY, self.scripts["long"]], "k")
        rec = first.status(jid)
        first._kill(rec)                                                   # the supervisor dies with the host's machine
        wait_for(lambda: process_identity(rec["pid"]) is None, 10)
        second = self.manager()
        with mock.patch("lacore.jobs.subprocess.Popen") as popen:
            got = second.status(jid)
            popen.assert_not_called()
        self.assertEqual(got["status"], "lost")
        self.assertIsNone(got["exit_code"])
        self.assertEqual(second.status(jid)["status"], "lost")             # and it stays that way

    def test_a_reused_pid_is_not_taken_for_the_job(self):
        jm = self.manager()
        jid = jm.start([PY, self.scripts["long"]], "k")
        rec = jm._load(jid)
        rec["identity"] = "bogus:0"                                        # as if another process now holds the pid
        jm._save(rec)
        self.assertEqual(self.manager().status(jid)["status"], "lost")
        jm._kill(rec)

    def test_finished_jobs_are_handed_out_once_and_not_if_already_read(self):
        jm = self.manager()
        a = jm.start([PY, self.scripts["ok"]], "k")
        b = jm.start([PY, self.scripts["ok"]], "k")
        self.done(jm, a)
        self.done(jm, b)
        jm.status(b, "k", mark_seen=True)                                  # the task already looked at b
        self.assertEqual(jm.pop_finished("other"), [])                     # another task gets nothing, and takes nothing
        self.assertEqual([r["id"] for r in jm.pop_finished("k")], [a])
        self.assertEqual(jm.pop_finished("k"), [])


class Tools(JobBase):
    def test_start_status_output_cancel_through_the_registry(self):
        jm = self.manager()
        reg = ToolRegistry(allow_mutating=True)
        for t in job_tools(jm, "k"):
            reg.register(t)
        self.assertEqual(sorted(reg.names()) if hasattr(reg, "names") else sorted(s["function"]["name"] for s in reg.schemas()),
                         ["job_cancel", "job_output", "job_start", "job_status"])
        gate = PolicyGate()
        self.assertEqual(gate.check(reg.get("job_start"), {})[0].name, "DENY")           # unattended: refused
        self.assertEqual(gate.check(reg.get("job_cancel"), {})[0].name, "DENY")
        self.assertEqual(gate.check(reg.get("job_status"), {})[0].name, "ALLOW")
        started = reg.call(reg.get("job_start"), {"argv": [PY, self.scripts["ok"]]}, 1000)
        self.assertTrue(started.ok, started.content)
        jid = re.search(r"job ([0-9a-f]{12})", started.content).group(1)
        self.done(jm, jid)
        self.assertIn("done, exit code 0", reg.call(reg.get("job_status"), {"job_id": jid}, 1000).content)
        self.assertIn("ok", reg.call(reg.get("job_output"), {"job_id": jid}, 1000).content)
        refused = reg.call(reg.get("job_start"), {"argv": ["rm", "-rf", "x"]}, 1000)
        self.assertFalse(refused.ok)


class WakesTheTask(Base):
    """A waiting task is woken as soon as its job has ended, without waiting out the judge's time."""

    def test_job_completion_resumes_a_waiting_task(self):
        d = tempfile.mkdtemp(prefix="lacore-jobtask-")
        self.addCleanup(shutil.rmtree, d, True)
        hold = os.path.join(d, "hold.py")
        flag = os.path.join(d, "flag")
        with open(hold, "w") as f:
            f.write("import os, sys, time\nwhile not os.path.exists(sys.argv[1]):\n    time.sleep(0.05)\nprint('build finished')\n")
        policy = CommandPolicy([CommandRule(PY, (re.escape(hold), re.escape(flag)), readonly=False)])
        jm = JobManager(d, policy)
        self.addCleanup(lambda: [jm.cancel(r["id"]) for r in jm._all() if r["status"] == "running"])
        import json
        call = {"id": "c1", "type": "function", "function": {"name": "job_start", "arguments": json.dumps(
            {"argv": [PY, hold, flag]})}}

        def start(messages):
            if messages[-1].get("role") == "tool":
                return reply("build started in the background")
            return reply(None, [call], "tool_calls")
        m = Model([start, "the build finished with exit code 0"],
                  [verdict("wait", "build running", wait=3600), verdict("done", "job ended with exit code 0")])
        reg = ToolRegistry(allow_mutating=True)
        agent, gw = self.build(m, registry=reg, gate=PolicyGate(approver=lambda s, a: "once"), jobs=jm)
        gw.handle(dm("build it"))
        self.assertTrue(self.last().startswith("[대기]"), self.last())
        self.assertEqual(gw.tick(), [])                                    # the job is still running: nothing to wake
        open(flag, "w").close()
        wait_for(lambda: jm.running() == 0)
        self.assertEqual(gw.tick(), ["started"])                           # woken long before the 3600 s are over
        self.assertTrue(self.last().startswith("[완료]"), self.last())
        self.assertIn(NOTES_JOB, m.worker_inputs[-1])
        self.assertEqual(gw.tick(), [])

    def test_a_policy_with_changing_commands_needs_a_registry_that_allows_them(self):
        d = tempfile.mkdtemp(prefix="lacore-jobwire-")
        self.addCleanup(shutil.rmtree, d, True)
        jm = JobManager(d, CommandPolicy([CommandRule(PY, (r"x",), readonly=False)]))
        with self.assertRaises(ValueError):
            self.build(Model(["x"], []), jobs=jm)                           # the default registry refuses changing tools
        ok = JobManager(d, CommandPolicy([CommandRule(PY, (r"x",), readonly=True)]))
        self.build(Model(["x"], []), jobs=ok)                               # read-only commands need nothing special

    def test_a_job_of_an_earlier_task_does_not_wake_a_later_one_in_the_same_chat(self):
        d = tempfile.mkdtemp(prefix="lacore-jobtask-")
        self.addCleanup(shutil.rmtree, d, True)
        script = os.path.join(d, "ok.py")
        with open(script, "w") as f:
            f.write("print('ok')\n")
        jm = JobManager(d, CommandPolicy([CommandRule(PY, (re.escape(script),), readonly=False)]))
        jid = jm.start([PY, script], "1000-oldtask")                       # started by a task that has since ended, never read
        wait_for(lambda: jm.status(jid)["status"] != "running")
        m = Model(["waiting"], [verdict("wait", "something else", wait=3600)])
        agent, gw = self.build(m, registry=ToolRegistry(allow_mutating=True), jobs=jm)
        gw.handle(dm("wait for it"))
        self.assertEqual(agent.store.all()[0]["status"], "waiting")
        self.assertEqual(gw.tick(), [])                                    # the old job is not this task's
        self.assertEqual([r["id"] for r in jm.pop_finished("1000-oldtask")], [jid])     # and is still there for its own task

    def test_a_job_read_by_its_task_does_not_wake_a_later_wait(self):
        d = tempfile.mkdtemp(prefix="lacore-jobtask-")
        self.addCleanup(shutil.rmtree, d, True)
        script = os.path.join(d, "ok.py")
        with open(script, "w") as f:
            f.write("print('ok')\n")
        jm = JobManager(d, CommandPolicy([CommandRule(PY, (re.escape(script),), readonly=False)]))
        m = Model(["waiting"], [verdict("wait", "something else", wait=3600)])
        agent, gw = self.build(m, registry=ToolRegistry(allow_mutating=True), jobs=jm)
        gw.handle(dm("wait for it"))
        tid = agent.store.all()[0]["id"]
        jid = jm.start([PY, script], tid)
        wait_for(lambda: jm.status(jid)["status"] != "running")
        jm.status(jid, tid, mark_seen=True)
        self.assertEqual(gw.tick(), [])

    def test_a_job_does_not_wake_a_task_that_is_not_waiting(self):
        d = tempfile.mkdtemp(prefix="lacore-jobtask-")
        self.addCleanup(shutil.rmtree, d, True)
        script = os.path.join(d, "ok.py")
        with open(script, "w") as f:
            f.write("print('ok')\n")
        jm = JobManager(d, CommandPolicy([CommandRule(PY, (re.escape(script),), readonly=False)]))
        m = Model([lambda msgs: reply("I need to know which host")], [verdict("blocked", "needs the user")])
        agent, gw = self.build(m, registry=ToolRegistry(allow_mutating=True), jobs=jm)
        gw.handle(dm("do it"))
        rec = agent.store.all()[0]
        self.assertEqual(rec["status"], "blocked")
        jid = jm.start([PY, script], rec["id"])
        wait_for(lambda: jm.status(jid)["status"] != "running")
        self.assertEqual(gw.tick(), [])                                    # only a waiting task is woken by a job
        self.assertEqual(agent.store.all()[0]["status"], "blocked")
        rec = agent.store.all()[0]                                         # a task that is backing off after a model error
        rec["status"], rec["next_at"] = "retry", agent.clock() + 3600
        agent.store.save(rec)
        self.assertEqual(gw.tick(), [])                                    # keeps its back-off: a job is no reason to hurry it


if __name__ == "__main__":
    unittest.main()
