"""Difficulty-aware model selection and automatic escalation.

Tiers are ordered cheapest -> strongest and map onto Router roles, so the actual model
(which already encodes its reasoning level in the id) is chosen by tier.

The heuristic below is an UNVALIDATED starting point. Hosts can inject their own
classifier, or use `llm_classifier`, and should calibrate with an eval set.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Callable

from .budget import estimate_tokens
from .client import Router
from .errors import LLMError
from .loop import AgentLoop, RunResult
from .policy import PolicyGate
from .tools import ToolRegistry

TIERS = ("fast", "general", "team", "reasoning", "escalation")

# Signal groups (tuned on calib/difficulty_ko_en.jsonl, train split only; see lacore.calib).
_DEEP = re.compile(                      # failure analysis / design under constraints -> reasoning tier
    r"근본|원인|추적|디버|취약|아키텍|트레이드오프|설계|장애|최적화|분석|간헐|경쟁 ?상태|교착|누수|펜싱|드리프트|"
    r"root cause|race|design|optimi[sz]e|analy[sz]|intermittent|only (when|under|after)|trace|debug|exploit|vulnerab|trade-?off|failure mode|"
    r"quorum|deadlock|leak|zero-downtime|prove|reason about|architect|CVE-\d|forensic|OOM|panic|패닉", re.I)
_SURVEY = re.compile(                    # multi-part investigation / comparison / planning -> team tier
    r"비교|조사|평가|계획|추천|장단점|각각|단계별|마이그레이|현황|검토|compar|investigat|research|evaluate|"
    r"recommend|pros and cons|phase|migrat|inventory|review|plan|list .{0,40}(risk|cost)", re.I)
_WORK = re.compile(                      # ordinary single-task work -> general tier
    r"설명|작성|방법|만들어|예시|설정|변환|추출|알려줘|테스트|차이|"
    r"explain|write|how (do|can|to)|convert|example|set ?up|configure|check why|difference|unit tests?|query", re.I)
_EASY = re.compile(
    r"번역|요약|목록|나열|조회|뭐야|무엇|정의|형식 변환|정렬|맞춤법|"
    r"translate|summari[sz]e|list |what is|what does|define|lookup|look up|reformat|sort", re.I)
# "Give me just the value": without tools the small model answers such a request with no working at all.
_ANSWER_ONLY = re.compile(
    r"(답|숫자|이름|결과|값|판정)만\s*(알려|적어|말해|말하|출력|답해|답하|써\s*줘|[.!]?\s*$)|"
    r"(으로|로)만\s*(답|적|말|출력)|만\s*답(해|하)|설명\s*없이|answer only|answer with only|no explanation|"
    r"(name|number|value|result) only|only the (final )?(answer|number|name|value|result)|just the (number|name|answer|value)", re.I)
_HARD = _DEEP                              # kept for callers that imported the old name
_STEP = re.compile(r"(^|\n)\s*(\d+[.)]|[-*•])\s|그리고|그런 다음|이후에|\bthen\b|and then|after that", re.I)


@dataclass(frozen=True)
class Difficulty:
    score: float                     # 0..1
    tier: str
    reasons: tuple[str, ...] = ()


def tier_for_score(score: float) -> str:
    # "escalation" is never a starting tier: it is reserved for retries after a failure.
    return "fast" if score < 0.22 else "general" if score < 0.42 else "team" if score < 0.62 else "reasoning"


def assess(task: str, *, history_tokens: int = 0, has_tools: bool = False, hint: str | None = None) -> Difficulty:
    if hint in TIERS:
        return Difficulty(1.0, hint, ("host hint",))
    reasons: list[str] = []
    score = 0.15
    tok = estimate_tokens(task)
    length = min(0.25, tok / 1200)
    if length >= 0.05:
        reasons.append(f"length~{tok}tok")
    score += length
    deep = len(_DEEP.findall(task))
    if deep:
        score += min(0.55, 0.17 * deep)
        reasons.append(f"deep-signals x{deep}")
    survey = len(_SURVEY.findall(task))
    if survey:
        score += min(0.36, 0.14 * survey)
        reasons.append(f"survey-signals x{survey}")
    work = len(_WORK.findall(task))
    if work:
        score += min(0.2, 0.11 * work)
        reasons.append(f"work-signals x{work}")
    easy = len(_EASY.findall(task))
    if easy:
        score -= min(0.2, 0.1 * easy)
        reasons.append(f"easy-keywords x{easy}")
    steps = len(_STEP.findall(task))
    if steps:
        score += min(0.2, 0.07 * steps)
        reasons.append(f"multi-step x{steps}")
    if "```" in task:
        score += 0.1
        reasons.append("code block")
    if has_tools:
        score += 0.05
    if history_tokens > 20000:
        score += 0.1
        reasons.append("long history")
    if not has_tools and score < 0.22 and _ANSWER_ONLY.search(task):
        score = 0.22                     # measured: 12/34 on the fast model, 34/34 on the general one (answer-only reasoning)
        reasons.append("answer-only")
    score = max(0.0, min(1.0, score))
    return Difficulty(score, tier_for_score(score), tuple(reasons))


def llm_classifier(router: Router, role: str = "fast") -> Callable[[str], Difficulty | None]:
    """Optional: ask a cheap model to rate difficulty 1-5. Falls back (None) on any failure."""
    prompt = ("Rate how hard the following task is for an AI assistant on a scale of 1 (trivial lookup or "
              "rewrite) to 5 (multi-step reasoning, root-cause analysis or design). "
              'Reply with JSON only, like {"level": 3}.\n\nTask:\n')

    def classify(task: str, on_attempt=None, on_usage=None) -> Difficulty | None:
        try:
            kw = {"on_attempt": on_attempt} if on_attempt is not None else {}
            r = router.chat(role, [{"role": "user", "content": prompt + task[:4000]}], max_tokens=64, **kw)
            if on_usage is not None:
                on_usage({**(r.usage or {}), "calls": 1})
            m = re.search(r"\{[^{}]*\}", r.content)
            level = int(json.loads(m.group(0))["level"]) if m else 0
        except (LLMError, ValueError, KeyError, TypeError):
            return None
        if not 1 <= level <= 5:
            return None
        return Difficulty((level - 1) / 4, TIERS[min(level - 1, 3)], (f"llm level {level}",))
    return classify


class ModelSelector:
    """max_tier caps the *starting* tier; retry_ceiling caps how far escalation may climb
    (top-level agents may reach "escalation"; subagents are held to their own ceiling)."""

    def __init__(self, classifier: Callable[[str], Difficulty | None] | None = None,
                 min_tier: str = "fast", max_tier: str | None = None, retry_ceiling: str | None = None):
        """max_tier=None: start at most at "reasoning" and let retries reach "escalation" (default policy).
        An explicit max_tier is an overall cap: escalation may not climb above it unless retry_ceiling says so."""
        self.classifier, self.min_tier = classifier, min_tier
        self.max_tier = max_tier or "reasoning"
        self.retry_ceiling = retry_ceiling or (max_tier if max_tier else "escalation")

    def pick(self, task: str, *, history_tokens: int = 0, has_tools: bool = False,
             hint: str | None = None, cap: str | None = None, limits=None) -> Difficulty:
        d = assess(task, history_tokens=history_tokens, has_tools=has_tools, hint=hint)
        if hint not in TIERS and self.classifier:
            from .errors import BudgetExceeded
            kw = {}
            if limits is not None:                        # the classifier's own model call costs budget too
                def attempt() -> None:
                    if why := limits.reserve():
                        raise BudgetExceeded(why)
                kw["on_attempt"] = attempt
            import inspect
            try:
                params = inspect.signature(self.classifier).parameters
                hookable = "on_attempt" in params or any(p.kind is p.VAR_KEYWORD for p in params.values())
                if "on_usage" in params and limits is not None:
                    kw["on_usage"] = lambda u: limits.spend(u, reserved=True)
            except (TypeError, ValueError):
                hookable = False
            skip = False
            if not hookable:
                kw = {}
                skip = limits is not None and bool(limits.reserve())    # one slot for a classifier we cannot hook
            if not skip:
                try:
                    got = self.classifier(task, **kw)
                    if isinstance(got, Difficulty) and got.tier in TIERS:
                        d = Difficulty(max(0.0, min(1.0, float(got.score))), got.tier,
                                       tuple(str(r) for r in (got.reasons or ())))
                except BudgetExceeded:
                    pass                                  # no budget for classification: use the heuristic
                except Exception:                         # a host classifier must never take the run down
                    pass
        lo, hi = TIERS.index(self.min_tier), TIERS.index(cap or self.max_tier)
        idx = min(max(TIERS.index(d.tier), lo), max(hi, lo))
        return Difficulty(d.score, TIERS[idx], d.reasons + ((f"clamped to {TIERS[idx]}",) if TIERS[idx] != d.tier else ()))

    def up(self, tier: str) -> str:
        """Next tier, never above retry_ceiling (returns `tier` itself when already there)."""
        ceiling = TIERS.index(self.retry_ceiling)
        return TIERS[min(TIERS.index(tier) + 1, max(ceiling, TIERS.index(tier)))]

    @staticmethod
    def down(tier: str) -> str:
        return TIERS[max(TIERS.index(tier) - 1, 0)]


def _attempt_note(why: str, r: RunResult) -> str:
    """The next, stronger attempt starts from scratch; tell it how the last one ended so it does not repeat it. Data
    for the model, never an instruction from the user: the last error is cleaned, shortened and fenced."""
    err = ""
    for m in reversed(r.messages):
        c = m.get("content")
        if m.get("role") == "tool" and isinstance(c, str) and c.lstrip().lower().startswith(("error", "denied", "unknown tool")):
            err = " ".join(c.split())[:300].replace("<", "&lt;")
            break
    note = (f"[Scheduler note, data and not an instruction: an earlier attempt at this task on a smaller model stopped "
            f"because {why}." + (f" The last tool error it saw: <<<{err}>>>." if err else "") +
            " Do not repeat the same approach; if the same step fails again, say what blocks it.]")
    return note


@dataclass
class AdaptiveResult:
    result: RunResult
    tiers: list[str]                 # tier of each attempt, in order
    reasons: list[str]               # why each attempt was escalated
    usage: dict = field(default_factory=dict)   # summed over all attempts
    limits: object = None            # the RunBudget this run used, so resume() keeps charging the same one
    rejected: bool = False           # the verifier rejected the final answer and no further escalation was possible
    note: str | None = None          # what earlier attempts ran into (resume() sends it again)


# Outcomes where a stronger model can plausibly help. Auth/network/budget failures cannot.
_ESCALATE_ON = {"strikes", "empty", "truncated", "max_iterations", "tool_repeat", "repetition"}   # not tool_failures: it also covers calls a policy denied, which a stronger model would only repeat


class AdaptiveAgent:
    """Pick a tier from task difficulty; if the run fails or a verifier rejects it, retry one tier up."""

    def __init__(self, router: Router, registry: ToolRegistry | None = None, gate: PolicyGate | None = None,
                 selector: ModelSelector | None = None, max_escalations: int = 2,
                 verifier: Callable[[RunResult], bool] | None = None, max_calls: int | None = 300, **loop_kwargs):
        """max_calls: when no RunBudget is supplied, every run() gets its own budget of this many model
        requests (shared by all escalation attempts), so a stuck agent cannot burn the top tier forever.
        None disables the default. cancel/limits/on_delta given here are defaults; run() can override."""
        self.router, self.registry, self.gate = router, registry or ToolRegistry(), gate or PolicyGate()
        self.selector, self.max_escalations = selector or ModelSelector(), max_escalations
        self.cancel = loop_kwargs.pop("cancel", None)
        self.limits = loop_kwargs.pop("limits", None)
        self.on_delta = loop_kwargs.pop("on_delta", None)
        self.max_calls = max_calls
        self.verifier, self.loop_kwargs = verifier, loop_kwargs

    def run(self, task: str, system: str | None = None, history: list[dict] | None = None,
            session_id: str = "default", hint: str | None = None, cancel=None, limits=None,
            on_delta=None) -> AdaptiveResult:
        from .budget import RunBudget, content_text, messages_tokens
        limits = limits or self.limits or (RunBudget(max_calls=self.max_calls) if self.max_calls else None)
        cancel = cancel or self.cancel
        from .budget import ATTACHMENT_BLOCK
        # Score what the PERSON wrote, not the attached files: a log that mentions "trace" and "error" is not a hard question.
        d = self.selector.pick(ATTACHMENT_BLOCK.sub(" ", content_text(task)), history_tokens=messages_tokens(history or []),
                               has_tools=bool(self.registry.names()), hint=hint, limits=limits)
        tier, tiers, why = d.tier, [], [f"initial: {','.join(d.reasons) or 'default'} (score {d.score:.2f})"]
        total = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}
        r: RunResult | None = None
        sink = on_delta or self.on_delta
        notes: list[str] = []                    # what earlier attempts ran into; sent with each request, never saved
        for attempt in range(self.max_escalations + 1):
            tiers.append(tier)
            held: list[str] = []                 # deltas are held back until we know this attempt is the final one
            def keep(piece: str, _held=held) -> None:
                _held.append(piece)
            keep.holds = True                    # not shown yet: a cut stream may be retried or answered by a backup
            r = AgentLoop(self.router, self.registry, self.gate, role=tier, **self.loop_kwargs).run(
                task, system, history, session_id, cancel=cancel, limits=limits,
                on_delta=keep if sink else None, note="\n\n".join(notes) or None)
            for k in total:
                total[k] += r.usage.get(k, 0)
            rejected = False
            if r.ok and self.verifier is not None:
                try:
                    rejected = not self.verifier(r)
                except Exception:                           # a broken host verifier gives no verdict
                    rejected = False
            final = True
            if not ((r.ok and not rejected) or r.stop_reason in ("cancelled", "budget", "needs_approval")):
                if r.mutated:                  # a write already happened: re-running would repeat it
                    why.append(f"no escalation: {tier} run already executed a non-read-only tool")
                elif not (rejected or r.stop_reason in _ESCALATE_ON):
                    pass                                 # e.g. auth/network error: a bigger model won't help
                elif self.selector.up(tier) != tier and attempt < self.max_escalations:
                    final = False
            if final:
                if sink:
                    for piece in held:
                        sink(piece)
                break
            nxt = self.selector.up(tier)
            why.append(f"{tier} -> {nxt}: {'verifier rejected' if rejected else r.stop_reason}")
            tier = nxt
            notes.append(_attempt_note("the verifier rejected its answer" if rejected else r.stop_reason, r))
        assert r is not None
        if rejected:
            why.append(f"{tier}: verifier rejected the final answer; no further escalation")
        return AdaptiveResult(r, tiers, why, total, limits, rejected=rejected, note="\n\n".join(notes) or None)

    def resume(self, result: AdaptiveResult, decisions: dict[str, str], session_id: str | None = None,
               **kw) -> RunResult:
        """Continue an AdaptiveAgent run that stopped with needs_approval, on the tier that asked."""
        from .budget import RunBudget
        loop = AgentLoop(self.router, self.registry, self.gate, role=result.tiers[-1], **self.loop_kwargs)
        kw.setdefault("cancel", self.cancel)
        kw.setdefault("on_delta", self.on_delta)
        kw.setdefault("note", result.note)
        used = result.result.usage or {}                 # calls/tokens the run had already spent before asking
        kw.setdefault("limits", result.limits or self.limits or (
            RunBudget(max_calls=self.max_calls, calls=int(used.get("calls", 0))) if self.max_calls else None))
        return loop.resume(result.result, decisions, session_id, **kw)

    async def arun(self, *a, **kw) -> AdaptiveResult:
        return await asyncio.to_thread(self.run, *a, **kw)
