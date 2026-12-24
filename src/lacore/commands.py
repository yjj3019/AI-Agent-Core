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

import contextlib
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
TAIL_MARGIN = 64 << 10                                          # read more than is shown, see redacted_tail
CLEAN_WAIT = 2.0                                                # how long a folder is tried again, see until_gone
SECRET_MIN = 4                                                  # shorter values turn up in ordinary output by chance
SECRET_ANYWHERE = 8                                             # from this length on a value is also found inside a word
PLAIN_WORDS = {"true", "false", "none", "null"}                 # what a switch like AUTH_ENABLED holds: never a secret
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


def until_gone(remove: Callable[[], object], path: str) -> bool:
    """Call `remove` until `path` is gone, for at most CLEAN_WAIT seconds; says whether it is. Windows keeps the files and the
    folder of a process that was just stopped in use for a moment (0.01 to 0.2 s measured). Never raises an Exception, so it
    cannot replace the error that led here."""
    end = time.monotonic() + CLEAN_WAIT
    while True:
        with contextlib.suppress(Exception):
            remove()
        if not os.path.lexists(path):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(POLL)


@contextlib.contextmanager
def output_folder(prefix: str):
    """A private temporary folder for the output of one command, removed afterwards. It stays only if something still uses
    it after CLEAN_WAIT seconds, such as a background process the command left behind."""
    folder = tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)
    try:
        yield folder.name
    finally:
        until_gone(folder.cleanup, folder.name)


def _secret_parts(secrets: Sequence[str]) -> list[str]:
    """What to look for: every value, and each line of a value that has several (output may end its lines differently)."""
    parts = {p.strip() for s in secrets for p in (s, *s.splitlines())}
    return sorted((p for p in parts if len(p) >= SECRET_MIN and p.casefold() not in PLAIN_WORDS), key=len, reverse=True)


def _hide(text: str, parts: Sequence[str]) -> str:
    """`text` without these values. One shorter than SECRET_ANYWHERE counts only as a word of its own: "pass" must not
    break up "password=...", which `redact` recognises by that name."""
    if not parts:
        return text
    return re.sub("|".join(re.escape(p) if len(p) >= SECRET_ANYWHERE else rf"(?<![^\W_]){re.escape(p)}(?![^\W_])"
                           for p in parts), "[REDACTED]", text)


def redacted_tail(path: str, chars: int, secrets: Sequence[str] = ()) -> str:
    """The last `chars` characters of an output file, without `secrets` (values known to be secret) and without what `redact`
    recognises. Both are taken out before the text is cut to size: a cut through a value, or between a name and its value,
    would leave something that is no longer recognised."""
    parts = _secret_parts(secrets)
    with open(path, "rb") as f:
        start = max(0, os.path.getsize(path) - 4 * chars - TAIL_MARGIN)
        f.seek(start)
        text = f.read().decode("utf-8", "replace")
    if start and "\n" in text:
        text = text.split("\n", 1)[1]                               # the first line may have lost its beginning
    elif start:                                                     # one long line: drop the end of a value it starts in
        text = text.lstrip("\ufffd")
        text = text[max((n for p in parts for n in range(1, len(p)) if text.startswith(p[-n:])), default=0):]
    return redact(_hide(text, parts))[-chars:]


def run_limited(argv: Sequence[str], env: dict, cwd: str | None, limit: float | None, max_output: int, out_path: str,
                err_path: str | None = None) -> int:
    """Run a command to its end, output into files (stderr with stdout unless `err_path`), and return its exit code. Past
    `limit` seconds or `max_output` bytes the whole process tree is stopped: TimeoutError or OutputLimitError, whose text
    says how sure the stop is. Nothing waits for the output of a process the command left behind."""
    popen_kw = {"start_new_session": True} if os.name != "nt" else {}
    paths = [out_path] + ([err_path] if err_path else [])
    with open(out_path, "wb") as out, (open(err_path, "wb") if err_path else contextlib.nullcontext(subprocess.STDOUT)) as err:
        proc = subprocess.Popen(argv, shell=False, stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env, cwd=cwd,
                                **popen_kw)
        tree = _ProcessTree(proc.pid)
        end = float("inf") if limit is None else time.monotonic() + limit
        try:
            while True:
                try:
                    return proc.wait(timeout=max(0.0, min(POLL, end - time.monotonic())))
                except subprocess.TimeoutExpired:
                    pass
                size = sum(os.path.getsize(p) for p in paths)
                if size > max_output:
                    how = tree.kill()
                    raise OutputLimitError(f"{'' if how == TREE_UNSURE else 'stopped: '}the output passed "
                                           f"{max_output} bytes ({size} written; {how}). A command that is "
                                           f"not read-only may already have had its effect.") from None
                if time.monotonic() >= end:
                    how = tree.kill()
                    raise TimeoutError(f"{'time limit reached' if how == TREE_UNSURE else 'stopped'} after "
                                       f"{limit:g} s ({how})") from None
        except (OutputLimitError, TimeoutError):
            proc.kill()
            proc.wait()
            raise
        except BaseException:                                       # an interrupt: nothing else would stop it any more
            tree.kill()
            proc.kill()
            proc.wait()
            raise
        finally:
            tree.close()


def run_checked(policy: CommandPolicy, argv, readonly: bool | None = None) -> str:
    """Run an allowed vector to its end and describe the result. A timeout stops the whole process tree and raises
    TimeoutError (the effect of a non-read-only command is then unknown); so does output past `policy.max_output`
    (OutputLimitError). Output goes through a private temp file whose size is looked at while the command runs."""
    exe_argv, env, rule = policy.prepare(argv, readonly)
    with output_folder("lacore-cmd-") as d:
        out_path = os.path.join(d, "out")
        code = run_limited(exe_argv, env, d, rule.max_runtime, policy.max_output, out_path)
        text, cut = _head_and_tail(out_path)
    return f"exit code: {code}\n{redact(text) if cut else _squeeze(text)}".rstrip()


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
