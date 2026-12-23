"""A host-defined allow-list of commands an agent may run, and the tools that run them.

The agent never writes a shell line. It sends an argument vector (argv); the host's `CommandPolicy` decides whether
that exact vector is allowed, and the tool runs it with no shell, a scrubbed environment, a time limit and a hard
stop of the whole process tree on timeout. Anything the policy cannot positively match is refused.

Two tools, because a tool's kind is fixed and `PolicyGate` lets kind "read" run without asking:
  run_command_read  kind "read",  readonly   - only rules declared `readonly=True` run through it
  run_command       kind "exec",  not readonly - only rules declared `readonly=False`; a person approves each call
Each tool refuses a vector that matches a rule of the other class, so a write rule can never run unattended.

What the policy rejects before looking at any rule: not a list of strings, empty, too many or too long arguments,
shell metacharacters (; | & $ ` < >) and line breaks or NUL in any argument, and anything shaped like a secret path
or name (.ssh, *.pem, *token*, ...). A rule names the program exactly as the model must write it (a bare name or an
absolute path) and one regular expression per argument (`fullmatch`), or a callable that returns True. Patterns are
the operator's responsibility: `-o=/some/path` style options need a pattern that pins the value.

Ideas: DeepSeek Harness defensive patterns (no inherited secret environment, unpredictable temp paths for output),
written fresh; see docs/GAP_FILL_GUIDE.md G1. No shell is ever used.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

from .redact import redact
from .tools import TREE_UNSURE, ToolSpec, _ProcessTree

SHELL_CHARS = set(";|&$`<>")
SECRET_NAME = re.compile(
    r"(?i)(\.ssh\b|\.aws\b|\.gnupg\b|\.kube\b|\.netrc\b|\.git-credentials|id_(?:rsa|dsa|ecdsa|ed25519)|\.pem$|\.key$|"
    r"\.p12$|\.pfx$|\.env$|token|secret|passw|credential|/etc/shadow|auth\.json)")
SECRET_ENV = re.compile(r"(?i)(KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|AUTH)")
OUTPUT_HEAD = 3000
OUTPUT_TAIL = 3000
POLL = 0.025                                                    # how often a running command's output size is looked at


class OutputLimitError(RuntimeError):
    """A command wrote more than the policy's `max_output` and was stopped (the message says how sure the stop is).
    What a command that is not read-only had already done is unknown."""
    outcome_unknown = True


def clean_env(env: dict | None = None) -> dict[str, str]:
    """The inherited environment without variables whose names suggest a secret (KEY, SECRET, TOKEN, PASSWORD,
    PASSWD, CREDENTIAL, AUTH). What a command needs besides PATH-style basics is the operator's call: pass `env`."""
    src = os.environ if env is None else env
    return {k: v for k, v in src.items() if not SECRET_ENV.search(k)}


@dataclass(frozen=True)
class CommandRule:
    """program: argv[0] exactly as written (bare name or absolute path). args: one regex per argument (fullmatch), or
    a callable(list[str]) -> bool for the whole argument list. rest: a regex every argument beyond `args` must match
    (omit to forbid extra arguments). readonly: True = may run unattended through run_command_read."""
    program: str
    args: "tuple[str, ...] | Callable[[list[str]], bool]" = ()
    readonly: bool = True
    max_runtime: float = 30.0
    rest: str | None = None

    def matches(self, args: list[str]) -> bool:
        if callable(self.args):
            try:
                return bool(self.args(list(args)))
            except Exception:
                return False                                     # a broken rule refuses
        if len(args) < len(self.args) or (len(args) > len(self.args) and self.rest is None):
            return False
        if not all(re.fullmatch(p, a) for p, a in zip(self.args, args)):
            return False
        return all(re.fullmatch(self.rest, a) for a in args[len(self.args):]) if self.rest is not None else True


@dataclass
class CommandPolicy:
    rules: Sequence[CommandRule] = field(default_factory=tuple)
    max_args: int = 32
    max_len: int = 400
    max_output: int = 16 << 20            # bytes a command may write before its process tree is stopped (run_checked)

    def check(self, argv) -> "tuple[bool, str, CommandRule | None]":
        """(ok, reason, rule). Not sure means no."""
        if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(a, str) for a in argv):
            return False, "argv must be a non-empty list of strings", None
        if len(argv) > self.max_args or any(len(a) > self.max_len for a in argv):
            return False, "too many or too long arguments", None
        for a in argv:
            if any(c in SHELL_CHARS for c in a):
                return False, "shell metacharacters are not allowed", None
            if "\n" in a or "\r" in a or "\x00" in a:
                return False, "line breaks and NUL are not allowed", None
            if SECRET_NAME.search(a):
                return False, "the argument looks like a secret or credential path", None
        same = [r for r in self.rules if r.program == argv[0]]
        if not same:
            return False, "program is not on the allow-list", None
        for r in same:
            if r.matches(list(argv[1:])):
                return True, "allowed", r
        return False, "arguments do not match any rule for this program", None

    def prepare(self, argv, readonly: bool | None = None) -> "tuple[list[str], dict, CommandRule]":
        """Check, then resolve the program and build the child's environment. Raises PermissionError with the reason."""
        ok, why, rule = self.check(argv)
        if not ok:
            raise PermissionError(why)
        if readonly is not None and rule.readonly != readonly:
            raise PermissionError("this command is not allowed through this tool" if readonly
                                  else "read-only commands run through run_command_read")
        env = clean_env()
        exe = rule.program if os.path.isabs(rule.program) else shutil.which(rule.program, path=env.get("PATH"))
        if not exe or not os.path.exists(exe):
            raise PermissionError("the program is not installed")
        return [exe, *argv[1:]], env, rule


def _squeeze(text: str) -> str:
    if len(text) > OUTPUT_HEAD + OUTPUT_TAIL:
        text = f"{text[:OUTPUT_HEAD]}\n[... {len(text) - OUTPUT_HEAD - OUTPUT_TAIL} characters cut ...]\n{text[-OUTPUT_TAIL:]}"
    return redact(text)


def _head_and_tail(path: str) -> "tuple[str, bool]":
    """(text, cut): the real beginning and the real end of the output file, whatever its size (the middle is never
    read). `cut` says the middle was left out and the text already says so."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size <= 4 * (OUTPUT_HEAD + OUTPUT_TAIL):
            return f.read().decode("utf-8", "replace"), False
        head = f.read(OUTPUT_HEAD * 4).decode("utf-8", "replace")
        f.seek(size - OUTPUT_TAIL * 4)
        tail = f.read().decode("utf-8", "replace")
    return f"{head[:OUTPUT_HEAD]}\n[... {size - len(head[:OUTPUT_HEAD].encode()) - len(tail[-OUTPUT_TAIL:].encode())} bytes cut ...]\n{tail[-OUTPUT_TAIL:]}", True


def run_checked(policy: CommandPolicy, argv, readonly: bool | None = None) -> str:
    """Run an allowed vector to its end and describe the result. A timeout stops the whole process tree and raises
    TimeoutError (the effect of a non-read-only command is then unknown); so does output past `policy.max_output`
    (OutputLimitError). Output goes through a private temp file whose size is looked at while the command runs."""
    exe_argv, env, rule = policy.prepare(argv, readonly)
    popen_kw = {"start_new_session": True} if os.name != "nt" else {}
    with tempfile.TemporaryDirectory(prefix="lacore-cmd-", ignore_cleanup_errors=True) as d:   # a killed child may hold the file a moment longer; that must not replace the real error
        out_path = os.path.join(d, "out")
        with open(out_path, "wb") as out:
            proc = subprocess.Popen(exe_argv, shell=False, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    env=env, cwd=d, **popen_kw)
            tree = _ProcessTree(proc.pid)
            end = time.monotonic() + rule.max_runtime
            try:
                while True:
                    try:
                        proc.wait(timeout=max(0.0, min(POLL, end - time.monotonic())))
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    size = os.path.getsize(out_path)
                    if size > policy.max_output:
                        how = tree.kill()
                        proc.kill()
                        proc.wait()
                        raise OutputLimitError(f"{'' if how == TREE_UNSURE else 'stopped: '}the output passed "
                                               f"{policy.max_output} bytes ({size} written; {how}). A command that is "
                                               f"not read-only may already have had its effect.") from None
                    if time.monotonic() >= end:
                        how = tree.kill()
                        proc.kill()
                        proc.wait()
                        raise TimeoutError(f"{'time limit reached' if how == TREE_UNSURE else 'stopped'} after "
                                           f"{rule.max_runtime:g} s ({how})") from None
            finally:
                tree.close()
        text, cut = _head_and_tail(out_path)
    return f"exit code: {proc.returncode}\n{redact(text) if cut else _squeeze(text)}".rstrip()


RUN_READ_TEXT = ("Inspect the system with an allowed read-only command (status, list, show), given as an argument list; "
                 "no shell, no pipes. Never changes anything. Programs: {programs}.")
RUN_EXEC_TEXT = ("Make a change with an allowed command (restart, install, write), given as an argument list; no shell, "
                 "no pipes. Needs a person's approval for every call, and a run that times out may already have had its "
                 "effect. Programs: {programs}.")


def command_tools(policy: CommandPolicy) -> list[ToolSpec]:
    """run_command_read (only if the policy has read-only rules) and run_command (only if it has other rules). The
    registry that holds run_command needs allow_mutating=True; PolicyGate then asks a person for every call."""
    schema = {"type": "object", "properties": {"argv": {"type": "array", "items": {"type": "string"},
                                                        "minItems": 1, "maxItems": policy.max_args}},
              "required": ["argv"], "additionalProperties": False}
    top = max((r.max_runtime for r in policy.rules), default=30.0) + 5.0
    tools: list[ToolSpec] = []

    def run_read(argv):
        return run_checked(policy, argv, readonly=True)

    def run_exec(argv):
        return run_checked(policy, argv, readonly=False)
    if any(r.readonly for r in policy.rules):
        names = ", ".join(sorted({os.path.basename(r.program) for r in policy.rules if r.readonly}))
        tools.append(ToolSpec("run_command_read", RUN_READ_TEXT.format(programs=names), schema, run_read, kind="read",
                              timeout=top))
    if any(not r.readonly for r in policy.rules):
        names = ", ".join(sorted({os.path.basename(r.program) for r in policy.rules if not r.readonly}))
        tools.append(ToolSpec("run_command", RUN_EXEC_TEXT.format(programs=names), schema, run_exec, readonly=False,
                              kind="exec", timeout=top))
    return tools
