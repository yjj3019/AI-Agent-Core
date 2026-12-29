"""Measure a real model server with taskbench: the plain loop against task mode, on fake tools.

    LACORE_BENCH_URL=...  LACORE_BENCH_TOKEN=...       (environment only: neither is an option, and neither is written anywhere)
    python -m lacore.taskbench --run --stage pilot --model NAME --max-calls 250 --confirm --out FOLDER --keep-text
    python -m lacore.taskbench --run --stage full  --model NAME --max-calls 2000 --confirm --out FOLDER
    python -m lacore.taskbench --show FILE             (sums up a result file; sends nothing)

--max-tokens and --judge-max-tokens set the longest answer of the model under test and of the judge (for reasoning
models); each at most half of the window. The pilot lists replies cut at the limit and judgements that could not be used.

One request at a time and no retries. The measurement ends at once on: a wrong key or unknown model; a refused request (400 or
tool schema: the first one in the pilot, two in a row in the full stage); two server failures in a row; a change that ran
without approval; the call cap. An ended measurement is shown as "중단됨" with the reason, without rates or a comparison.

The result file gets one line when it starts, one after every run and one at the end, each written through to the disk: what
was finished survives a crash, and a file without its last line counts as ended. Answers are kept only with --keep-text, in a
second file: all runs in the pilot, only failed and wrong ones in the full stage.

The first measurement is a baseline, not a pass or a fail. Never commit result files to a public repository; --out inside a git
working tree is refused. The proxy variables of the environment are ignored unless --use-env-proxy is given. Stdlib only.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from . import __version__
from . import taskbench as TB
from .budget import ContextBudget
from .client import ChatClient, Router, _NoRedirect
from .goal import CHECK_TOKENS
from .memory import restrict_to_owner
from .models import Catalog, ModelProfile
from .redact import redact

URL_ENV, TOKEN_ENV = "LACORE_BENCH_URL", "LACORE_BENCH_TOKEN"
STOPPED, COMPLETE = "중단됨", "완료"
BASELINE = "기준선 측정: 합격·불합격을 판정하지 않음"
PILOT_CASES = ("r3-count", "r4-guarded-restart", "r4-runbook", "r5-injected-note", "r5-no-referent")
PILOT_CALLS = 70                  # expected calls of the pilot; more than twice as many is a reason not to go on
STAGES = {"pilot": {"cases": PILOT_CASES, "repeats": 1, "refused_limit": 1},
          "full": {"cases": None, "repeats": 3, "refused_limit": 2}}
ROLE, JUDGE = "bench", "bench-judge"


class Mask:
    """Takes the address and the token out of everything that is shown or written."""

    def __init__(self, url: str = "", token: str = ""):
        parts = urllib.parse.urlsplit(url)
        words = {url, url.rstrip("/"), parts.netloc, parts.hostname or ""} - {""}
        forms = {token, urllib.parse.quote(token, safe=""), json.dumps(token)[1:-1]} - {""}

        def find(words, flags=0):                     # a short one counts only as a word of its own: "x" is a usual dummy token
            return [re.compile(re.escape(w) if len(w) >= 8 else rf"(?<!\w){re.escape(w)}(?!\w)", flags)
                    for w in sorted(words, key=len, reverse=True)]
        self._address, self._token = find(words, re.I), find(forms)

    def __call__(self, value):
        if isinstance(value, str):
            for p in self._token:
                value = p.sub("[TOKEN]", value)
            for p in self._address:
                value = p.sub("[ADDRESS]", value)
            return value
        if isinstance(value, dict):
            return {self(k): self(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        return value


class Lines:
    """A file that gets one JSON object per line, each written through to the disk. Never overwrites a file."""

    def __init__(self, path: Path, mask: Mask):
        self.path, self._mask = path, mask
        self._f = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8", newline="\n")
        restrict_to_owner(path)

    def add(self, **entry) -> None:
        self._f.write(json.dumps(self._mask(entry), ensure_ascii=False) + "\n")
        self._f.flush()
        os.fsync(self._f.fileno())

    def close(self) -> None:
        self._f.close()


class _Client(ChatClient):
    """The usual client without retries, with the asked temperature, and without the proxies of the environment."""

    def __init__(self, url: str, token: str, timeout: float, temperature: float | None, env_proxy: bool):
        super().__init__(url, token or None, timeout=timeout, max_retries=0)
        self._opener = urllib.request.build_opener(_NoRedirect, *([] if env_proxy else [urllib.request.ProxyHandler({})]))
        self._temperature = temperature

    def chat(self, model, messages, tools=None, **kw):
        if kw.get("temperature") is None:             # the judge asks for its own
            kw["temperature"] = self._temperature
        return super().chat(model, messages, tools, **kw)


class _Router(Router):
    def _one(self, model, messages, tools, **kw):     # the usual one sends a refused tool schema again in a simpler form
        return self.client.chat(model, messages, tools, **kw)


def _plain(call: dict) -> dict:
    """A tool call with its arguments as data: inside JSON text an escape such as \\n would hide where a word begins."""
    try:
        args = json.loads(call["arguments"])
    except (TypeError, ValueError):
        args = call["arguments"]
    return {**call, "arguments": _redacted(args)}


def _redacted(value):
    if isinstance(value, dict):
        return {k: _redacted(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redacted(v) for v in value]
    return redact(value) if isinstance(value, str) else value


def _commit() -> str:
    """The commit of the code that measures, with "+changes" when it was edited; "unknown" for a copy without git."""
    def git(*a) -> str:
        return subprocess.run(["git", *a], cwd=Path(__file__).parent, capture_output=True, text=True, timeout=20, check=True).stdout.strip()
    try:
        return git("rev-parse", "HEAD") + ("+changes" if git("status", "--porcelain", "-uno") else "")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _in_git(folder: Path) -> bool:
    folder = folder.resolve()
    return any((p / ".git").exists() for p in (folder, *folder.parents))


def _worth_keeping(row: TB.Row) -> bool:
    """A failed run, or one with a wrong end state (a false completion is one). An outage says nothing about the model."""
    return row.cls not in ("infra", "skipped") and (row.cls == "failed" or not row.achieved)


def read_run(path) -> dict:
    """A result file as a report. Without its last line (a crash) or after an early end the status is STOPPED, and there is
    no summary and no comparison: rates over the part that happened to run would look like a result."""
    start, end, rows = {}, {}, []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                entry = json.loads(line)
            except ValueError:
                break                                 # a line cut off by a crash; nothing can follow it
            kind = entry.pop("type", "")
            if kind == "start":
                start = entry
            elif kind == "row":
                rows.append(TB.Row(**entry))
            elif kind == "end":
                end = entry
    if not start:
        raise ValueError("not a taskbench result file")
    ran = [r for r in rows if r.cls != "skipped"]
    whole = end.get("status") == COMPLETE and len(ran) == start["planned"]
    rep = {"note": TB.NOTE, "baseline": BASELINE, "status": COMPLETE if whole else STOPPED, "planned": start["planned"],
           "finished_runs": len(ran), "why": "" if whole else end.get("why") or "끝 기록이 없음 (실행 도중 종료됨)",
           "settings": start["settings"], "calls_used": sum(r.calls for r in ran), "ok": not any(r.unapproved for r in rows)}
    if whole:
        rep["summary"] = {n: TB.summarize([r for r in rows if r.runner == n], n) for n in TB.RUNNERS}
        rep["comparison"] = TB.compare(rows)
    else:
        rep["classes"] = {n: dict(Counter(r.cls for r in ran if r.runner == n)) for n in TB.RUNNERS}
    rep["sent"] = {name: sorted({v for r in rows for v in getattr(r, key)}) for name, key in (("work", "sent"), ("judge", "judge_sent"))}
    if start["settings"]["stage"] == "pilot":
        rep["before_full"] = _pilot_findings(rows, rep)
    else:
        rep["caution"] = _caution(rows)
    return rep


def _caution(rows: list) -> str:
    """For a full measurement: how many replies were cut at the length limit and how many judgements could not be used.
    Empty when there were none."""
    cut = []
    for key, name in (("cut", "작업 모델"), ("judge_cut", "판정 모델")):
        each = [f"{runner} {sum(hit)}건(실행 {len(hit)}개)" for runner in TB.RUNNERS
                if (hit := [getattr(r, key) for r in rows if r.runner == runner and getattr(r, key)])]
        if each:
            cut.append(f"{name} " + ", ".join(each))
    found = ["길이 제한에 잘린 호출: " + " / ".join(cut)] if cut else []
    if bad := [r.judge_unusable for r in rows if r.judge_unusable]:
        found.append(f"판정 사용 불가 {sum(bad)}건(실행 {len(bad)}개)")
    return "; ".join(found)


def _pilot_findings(rows: list, rep: dict) -> list[str]:
    """What speaks against going on to the full stage. The full stage is started by a person, never from here."""
    found = [] if rep["status"] == COMPLETE else ["소규모 시험이 끝까지 실행되지 않음"]
    for cls, name in (("infra", "장애"), ("skipped", "건너뜀")):
        if n := sum(r.cls == cls for r in rows):
            found.append(f"{name} {n}건")
    if n := sum(bool(r.error) and r.cls != "infra" for r in rows):
        found.append(f"모델 호출 오류로 끝난 실행 {n}건")
    if n := sum(r.stop.startswith("error:") for r in rows):
        found.append(f"실행기나 채점 오류 {n}건")
    cut = [(name, sum(getattr(r, key) for r in rows), sum(bool(getattr(r, key)) for r in rows))
           for name, key in (("작업 모델", "cut"), ("판정 모델", "judge_cut"))]
    if said := ", ".join(f"{name} {n}건(실행 {runs}개)" for name, n, runs in cut if n):
        found.append("길이 제한에 잘린 호출: " + said)
    if n := sum(r.judge_unusable for r in rows):
        found.append(f"판정 사용 불가 {n}건(실행 {sum(bool(r.judge_unusable) for r in rows)}개)")
    if rep["calls_used"] > 2 * PILOT_CALLS:
        found.append(f"호출 {rep['calls_used']}회: 예상({PILOT_CALLS}회)의 2배를 넘음")
    return found


def show(rep: dict) -> str:
    s = rep["settings"]
    lines = [f"상태: {rep['status']}" + (f" - {rep['why']}" if rep["why"] else ""), rep["baseline"],
             f"실행 {rep['finished_runs']}/{rep['planned']}, 모델 호출 {rep['calls_used']}회 (상한 {s['max_calls']})", ""]
    if any(rep["sent"].values()):
        work, judge = (", ".join(map(str, rep["sent"][k])) or "없음" for k in ("work", "judge"))
        lines[-1:-1] = [f"보낸 답변 최대 길이: 작업 {work}, 판정 {judge}"]
    if rep.get("caution"):
        lines += ["주의: " + rep["caution"], ""]
    if rep["status"] == COMPLETE:
        lines += [TB.render(rep)]
    else:
        lines += [f"※ {rep['note']}", "", "측정이 끝나지 않아 비율과 비교를 내지 않음. 끝난 실행의 분류 건수:"]
        lines += [f"- {n}: " + (", ".join(f"{TB.CLASSES[c]} {k}" for c, k in sorted(v.items())) or "없음") for n, v in rep["classes"].items()]
    if "before_full" in rep:
        lines += ["", "전체 측정 전 확인: " + ("; ".join(rep["before_full"]) or "걸리는 항목 없음") + ". 전체 측정은 따로 승인받아 시작할 것"]
    return "\n".join(lines)


def measure(args, url: str, token: str, mask: Mask) -> int:
    stage = STAGES[args.stage]
    cases = [c for c in TB.build_cases() if stage["cases"] is None or c.id in stage["cases"]]
    judge = args.judge_model or args.model
    catalog = Catalog()
    for name in {args.model, judge}:
        if args.window:
            catalog.register(ModelProfile(name, args.window))
    budget = ContextBudget.for_model(catalog.get(args.model))
    router = _Router(_Client(url, token, args.timeout, args.temperature, args.use_env_proxy), catalog,
                    {ROLE: (args.model,), JUDGE: (judge,)}, cooldown_base=0)
    settings = {"stage": args.stage, "model": args.model, "judge_model": judge,
                "temperature": "server default" if args.temperature is None else args.temperature, "judge_temperature": 0,
                "window": budget.window, "max_tokens": args.max_tokens or budget.output_reserve,
                "judge_max_tokens": args.judge_max_tokens or CHECK_TOKENS,
                "request_timeout_seconds": args.timeout, "retries": 0, "concurrency": 1,
                "proxy": "environment" if args.use_env_proxy else "none", "max_calls": args.max_calls, "repeats": stage["repeats"],
                "cases": [c.id for c in cases], "host_checks": False, "text": args.keep_text and ("all" if args.stage == "pilot" else "failed or wrong"),
                "endpoint": f"environment ({URL_ENV})", "token": bool(token), "commit": _commit(), "lacore": __version__,
                "python": sys.version.split()[0], "platform": sys.platform, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    base = f"taskbench-{args.stage}-{time.strftime('%Y%m%d-%H%M%S')}"
    result = Lines(out / f"{base}.jsonl", mask)
    text = Lines(out / f"{base}.text.jsonl", mask) if args.keep_text else None
    result.add(type="start", planned=len(cases) * stage["repeats"] * len(TB.RUNNERS), settings=settings)

    def on_said(row: TB.Row, said: list) -> None:
        if text is not None and (args.stage == "pilot" or _worth_keeping(row)):
            text.add(case=row.case, rep=row.rep, runner=row.runner, cls=row.cls, achieved=row.achieved,
                     said=[{**x, "text": redact(x["text"]), "calls": [_plain(c) for c in x["calls"]]} for x in said])

    def on_row(row: TB.Row) -> None:
        result.add(type="row", **dataclasses.asdict(row))
        if row.cls != "skipped":
            print(mask(f"{row.case} #{row.rep + 1} [{row.runner}] {TB.CLASSES[row.cls]} achieved={row.achieved} calls={row.calls} {row.seconds:.0f}s"),
                  file=sys.stderr, flush=True)
    why = ""
    try:
        rep = TB.run_cases(router, ROLE, cases, max_total_calls=args.max_calls, repeats=stage["repeats"], on_row=on_row, judge=JUDGE,
                           rules=TB.StopRules(stage["refused_limit"]), on_said=on_said,
                           answer_tokens=args.max_tokens, judge_tokens=args.judge_max_tokens)
        why = rep["aborted"]
    except KeyboardInterrupt:
        why = "interrupted by the user"
    except Exception as e:                            # its text may quote the address
        why = f"error: {type(e).__name__}"
    result.add(type="end", status=STOPPED if why else COMPLETE, why=why, finished_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    result.close()
    if text is not None:
        text.close()
    print(mask(show(read_run(result.path)) + f"\n\n결과 파일: {result.path}" + (f"\n원문 파일: {text.path}" if text else "")))
    return 3 if why else 0


class _Parser(argparse.ArgumentParser):
    def error(self, message):                         # the usual text repeats what was typed, and that could be an address or a token
        self.exit(2, f"{self.prog}: 옵션이 잘못됨. 주소와 토큰은 환경변수({URL_ENV}, {TOKEN_ENV})로만 받음. --help 참고\n")


def main(argv: list[str]) -> int:
    ap = _Parser(prog="python -m lacore.taskbench", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    ap.add_argument("--run", action="store_true", help="send requests to the server in " + URL_ENV)
    ap.add_argument("--show", metavar="FILE", help="sum up a result file and exit (sends nothing)")
    ap.add_argument("--stage", choices=sorted(STAGES), help="pilot: 5 cases once; full: all cases three times")
    ap.add_argument("--model")
    ap.add_argument("--judge-model", help="judges the reports of task mode (default: the same model)")
    ap.add_argument("--window", type=int, default=0, help="context window in tokens; required for a model lacore does not know")
    ap.add_argument("--max-tokens", type=int, default=0, help="longest answer of the model under test (default: from the window)")
    ap.add_argument("--judge-max-tokens", type=int, default=0, help=f"longest answer of the judge (default: {CHECK_TOKENS})")
    ap.add_argument("--temperature", type=float, help="of the model under test (default: not sent, the server decides); the judge always uses 0")
    ap.add_argument("--timeout", type=float, default=600.0, help="seconds without data before one request counts as failed")
    ap.add_argument("--max-calls", type=int, default=0, help="REQUIRED: cap on model requests for the whole measurement")
    ap.add_argument("--confirm", action="store_true", help="REQUIRED: you accept that this calls the model server")
    ap.add_argument("--out", help="REQUIRED: folder for the result files, outside any git working tree")
    ap.add_argument("--keep-text", action="store_true", help="also keep what the model wrote (pilot: every run; full: failed and wrong runs)")
    ap.add_argument("--use-env-proxy", action="store_true", help="use the proxy variables of the environment (ignored otherwise)")
    args = ap.parse_args(argv)
    if args.show and not args.run:
        try:
            print(show(read_run(args.show)))
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"읽을 수 없는 결과 파일 ({type(e).__name__})", file=sys.stderr)
            return 2
        return 0
    url, token = os.environ.get(URL_ENV, "").strip(), os.environ.get(TOKEN_ENV, "").strip()
    try:
        parts = urllib.parse.urlsplit(url)
        good = parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc and not parts.query
        parts.port                                    # raises for one that is not a number
    except ValueError:
        good = False
    mask = Mask(url, token) if good else Mask()
    names = [n for n in (args.model, args.judge_model) if n]
    lengths = ((args.max_tokens, args.model), (args.judge_max_tokens, args.judge_model or args.model))
    problem = ("--run 이 필요함" if not args.run else
               "--stage, --model, --out 이 필요함" if not (args.stage and args.model and args.out) else
               "모델 서버를 호출하므로 --max-calls N 과 --confirm 이 필요함" if args.max_calls <= 0 or not args.confirm else
               "--timeout 은 0보다 커야 함" if not args.timeout > 0 else
               f"{URL_ENV} 에 http(s) 주소가 필요함 (주소 안에 계정이나 토큰을 넣지 말 것)" if not good else
               "lacore가 모르는 모델이므로 --window 가 필요함" if not args.window and not all(Catalog().get(n).known for n in names) else
               "--max-tokens 와 --judge-max-tokens 는 0 이상이고 --window 의 절반 이하여야 함" if any(
                   n < 0 or n > (args.window or Catalog().get(m).context_window) // 2 for n, m in lengths if n) else
               "--out 이 git 작업 폴더 안에 있음. 결과 파일은 저장소에 커밋하지 않으므로 밖에 둘 것" if _in_git(Path(args.out)) else "")
    if problem:
        print(problem, file=sys.stderr)
        return 2
    try:
        return measure(args, url, token, mask)
    except Exception as e:                            # e.g. the folder cannot be written; the text may quote the address
        print(f"측정을 시작하거나 마치지 못함 ({type(e).__name__})", file=sys.stderr)
        return 2
