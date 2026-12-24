"""Background jobs (lacore.jobs): real short processes, a restarted manager, and a waiting task woken by a job."""
import importlib.util
import os
import pathlib
import subprocess
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import proc_helpers as H
from lacore import PolicyGate, SideEffectLedger, ToolRegistry, tools
from lacore.commands import CommandPolicy, CommandRule
from lacore.jobs import RUNNER, JobManager, job_tools, process_identity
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
        self.d = H.own_temp(self, "lacore-jobtest-")                       # the work folders of the jobs are made in it too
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


class Hardening(unittest.TestCase):
    """The supervisor's own time limit, the job's own work folder, the argument check, and records from before."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-hard-")
        self.root = tempfile.mkdtemp(prefix="lacore-hardroot-")                # where the job folders are made
        self.addCleanup(shutil.rmtree, self.d, True)
        self.addCleanup(shutil.rmtree, self.root, True)
        self.managers = []

    def tearDown(self):
        for jm in self.managers:
            for rec in jm._all():
                if rec["status"] == "running":
                    jm.cancel(rec["id"])

    def script(self, name, body):
        path = os.path.join(self.d, name)
        with open(path, "w") as f:
            f.write(body)
        return path

    def manager(self, rules, **kw):
        jm = JobManager(self.d, CommandPolicy(rules), workdir_root=self.root, **kw)
        self.managers.append(jm)
        return jm

    def one(self, script, **kw):
        return self.manager([CommandRule(PY, (re.escape(script),), readonly=False)], **kw)

    def test_the_supervisor_stops_the_job_and_its_children_at_the_limit_without_anyone_asking(self):
        pidfile = os.path.join(self.d, "child.pid")
        script = self.script("tree.py", "import subprocess, sys, time\n"
                             "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                             f"open({pidfile!r}, 'w').write(str(p.pid))\ntime.sleep(120)\n")
        jm = self.one(script, lifetime=4)
        jid = jm.start([PY, script])
        sup = jm._load(jid)["pid"]
        child = int(wait_for(lambda: os.path.exists(pidfile) and pathlib.Path(pidfile).read_text().strip() or None))
        self.assertIsNotNone(process_identity(child))
        # nobody calls status, output or cancel from here on: only the files are looked at
        wait_for(lambda: jm._path(jid, ".exit").exists(), 30)
        wait_for(lambda: process_identity(child) is None, 20)
        wait_for(lambda: process_identity(sup) is None, 20)
        self.assertTrue(jm._path(jid, ".timeout").exists())
        rec = jm.status(jid)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("lifetime", rec["reason"])
        self.assertIsNone(rec["exit_code"])

    def test_each_job_runs_in_a_folder_of_its_own_outside_the_state_folder(self):
        script = self.script("cwd.py", "import os\nprint(os.getcwd())\n")
        jm = self.one(script)
        jid = jm.start([PY, script])
        wait_for(lambda: jm.status(jid)["status"] != "running")
        rec = jm.status(jid)
        printed = jm.output(jid).splitlines()[-1]
        norm = lambda p: os.path.normcase(os.path.realpath(p))
        self.assertEqual(norm(printed), norm(rec["workdir"]))
        self.assertTrue(os.path.basename(rec["workdir"]).startswith(f"lacore-job-{jid}-"))
        self.assertEqual(os.path.commonpath([norm(rec["workdir"]), norm(self.root)]), norm(self.root))
        self.assertNotEqual(os.path.commonpath([norm(rec["workdir"]), norm(jm.dir)]), norm(jm.dir))
        self.assertNotEqual(os.path.commonpath([norm(rec["workdir"]), norm(self.d)]), norm(self.d))
        if os.name != "nt":
            jid2 = jm.start([PY, script])
            self.assertEqual(os.stat(jm._load(jid2)["workdir"]).st_mode & 0o777, 0o700)

    def test_an_empty_work_folder_is_removed_when_the_job_ends(self):
        script = self.script("quiet.py", "print('hi')\n")
        jm = self.one(script)
        jid = jm.start([PY, script])
        wait_for(lambda: jm.status(jid)["status"] != "running")
        rec = jm.status(jid)
        self.assertEqual(rec["workdir_state"], "removed")
        self.assertFalse(os.path.exists(rec["workdir"]))

    def test_a_work_folder_with_files_is_kept_and_the_record_says_where_and_how_many(self):
        script = self.script("files.py", "open('a.txt', 'w').write('1')\nimport os\nos.mkdir('sub')\n"
                             "open('sub/b.txt', 'w').write('2')\n")
        jm = self.one(script)
        jid = jm.start([PY, script])
        wait_for(lambda: jm.status(jid)["status"] != "running")
        rec = jm.status(jid)
        self.assertEqual(rec["workdir_state"], "kept")
        self.assertEqual(rec["leftover"]["files"], 2)
        self.assertTrue(os.path.isdir(rec["leftover"]["path"]))
        self.assertIn("2 file(s) left in", jobs_describe(rec))
        self.assertIn(rec["leftover"]["path"], jobs_describe(rec))
        self.assertTrue(jm.clean_workdir(jid))                              # removed only on request, and recorded
        rec = jm.status(jid)
        self.assertFalse(os.path.exists(rec["leftover"]["path"]))
        self.assertEqual(rec["workdir_state"], "removed")
        self.assertEqual(rec["leftover"]["removed_files"], 2)
        self.assertFalse(jm.clean_workdir(jid))

    def test_a_folder_that_could_not_be_removed_stays_kept_and_can_be_tried_again(self):
        script = self.script("files.py", "open('a.txt', 'w').write('1')\nopen('b.txt', 'w').write('2')\n")
        jm = self.one(script)
        jid = jm.start([PY, script])
        wait_for(lambda: jm.status(jid)["status"] != "running")
        path = jm.status(jid)["leftover"]["path"]
        with mock.patch("lacore.jobs.shutil.rmtree"):                       # nothing could be removed
            self.assertFalse(jm.clean_workdir(jid))
        rec = jm._load(jid)
        self.assertEqual((rec["workdir_state"], rec["leftover"]["files"], rec["leftover"]["removed_files"]), ("kept", 2, 0))
        with mock.patch("lacore.jobs.shutil.rmtree", lambda p, **k: os.unlink(os.path.join(p, "a.txt"))):     # only a part
            self.assertFalse(jm.clean_workdir(jid))
        rec = jm._load(jid)
        self.assertEqual((rec["workdir_state"], rec["leftover"]["files"], rec["leftover"]["removed_files"]), ("kept", 1, 1))
        self.assertTrue(os.path.exists(path))
        self.assertTrue(jm.clean_workdir(jid))
        rec = jm._load(jid)
        self.assertEqual((rec["workdir_state"], rec["leftover"]["files"], rec["leftover"]["removed_files"]), ("removed", 0, 2))
        self.assertFalse(os.path.exists(path))

    def test_the_limit_stops_the_tree_even_when_neither_file_can_be_written(self):
        script = self.script("tree.py", H.TREE)
        pidfile = os.path.join(self.d, "pids")
        jm = self.manager([CommandRule(PY, lambda a: True, readonly=False)], lifetime=8)
        jid = jm.start([PY, script, pidfile])
        jm._path(jid, ".timeout").mkdir()                                   # a folder where the file should go
        jm._path(jid, ".exit.tmp").mkdir()
        ids = H.pids(pidfile)
        self.addCleanup(H.end, H.marks(ids))
        self.assertTrue(H.all_gone(ids + [jm._load(jid)["pid"]], 25), "the job ran on past its limit")
        self.assertFalse(jm._path(jid, ".exit").exists())
        self.assertEqual(jm.status(jid)["status"], "lost")                  # no record of how it ended, and said so

    def test_a_path_argument_that_points_into_the_jobs_folder_is_refused_however_it_is_written(self):
        jm = self.manager([CommandRule(PY, lambda a: True, readonly=False)])
        jm.dir.mkdir(parents=True, exist_ok=True)
        target = str(jm.dir / "abc.exit")
        rel = "../" + os.path.relpath(target, self.root).replace(os.sep, "/")        # from the job's own folder
        cases = [target, rel, f"--out={target}", f"--out={rel}", str(jm.dir)]
        if os.name == "nt":
            cases += [target.upper(), "--x=" + target.upper(), target.replace("\\", "/")]
        else:
            link = os.path.join(self.d, "link")
            os.symlink(str(jm.dir), link)
            cases.append(link + "/abc.exit")
        with mock.patch("lacore.jobs.subprocess.Popen") as popen:
            for arg in cases:
                with self.assertRaises(PermissionError, msg=arg):
                    jm.start([PY, "-c", "pass", arg])
            self.assertEqual([c for c in popen.call_args_list if "_jobrunner" in str(c)], [])      # no job was started
        self.assertEqual(os.listdir(self.root), [], "a refused start left a work folder behind")

    @unittest.skipUnless(os.name == "nt", "letter case only matters on Windows")
    def test_the_comparison_ignores_letter_case_on_windows(self):
        jm = self.manager([CommandRule(PY, lambda a: True, readonly=False)])
        jm.dir.mkdir(parents=True, exist_ok=True)
        with mock.patch("lacore.jobs.os.path.realpath", side_effect=lambda p: p):       # nothing but normcase is left to help
            for arg in (str(jm.dir / "abc.exit").upper(), "--x=" + str(jm.dir).upper()):
                with self.assertRaises(PermissionError, msg=arg):
                    jm.start([PY, "-c", "pass", arg])

    def test_arguments_that_only_look_a_little_like_paths_are_not_refused(self):
        jm = self.manager([CommandRule(PY, lambda a: True, readonly=False)])
        jid = jm.start([PY, "-c", "pass", "--level=3", "1.5", "-v", "a/b", "k=v", "--x=a/b", "name=a.b"])
        wait_for(lambda: jm.status(jid)["status"] != "running")
        self.assertEqual(jm.status(jid)["status"], "done")

    def test_a_record_from_before_the_upgrade_is_still_limited_and_never_started_again(self):
        sleeper = subprocess.Popen([PY, "-c", "import time; time.sleep(120)"])
        self.addCleanup(sleeper.kill)
        jm = self.manager([CommandRule(PY, lambda a: True, readonly=False)], lifetime=50)
        jm.dir.mkdir(parents=True, exist_ok=True)
        old = {"id": "aaaaaaaaaaaa", "task_key": "", "argv": [PY, "-c", "x"], "readonly": False, "pid": sleeper.pid,
               "identity": process_identity(sleeper.pid), "started": time.time() - 100, "status": "running",
               "exit_code": None, "ended": None, "reason": "", "seen": False}      # no workdir, no deadline
        gone = dict(old, id="bbbbbbbbbbbb", pid=2 ** 22 + 12345, identity="999:1")
        jm._save(old)
        jm._save(gone)
        with mock.patch.object(JobManager, "start", side_effect=AssertionError("a job was started again")):
            first = jm.status("aaaaaaaaaaaa")
            second = jm.status("bbbbbbbbbbbb")
            jm.pop_finished("")
        self.assertEqual(first["status"], "failed")
        self.assertIn("lifetime", first["reason"])
        self.assertEqual(second["status"], "lost")
        self.assertNotIn("workdir_state", first)
        wait_for(lambda: sleeper.poll() is not None, 20)


def load_runner():
    """The supervisor as a module, to call its pieces directly (it is normally only started as a script)."""
    spec = importlib.util.spec_from_file_location("lacore_jobrunner_under_test", str(RUNNER))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class DeadlineAgainstNormalEnd(unittest.TestCase):
    """The limit and the command's own end can come together: whichever is recorded first must stay."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-race-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.jm = JobManager(self.d, CommandPolicy([]))
        self.jm.dir.mkdir(parents=True)
        self.jid = "cccccccccccc"
        self.outcome = load_runner()._Outcome(str(self.jm._path(self.jid, ".exit")))

    def as_the_host_sees_it(self):
        self.jm._save({"id": self.jid, "task_key": "", "argv": ["x"], "readonly": True, "pid": os.getpid(),
                       "identity": process_identity(os.getpid()), "started": time.time(), "status": "running",
                       "exit_code": None, "ended": None, "reason": "", "seen": False})
        return self.jm.status(self.jid)

    def test_the_limit_changes_nothing_after_the_command_has_ended(self):
        self.assertTrue(self.outcome.finish(0))
        self.assertFalse(self.outcome.time_out())
        self.assertFalse(self.jm._path(self.jid, ".timeout").exists())
        self.assertEqual(self.jm._path(self.jid, ".exit").read_text(), "0")
        rec = self.as_the_host_sees_it()
        self.assertEqual((rec["status"], rec["exit_code"]), ("done", 0))

    def test_the_commands_end_changes_nothing_after_the_limit(self):
        self.assertTrue(self.outcome.time_out())
        self.assertFalse(self.outcome.finish(0))
        self.assertTrue(self.jm._path(self.jid, ".timeout").exists())
        self.assertEqual(self.jm._path(self.jid, ".exit").read_text(), "124")
        rec = self.as_the_host_sees_it()
        self.assertEqual((rec["status"], rec["exit_code"]), ("failed", None))
        self.assertIn("lifetime", rec["reason"])


    def test_a_marker_or_exit_file_that_cannot_be_written_does_not_hold_up_the_stop(self):
        self.jm._path(self.jid, ".timeout").mkdir()
        self.assertTrue(self.outcome.time_out())                            # True is what makes the caller stop the tree
        self.assertEqual(self.jm._path(self.jid, ".exit").read_text(), "124")
        other = load_runner()._Outcome(str(self.jm._path("dddddddddddd", ".exit")))
        self.jm._path("dddddddddddd", ".exit.tmp").mkdir()
        self.assertTrue(other.time_out())
        self.assertTrue(self.jm._path("dddddddddddd", ".timeout").exists())
        self.assertFalse(other.finish(0))


class CancelSaysOnlyWhatHappened(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-cancel-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.pidfile = os.path.join(self.d, "pids")
        self.script = os.path.join(self.d, "tree.py")
        with open(self.script, "w") as f:
            f.write(H.TREE)
        self.jm = JobManager(self.d, CommandPolicy([CommandRule(PY, lambda a: True, readonly=False)]), workdir_root=self.d)
        self.reg = ToolRegistry(allow_mutating=True, ledger=SideEffectLedger(os.path.join(self.d, "ledger.jsonl")))
        for t in job_tools(self.jm):
            self.reg.register(t)
        real = JobManager._stop
        patch = mock.patch.object(JobManager, "_stop", lambda jm, rec: real(jm, rec, wait=self.wait))
        self.wait = 5.0
        patch.start()
        self.addCleanup(patch.stop)

    def begin(self):
        self.jid = self.jm.start([PY, self.script, self.pidfile])
        ids = H.pids(self.pidfile) + [self.jm._load(self.jid)["pid"]]
        self.addCleanup(H.end, H.marks(ids))
        return ids

    def cancel(self):
        return self.reg.call(self.reg.get("job_cancel"), {"job_id": self.jid}, 500)

    @unittest.skipUnless(os.name == "nt", "job objects are Windows only")
    def test_without_a_job_object_the_whole_tree_is_stopped(self):
        with H.windows_call_fails("AssignProcessToJobObject"):
            ids = self.begin()
            res = self.cancel()
        self.assertTrue(H.all_gone(ids), "something the job started is still running")
        self.assertTrue(res.ok, res.content)
        self.assertIn("taskkill", res.content)
        rec = self.jm.status(self.jid)
        self.assertEqual(rec["status"], "cancelled")
        self.assertIn("taskkill", rec["reason"])

    def test_a_job_that_is_still_there_stays_running_and_can_be_cancelled_again(self):
        ids, self.wait = self.begin(), 0.2
        with mock.patch.object(JobManager, "_kill", lambda jm, rec: tools.TREE_UNSURE):
            res = self.cancel()
        self.assertFalse(res.ok)
        self.assertIn("NOT confirmed", res.content)
        rec = self.jm.status(self.jid)
        self.assertEqual((rec["status"], rec["ended"]), ("running", None))
        self.assertIn("NOT confirmed", rec["reason"])
        self.assertEqual(self.jm.running(), 1)                              # it still takes a slot
        self.wait = 5.0
        res = self.cancel()                                                 # the ledger does not stand in the way either
        self.assertTrue(res.ok, res.content)
        self.assertEqual(self.jm.status(self.jid)["status"], "cancelled")
        self.assertTrue(H.all_gone(ids))

    def test_a_kill_that_claims_success_is_not_believed_while_the_supervisor_lives(self):
        self.begin()
        self.wait = 0.2
        with mock.patch.object(JobManager, "_kill", lambda jm, rec: tools.TREE_KILLED):
            self.assertFalse(self.jm.cancel(self.jid))
        self.assertEqual(self.jm.status(self.jid)["status"], "running")
        self.wait = 5.0
        self.assertTrue(self.jm.cancel(self.jid))

    def test_a_supervisor_that_is_gone_after_an_unconfirmed_stop_leaves_a_lost_job(self):
        self.begin()
        real = JobManager._kill
        with mock.patch.object(JobManager, "_kill", lambda jm, rec: real(jm, rec) and tools.TREE_UNSURE):
            res = self.cancel()
        self.assertFalse(res.ok)
        self.assertIn("NOT confirmed", res.content)
        rec = self.jm.status(self.jid)
        self.assertEqual(rec["status"], "lost")
        self.assertIn("NOT confirmed", rec["reason"])

    def test_a_job_that_ends_after_an_unconfirmed_cancel_still_says_a_cancel_was_asked(self):
        ids, self.wait = self.begin(), 0.2
        with mock.patch.object(JobManager, "_kill", lambda jm, rec: tools.TREE_UNSURE):
            self.assertFalse(self.jm.cancel(self.jid))
        self.jm._kill(self.jm._load(self.jid))                              # it dies a moment later, with no exit code
        self.assertTrue(H.all_gone(ids))
        rec = self.jm.status(self.jid)
        self.assertEqual(rec["status"], "lost")
        self.assertIn("cancel requested", rec["reason"])

    def test_the_managers_own_time_limit_does_not_claim_a_stop_that_did_not_happen(self):
        self.begin()
        self.wait = 0.2
        self.jm.lifetime = -1.0
        with mock.patch.object(JobManager, "_kill", lambda jm, rec: tools.TREE_UNSURE):
            rec = self.jm.status(self.jid)
        self.assertEqual(rec["status"], "running")
        self.assertIn("NOT confirmed", rec["reason"])
        self.wait = 5.0
        rec = self.jm.status(self.jid)                                      # the next look tries again
        self.assertEqual((rec["status"], rec["reason"]), ("failed", "stopped: the lifetime limit was reached"))


    def test_the_request_is_on_record_before_the_stop_is_tried(self):
        self.begin()
        real, seen = JobManager._kill, []
        with mock.patch.object(JobManager, "_kill", lambda jm, rec: seen.append(jm._load(rec["id"])) or real(jm, rec)):
            self.assertTrue(self.jm.cancel(self.jid))
        self.assertEqual(seen[0]["status"], "running")
        self.assertTrue(seen[0]["cancel_requested"])
        self.assertEqual(self.jm.status(self.jid)["status"], "cancelled")

    def test_a_host_that_dies_during_the_stop_leaves_the_request_on_record(self):
        class HostDied(BaseException):
            pass
        for killed_first in (False, True):
            with self.subTest(killed_first=killed_first):
                if os.path.exists(self.pidfile):
                    os.unlink(self.pidfile)
                ids, real = self.begin(), JobManager._kill

                def dies(jm, rec):
                    if killed_first:
                        real(jm, rec)
                    raise HostDied
                with mock.patch.object(JobManager, "_kill", dies), self.assertRaises(HostDied):
                    self.jm.cancel(self.jid)
                after = JobManager(self.d, self.jm.policy, workdir_root=self.d)      # the restarted host
                if not killed_first:
                    rec = after.status(self.jid)
                    self.assertEqual(rec["status"], "running")
                    self.assertTrue(rec["cancel_requested"])
                    self.assertIn("cancel requested", jobs_describe(rec))
                    real(self.jm, rec)
                self.assertTrue(H.all_gone(ids))
                rec = after.status(self.jid)
                self.assertNotIn(rec["status"], ("running", "cancelled"))
                self.assertIn("cancel requested", rec["reason"])

    def test_a_request_that_cannot_be_saved_does_not_hold_up_the_stop(self):
        ids, real, calls = self.begin(), JobManager._save, []

        def save(jm, rec):
            calls.append(rec["status"])
            if len(calls) == 1:
                raise OSError(28, "No space left on device")
            real(jm, rec)
        with mock.patch.object(JobManager, "_save", save):
            self.assertTrue(self.jm.cancel(self.jid))
        self.assertEqual(calls[0], "running")
        self.assertTrue(H.all_gone(ids))

    def test_a_job_that_ended_by_itself_after_the_request_says_both(self):
        for code, status in ((0, "done"), (1, "failed")):
            jid = f"eeeeeeeeeee{code}"
            self.jm.dir.mkdir(parents=True, exist_ok=True)
            self.jm._path(jid, ".exit").write_text(str(code))
            self.jm._save({"id": jid, "task_key": "", "argv": ["x"], "readonly": True, "pid": 1, "identity": "x", "started": time.time(),
                           "status": "running", "exit_code": None, "ended": None, "reason": "", "seen": False, "cancel_requested": 1.0})
            rec = self.jm.status(jid)
            self.assertEqual((rec["status"], rec["exit_code"], rec["reason"]), (status, code, "cancel requested"))


class OutputThatCannotBeSaved(unittest.TestCase):
    """The output file is the least important of what the supervisor does: whatever goes wrong with it, the command is
    still read, limited and its end recorded."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-out-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.out, self.exit, self.pidfile = (os.path.join(self.d, n) for n in ("job.out", "job.exit", "pids"))
        self.tree = os.path.join(self.d, "tree.py")
        with open(self.tree, "w") as f:
            f.write(H.TREE)

    def supervise(self, limit, *command, sabotage=""):
        driver = os.path.join(self.d, "driver.py")
        with open(driver, "w") as f:
            f.write(f"import importlib.util, sys\nspec = importlib.util.spec_from_file_location('jr', {str(RUNNER)!r})\n"
                    "jr = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(jr)\n" + sabotage
                    + "sys.exit(jr.main(sys.argv[1:]))\n")
        sup = subprocess.Popen([PY, driver, self.out, self.exit, "100000", str(limit), self.d, *command],
                               stderr=subprocess.DEVNULL, start_new_session=os.name != "nt")
        self.addCleanup(sup.wait, 30)
        self.addCleanup(sup.kill)
        return sup

    def spoil(self, how):
        os.symlink("/dev/full", self.out) if how == "full" else os.mkdir(self.out)

    WAYS = ("folder", "full") if os.path.exists("/dev/full") else ("folder",)       # opening fails; writing fails

    def again(self):
        for name in os.listdir(self.d):
            path = os.path.join(self.d, name)
            if path != self.tree:
                os.rmdir(path) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)

    def test_the_limit_still_stops_the_tree_and_is_recorded(self):
        for how in self.WAYS:
            with self.subTest(how=how):
                self.again()
                self.spoil(how)
                sup = self.supervise(5, PY, self.tree, self.pidfile, "talk")            # it writes all the time
                ids = H.pids(self.pidfile)
                self.addCleanup(H.end, H.marks(ids))
                self.assertIsNone(sup.poll(), "the supervisor ended before the command")
                self.assertTrue(H.all_gone(ids, 25), "the job ran on past its limit")
                sup.wait(30)
                self.assertEqual(pathlib.Path(self.exit).read_text(), "124")
                self.assertTrue(os.path.exists(os.path.join(self.d, "job.timeout")))
                self.assertTrue(os.path.exists(os.path.join(self.d, "job.partial")))

    def test_the_command_is_not_blocked_and_its_exit_code_is_kept(self):
        for how in self.WAYS:
            with self.subTest(how=how):
                self.again()
                self.spoil(how)
                self.supervise(20, PY, "-c", "import sys\nfor i in range(300): print('x' * 1000)\nsys.exit(3)").wait(30)
                self.assertEqual(pathlib.Path(self.exit).read_text(), "3")
                self.assertTrue(os.path.exists(os.path.join(self.d, "job.partial")))

    def test_a_command_that_cannot_start_is_recorded_without_the_file(self):
        self.spoil("folder")
        self.supervise(20, os.path.join(self.d, "no-such-program")).wait(30)
        self.assertEqual(pathlib.Path(self.exit).read_text(), "127")

    def test_an_exit_code_that_cannot_be_recorded_is_not_an_unexpected_error(self):
        os.mkdir(self.exit + ".tmp")
        self.assertEqual(self.supervise(20, PY, "-c", "print('hi')").wait(30), 0)
        self.assertFalse(os.path.exists(self.exit))
        self.assertEqual(pathlib.Path(self.out).read_text().strip(), "hi")

    @unittest.skipUnless(os.name == "nt", "job objects are Windows only")
    def test_the_note_about_the_job_object_does_not_stand_in_the_way_of_the_limit(self):
        self.spoil("folder")
        self.supervise(5, PY, self.tree, self.pidfile, sabotage="jr._WinJob.adopt = lambda self, proc: False\n")
        ids = H.pids(self.pidfile)
        self.addCleanup(H.end, H.marks(ids))
        self.assertTrue(H.all_gone(ids, 25))

    def test_an_error_nobody_expected_stops_the_tree_before_the_supervisor_ends(self):
        wait = f"import os, time\ndef boom(*a):\n    while not os.path.exists({self.pidfile!r}): time.sleep(0.05)\n    raise RuntimeError\n"
        sup = self.supervise(0, PY, self.tree, self.pidfile, "talk", sabotage=wait + "jr._Output.add = boom\n")
        ids = H.pids(self.pidfile)
        self.addCleanup(H.end, H.marks(ids))
        self.assertTrue(H.all_gone(ids, 20), "the command runs on with nobody to limit it")
        self.assertNotEqual(sup.wait(30), 0)
        self.assertFalse(os.path.exists(self.exit))                         # no made-up exit code

    # -- the file by itself --------------------------------------------------------------------------------------
    def output(self, cap=100):
        self.jr = load_runner()
        return self.jr._Output(self.out, cap)

    def partial(self):
        return os.path.exists(os.path.join(self.d, "job.partial"))

    def opening(self, fails):
        """The runner's `open`, failing when `fails(mode)` says so."""
        def fake(path, mode="r", **kw):
            if fails(mode):
                raise PermissionError(13, "held by a reader")
            return open(path, mode, **kw)
        return mock.patch.object(self.jr, "open", fake, create=True)

    def test_saving_goes_on_when_it_works_again(self):
        o = self.output()
        o.add(b"one ")
        o.close()
        with self.opening(lambda mode: mode == "ab"):
            o.add(b"two ")
        o.add(b"three")
        o.close()
        self.assertEqual(pathlib.Path(self.out).read_bytes(), b"one three")
        self.assertTrue(self.partial())

    def test_trimming_keeps_the_newest_and_is_not_called_a_loss(self):
        o = self.output()
        for i in range(60):
            o.add(b"%04d" % i)
        o.close()
        data = pathlib.Path(self.out).read_bytes()
        self.assertLessEqual(len(data), 100)
        self.assertTrue(data.endswith(b"0059"))
        self.assertFalse(self.partial())

    def test_a_file_that_cannot_be_trimmed_does_not_grow_without_end(self):
        for mode in ("rb", "wb"):
            with self.subTest(mode=mode):
                self.again()
                o = self.output()
                with self.opening(lambda m: m == mode):
                    for _ in range(100):
                        o.add(b"0123456789")
                    self.assertLessEqual(os.path.getsize(self.out), 220)
                    self.assertTrue(self.partial())
                o.add(b"lost")                                              # trims again, now that it can
                o.add(b"END")
                o.close()
                self.assertLessEqual(os.path.getsize(self.out), 100)
                self.assertTrue(pathlib.Path(self.out).read_bytes().endswith(b"END"))

    def failing(self, name):
        class Bad:
            got = b""

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.close()

            def write(self, data):
                if name == "write":
                    raise OSError(28, "No space left on device")
                self.got += bytes(data[:3])                                 # a short write is not a failure
                return min(3, len(data))

            def close(self):
                if name == "close":
                    raise OSError(5, "late error")
        return Bad()

    def test_a_failure_while_trimming_or_closing_is_only_a_loss(self):
        o = self.output()
        o.add(b"x" * 90)
        with mock.patch.object(self.jr, "open", lambda p, m="r", **kw: self.failing("write") if m == "wb" else open(p, m, **kw), create=True):
            o.add(b"y" * 90)
        self.assertTrue(self.partial())
        self.again()
        o = self.output()
        o.f = self.failing("close")
        o.add(b"abcdefgh")
        self.assertEqual(o.f.got, b"abcdefgh")
        self.assertFalse(self.partial())
        o.close()
        self.assertTrue(self.partial())

    def test_the_host_says_that_output_is_missing(self):
        jm = JobManager(self.d, CommandPolicy([]))
        jm.dir.mkdir()
        jid = "ffffffffffff"
        for suffix, text in ((".exit", "0"), (".partial", ""), (".out", "the rest\n")):
            jm._path(jid, suffix).write_text(text)
        jm._save({"id": jid, "task_key": "", "argv": ["x"], "readonly": True, "pid": 1, "identity": "x", "started": time.time(),
                  "status": "running", "exit_code": None, "ended": None, "reason": "", "seen": False})
        rec = jm.status(jid)
        self.assertEqual((rec["status"], rec["exit_code"]), ("done", 0))
        self.assertIn("could not be saved", jobs_describe(rec))
        self.assertIn("could not be saved", jm.output(jid))
        self.assertIn("the rest", jm.output(jid))


class KeptFolders(unittest.TestCase):
    """How many work folders are left and how much they hold. Records and folders are made by hand: no process is started."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-kept-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.jm = JobManager(self.d, CommandPolicy([]), workdir_root=self.d)
        self.jm.dir.mkdir()
        patch = mock.patch("lacore.commands.CLEAN_WAIT", 0.3)               # these folders stay in use on purpose
        patch.start()
        self.addCleanup(patch.stop)

    def job(self, n, files=None, task="t", busy=False, **rec):
        """A job that has ended but that nobody has looked at yet, with these files in its folder."""
        jid = f"{n:012x}"
        path = os.path.join(self.d, f"work-{n}")
        os.mkdir(path)
        for name, size in (files or {}).items():
            full = os.path.join(path, name)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(b"x" * size)
        self.jm._path(jid, ".exit").write_text("0")
        self.jm._save({"id": jid, "task_key": task, "argv": ["x"], "readonly": True, "pid": 1, "identity": "x", "started": time.time(),
                       "status": "running", "exit_code": None, "ended": None, "reason": "", "seen": False, "workdir": path, **rec})
        if busy:
            with mock.patch("lacore.jobs.os.rmdir", side_effect=PermissionError(13, "in use")):
                self.assertEqual(self.jm.status(jid)["workdir_state"], "busy")
        return jid, path

    def totals(self, task=None):
        r = self.jm.kept_folders(task)
        return {k: r[k] for k in ("folders", "busy", "files", "bytes", "unreadable", "gone")}

    def test_nothing_kept_is_all_zero(self):
        zero = dict.fromkeys(("folders", "busy", "files", "bytes", "unreadable", "gone"), 0)
        self.assertEqual(self.totals(), zero)
        self.job(1)                                                         # empty: removed when the job is looked at
        self.assertEqual(self.totals(), zero)

    def test_kept_and_busy_folders_are_counted_with_everything_in_them(self):
        small, big = self.job(1, {"a": 10})[0], self.job(2, {"b": 100, os.path.join("sub", "deep", "c"): 5})[0]
        busy, busy_path = self.job(3, busy=True)
        self.assertEqual(self.totals(), {"folders": 3, "busy": 1, "files": 3, "bytes": 115, "unreadable": 0, "gone": 0})
        rows = self.jm.kept_folders()["jobs"]
        self.assertEqual([(r["id"], r["state"], r["files"], r["bytes"]) for r in rows],
                         [(big, "kept", 2, 105), (small, "kept", 1, 10), (busy, "busy", 0, 0)])
        self.assertEqual(rows[2]["path"], busy_path)

    def test_the_folder_is_measured_as_it_is_now_and_nothing_is_changed(self):
        (one, path), (two, away) = self.job(1, {"a": 10}), self.job(2, {"b": 7})
        busy, busy_path = self.job(3, busy=True)
        self.totals()
        before = [self.jm._path(j).read_bytes() for j in (one, two, busy)]
        with open(os.path.join(path, "later"), "wb") as f:
            f.write(b"y" * 90)
        with open(os.path.join(busy_path, "late"), "wb") as f:              # what held it wrote something after all
            f.write(b"z" * 3)
        shutil.rmtree(away)                                                 # someone removed it by hand
        self.assertEqual(self.totals(), {"folders": 2, "busy": 1, "files": 3, "bytes": 103, "unreadable": 0, "gone": 1})
        self.assertEqual([self.jm._path(j).read_bytes() for j in (one, two, busy)], before)
        self.assertTrue(os.path.isdir(path) and os.path.isdir(busy_path))

    def test_running_jobs_and_removed_folders_do_not_count(self):
        self.job(1, {"a": 10}, pid=os.getpid(), identity=process_identity(os.getpid()))
        self.jm._path(f"{1:012x}", ".exit").unlink()                        # still running
        cleaned = self.job(2, {"b": 5})[0]
        self.assertTrue(self.jm.clean_workdir(cleaned))
        self.assertEqual(self.totals()["folders"], 0)
        self.assertEqual(self.totals()["gone"], 0)

    def in_use(self, name, times):
        """`name` (os.rmdir, shutil.rmtree) does nothing for the first `times` calls, as for a folder that is still in use."""
        real, calls = getattr(*{"os.rmdir": (os, "rmdir"), "shutil.rmtree": (shutil, "rmtree")}[name]), []

        def remove(path, *a, **kw):
            calls.append(path)
            if len(calls) > times:
                return real(path, *a, **kw)
            if name == "os.rmdir":
                raise PermissionError(13, "in use")
        return mock.patch("lacore.jobs." + name, remove), calls

    def test_an_empty_folder_that_is_in_use_for_a_moment_is_removed(self):
        jid, path = self.job(1)
        patch, calls = self.in_use("os.rmdir", 2)
        with patch:
            rec = self.jm.status(jid)
        self.assertEqual((rec["workdir_state"], len(calls), os.path.exists(path)), ("removed", 3, False))
        self.assertNotIn("leftover", rec)

    def test_a_folder_that_stays_in_use_is_given_up_after_the_wait(self):
        jid, path = self.job(1)
        patch, calls = self.in_use("os.rmdir", 10 ** 9)
        start = time.monotonic()
        with patch:
            rec = self.jm.status(jid)
            took, tries = time.monotonic() - start, len(calls)
            self.jm.status(jid)                                             # the state is on record: no second wait
        self.assertEqual((rec["workdir_state"], rec["leftover"]["files"], len(calls)), ("busy", 0, tries))
        self.assertGreater(tries, 1)
        self.assertGreaterEqual(took, 0.3)

    def test_a_folder_with_files_is_not_waited_for_and_loses_nothing(self):
        jid, path = self.job(1, {"a": 1})
        with mock.patch("lacore.jobs.os.rmdir") as rmdir, mock.patch("lacore.jobs.shutil.rmtree") as rmtree:
            self.assertEqual(self.jm.status(jid)["workdir_state"], "kept")
        self.assertEqual((rmdir.called, rmtree.called, os.listdir(path)), (False, False, ["a"]))

    def test_cleaning_a_folder_that_is_in_use_for_a_moment_works_the_first_time(self):
        jid, path = self.job(1, {"a": 1})
        self.jm.status(jid)
        patch, calls = self.in_use("shutil.rmtree", 2)
        with patch:
            self.assertTrue(self.jm.clean_workdir(jid))
        self.assertEqual((len(calls), os.path.exists(path), self.jm._load(jid)["leftover"]["removed_files"]), (3, False, 1))

    def test_a_busy_folder_is_removed_on_request_and_only_then(self):
        jid, path = self.job(1, busy=True)
        self.jm.status(jid)
        self.totals()
        self.assertTrue(os.path.isdir(path))                                # looking at it removes nothing
        self.assertFalse(self.jm.clean_workdir(jid, "someone else"))
        self.assertTrue(os.path.isdir(path))
        self.assertTrue(self.jm.clean_workdir(jid, "t"))
        rec = self.jm.status(jid)
        self.assertEqual((rec["workdir_state"], rec["leftover"]["files"], rec["leftover"]["removed_files"]), ("removed", 0, 0))
        self.assertFalse(os.path.exists(path))
        self.assertFalse(self.jm.clean_workdir(jid))                        # nothing left to remove
        self.assertEqual((self.totals()["folders"], self.totals()["gone"]), (0, 0))

    def test_a_job_that_made_only_empty_subfolders_is_busy_and_can_be_cleaned(self):
        jid, path = self.job(1)
        os.makedirs(os.path.join(path, "a", "b"))
        rec = self.jm.status(jid)
        self.assertEqual((rec["workdir_state"], rec["leftover"]["files"]), ("busy", 0))
        self.assertTrue(os.path.isdir(os.path.join(path, "a", "b")))        # not removed by itself
        self.assertEqual((self.totals()["folders"], self.totals()["busy"]), (1, 1))
        self.assertTrue(self.jm.clean_workdir(jid))
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.jm.status(jid)["workdir_state"], "removed")

    def test_a_busy_folder_that_cannot_be_removed_stays_busy_and_can_be_tried_again(self):
        jid, path = self.job(1, busy=True)
        for name in ("late", "later"):                                      # what held it wrote something after all
            with open(os.path.join(path, name), "wb") as f:
                f.write(b"z")

        def state():
            rec = self.jm._load(jid)
            return rec["workdir_state"], rec["leftover"]["files"], rec["leftover"]["removed_files"]
        with mock.patch("lacore.jobs.shutil.rmtree"):                       # nothing could be removed
            self.assertFalse(self.jm.clean_workdir(jid))
        self.assertEqual(state(), ("busy", 2, 0))
        with mock.patch("lacore.jobs.shutil.rmtree", lambda p, **k: os.unlink(os.path.join(p, "late"))):     # only a part
            self.assertFalse(self.jm.clean_workdir(jid))
        self.assertEqual(state(), ("busy", 1, 1))
        self.assertTrue(self.jm.clean_workdir(jid))
        self.assertEqual(state(), ("removed", 0, 2))
        self.assertFalse(os.path.exists(path))

    def test_files_that_came_after_the_job_ended_are_counted_as_removed(self):
        jid, path = self.job(1, busy=True)
        for name in ("late", "later"):
            with open(os.path.join(path, name), "wb") as f:
                f.write(b"z")
        self.assertTrue(self.jm.clean_workdir(jid))
        self.assertEqual(self.jm._load(jid)["leftover"]["removed_files"], 2)

    def test_the_folder_of_a_running_job_is_not_removed(self):
        jid, path = self.job(1, pid=os.getpid(), identity=process_identity(os.getpid()), workdir_state="busy")
        self.jm._path(jid, ".exit").unlink()
        self.assertFalse(self.jm.clean_workdir(jid))
        self.assertTrue(os.path.isdir(path))

    def test_a_task_sees_only_its_own(self):
        self.job(1, {"a": 10}, task="mine")
        self.job(2, {"b": 5}, task="other")
        self.assertEqual((self.totals("mine")["folders"], self.totals("mine")["bytes"]), (1, 10))
        self.assertEqual(self.totals()["folders"], 2)

    def test_what_cannot_be_looked_at_is_said_and_the_rest_still_counts(self):
        _, path = self.job(1, {"a": 10, os.path.join("locked", "b"): 5, "odd": 1})
        self.totals()
        scan, look = os.scandir, os.lstat

        def scandir(p):
            if str(p).endswith("locked"):
                raise PermissionError(13, "no")
            return scan(p)

        def lstat(p, **kw):
            if str(p).endswith("odd"):
                raise PermissionError(13, "no")
            return look(p, **kw)
        with mock.patch("lacore.jobs.os.scandir", scandir), mock.patch("lacore.jobs.os.lstat", lstat):
            self.assertEqual(self.totals(), {"folders": 1, "busy": 0, "files": 1, "bytes": 10, "unreadable": 2, "gone": 0})

    def test_links_are_not_followed(self):
        outside = os.path.join(self.d, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, "huge"), "wb") as f:
            f.write(b"x" * 5000)
        _, path = self.job(1, {"a": 10})
        link = os.path.join(path, "link")
        if os.name == "nt":                                                 # a junction needs no special rights
            import _winapi
            _winapi.CreateJunction(outside, link)
            self.addCleanup(os.rmdir, link)
        else:
            os.symlink(outside, link)
        self.assertEqual((self.totals()["files"], self.totals()["bytes"]), (1, 10))


@unittest.skipUnless(os.name == "nt", "job objects and suspended processes are Windows only")
class WindowsStartFailures(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="lacore-winfail-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.out = os.path.join(self.d, "job.out")
        self.exit = os.path.join(self.d, "job.exit")
        self.pidfile = os.path.join(self.d, "pid.txt")

    def script(self, name, body):
        path = os.path.join(self.d, name)
        with open(path, "w") as f:
            f.write(body)
        return path

    def supervise(self, sabotage, limit, command):
        """Run the real supervisor with one Windows call made to fail."""
        driver = self.script("driver.py", "import importlib.util, sys\n"
                             f"spec = importlib.util.spec_from_file_location('jr', {str(RUNNER)!r})\n"
                             "jr = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(jr)\n"
                             + sabotage + "sys.exit(jr.main(sys.argv[1:]))\n")
        sup = subprocess.Popen([PY, driver, self.out, self.exit, "100000", str(limit), self.d, *command])
        self.addCleanup(sup.kill)
        return sup

    def kill_later(self, pid):
        self.addCleanup(subprocess.run, ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)

    def test_a_failed_job_object_assignment_still_stops_the_grandchild(self):
        tree = self.script("tree.py", "import subprocess, sys, time\n"
                           "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
                           f"open({self.pidfile!r}, 'w').write(str(p.pid))\ntime.sleep(120)\n")
        sup = self.supervise("jr._WinJob.adopt = lambda self, proc: False\n", 5, [PY, tree])     # the job stays empty
        grandchild = int(wait_for(lambda: os.path.exists(self.pidfile) and pathlib.Path(self.pidfile).read_text().strip()
                                  or None))
        self.kill_later(grandchild)
        wait_for(lambda: os.path.exists(self.exit), 30)
        wait_for(lambda: process_identity(grandchild) is None, 20)
        sup.wait(timeout=30)
        self.assertIn("could not be put into a job object", pathlib.Path(self.out).read_text())

    def test_a_command_that_cannot_be_resumed_is_killed_and_reported_as_not_started(self):
        sabotage = ("import types\nreal_init = jr._WinJob.__init__\n"
                    "def init(self):\n    real_init(self)\n"
                    "    self.nt = types.SimpleNamespace(NtResumeProcess=lambda handle: -1073741790)\n"
                    "jr._WinJob.__init__ = init\n"
                    "real = jr.subprocess.Popen\n"
                    "class Spy(real):\n    def __init__(self, *a, **k):\n        super().__init__(*a, **k)\n"
                    f"        open({self.pidfile!r}, 'w').write(str(self.pid))\n"
                    "jr.subprocess.Popen = Spy\n")
        sup = self.supervise(sabotage, 8, [PY, "-c", "print('ran')"])
        sup.wait(timeout=60)
        pid = int(pathlib.Path(self.pidfile).read_text())
        self.kill_later(pid)
        self.assertEqual(pathlib.Path(self.exit).read_text(), "127")
        self.assertIn("could not start: the process could not be resumed", pathlib.Path(self.out).read_text())
        self.assertIsNone(process_identity(pid), "the suspended process was left behind")

    def test_a_supervisor_that_cannot_be_resumed_is_killed_and_the_start_fails(self):
        import ctypes
        import types
        real_dll, real_popen, started = ctypes.WinDLL, subprocess.Popen, []

        class Spy(real_popen):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                if "_jobrunner" in str(a[0]):
                    started.append(self)

        def dll(name, *a, **k):
            if name != "ntdll":
                return real_dll(name, *a, **k)
            return types.SimpleNamespace(NtResumeProcess=lambda handle: -1073741790)

        root = os.path.join(self.d, "work")
        os.mkdir(root)
        jm = JobManager(self.d, CommandPolicy([CommandRule(PY, lambda a: True, readonly=False)]), workdir_root=root)
        self.addCleanup(lambda: [p.kill() for p in started])               # even when an assertion below fails
        with mock.patch.object(ctypes, "WinDLL", dll), mock.patch("lacore.jobs.subprocess.Popen", Spy):
            with self.assertRaises(RuntimeError):
                jm.start([PY, "-c", "pass"])
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].poll(), "the suspended supervisor was left behind")
        self.assertEqual(os.listdir(root), [])
        self.assertEqual(list(jm.dir.iterdir()), [])


def jobs_describe(rec):
    from lacore.jobs import _describe
    return _describe(rec)


if __name__ == "__main__":
    unittest.main()
