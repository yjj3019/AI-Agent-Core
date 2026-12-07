"""Evidence checks that need no model: are the commands, flags, paths and versions in an answer present in the
evidence the run actually retrieved, do its citations resolve, does the evidence match the product/version asked?

Everything is deterministic and opt-in (nothing is wired into AgentLoop by default). These checks find claims the
sources do not support; they do NOT show that an answer is correct, and their false-positive rate on real Korean
answers is unmeasured. A correct command that is simply absent from the retrieved text is reported as unsupported.

Evidence is what the model actually SAW: a tool result is capped to the context budget before it reaches the model
(ToolRegistry.call), and the ledger keeps that capped text, not the full output behind it. Evidence is a list of (id, text) pairs. `evidence_items(messages)` builds it from a run (one item per retrieved
hit, full text, no truncation); `EvidenceLedger` keeps the same items even after compression pruned them.
"""
from __future__ import annotations

import hashlib
import html
import re
import threading
from dataclasses import dataclass, field
from typing import Callable

from .budget import ATTACHMENT_BLOCK, content_text

Evidence = list[tuple[str, str]]

# ----------------------------------------------------------------------------- evidence items
_HIT_SPLIT = re.compile(r"\n\n(?=\[[^\[\]\n]+\] \()")


def evidence_id(text: str) -> str:
    return "e-" + hashlib.sha1(text.strip().encode("utf-8", "replace")).hexdigest()[:8]


def _hit_label(part: str) -> str | None:
    m = re.match(r"\[([^\[\]\n]+)\] \(", part)
    return m.group(1) if m else None


_WRAP_OPEN = re.compile(r"^\s*<tool_result[^>\n]*>\s*\n?")
_WRAPPED = re.compile(r"<tool_result[^>\n]*>(.*?)</tool_result>", re.S)
_TRAILER = re.compile(r"\n\nCite sources as \[path:start-end\]\..*\Z", re.S)
_WEAK = re.compile(r"\n\nWEAK MATCH: .*?(?=\n\nCite sources as|\Z)", re.S)


def _unwrap(c: str) -> str:
    """The text-protocol wrapper, the search tool's WEAK MATCH notice and its trailing instruction are not evidence.
    (No regex with a leading whitespace wildcard here: those backtrack quadratically on long whitespace runs.)"""
    s = c.rstrip()
    if s.endswith("</tool_result>"):
        s = s[:-len("</tool_result>")]
    s = _WRAP_OPEN.sub("", s, count=1)
    return _TRAILER.sub("", _WEAK.sub("", s)).strip()


def _bodies(c: str) -> list[str]:
    """One text per <tool_result> block (text protocol may carry several in one turn); else the whole content."""
    found = _WRAPPED.findall(c)
    return [_unwrap(b) for b in found] if len(found) > 1 else [_unwrap(c)]


def evidence_items(messages: list[dict], ledger: "EvidenceLedger | None" = None, session: "str | None" = "default") -> Evidence:
    """Full-text evidence of a run: tool results (split per retrieved hit and labelled with the hit's own
    [path:a-b] citation when it has one) and attached files. Nothing is shortened. Ledger items (results that
    compression removed from the messages) are appended when a ledger is given."""
    items: Evidence = []
    seen: set[str] = set()

    def add(label: str | None, text: str) -> None:
        text = text.strip()
        if not text:
            return
        key = label or evidence_id(text)
        if key in seen and (label is None):
            return
        seen.add(key)
        items.append((key, text))

    for m in messages:
        c = content_text(m.get("content"))
        if m.get("role") == "tool" or (m.get("role") == "user" and c.startswith("<tool_result ")):
            for body in _bodies(c):
                for part in _HIT_SPLIT.split(body):
                    add(_hit_label(part), part)
        elif m.get("role") == "user":
            for block in ATTACHMENT_BLOCK.findall(c):
                add(None, block)
    if ledger is not None:
        have = {t for _, t in items}
        for k, t in ledger.items(session):
            if t not in have:
                items.append((k, t))
    return items


class EvidenceLedger:
    """Keeps every tool result of a session (bounded), under a content-hash id, even after compression or the
    result vault removed it from the conversation. Use AgentLoop(ledger=...)."""

    def __init__(self, max_items: int = 500, max_chars: int = 4_000_000):
        self.max_items, self.max_chars = max_items, max_chars
        self._data: dict[tuple[str, str], str] = {}
        self._size = 0
        self._lock = threading.Lock()

    def add(self, session: str, text: str, label: str | None = None) -> str:
        """Stores a result per retrieved hit (each under its own [path:a-b] label when it has one)."""
        text = _unwrap(str(text or ""))
        parts = _HIT_SPLIT.split(text)
        if label is None and len(parts) > 1:
            ids = [self.add(session, p, _hit_label(p)) for p in parts]
            return ids[0]
        key = label or evidence_id(text)
        with self._lock:
            old = self._data.pop((session, key), None)
            if old is not None:
                self._size -= len(old)
            self._data[(session, key)] = text
            self._size += len(text)
            while self._data and (len(self._data) > self.max_items or self._size > self.max_chars):
                k = next(iter(self._data))
                self._size -= len(self._data.pop(k))
        return key

    def items(self, session: str | None = "default") -> Evidence:
        """Items of one session; session=None returns every session's (a shared ledger then gives weaker checks)."""
        with self._lock:
            return [(k[1], t) for k, t in self._data.items() if session is None or k[0] == session]


# ----------------------------------------------------------------------------- claim tokens
@dataclass(frozen=True)
class Token:
    kind: str          # command | flag | path | version
    text: str


_BINARIES = ("oc", "kubectl", "dnf", "yum", "systemctl", "journalctl", "firewall-cmd", "etcdctl", "crictl", "podman",
             "subscription-manager", "rpm", "ausearch", "sealert", "nmcli", "chronyc", "grubby", "openssl", "curl",
             "ip", "ss", "mount", "lsblk", "vgs", "lvs", "pvs", "setenforce", "getenforce", "restorecon", "semanage",
             "tuned-adm", "sosreport", "must-gather", "helm", "skopeo", "buildah", "oc-mirror", "openshift-install")
# words that name a sub-group of a CLI ("oc adm drain", "oc adm policy add-scc-to-user", "nmcli connection show"):
# the word after a group word belongs to the phrase; any other later word is an operand and is not checked.
_GROUPS = {"adm", "config", "rollout", "auth", "connection", "device", "general", "module", "image", "container",
           "pod", "port", "fcontext", "boolean", "login", "addr", "address", "route", "link", "neigh", "cluster",
           "policy", "certificate", "endpoint", "member", "alarm", "system"}
_ALIASES = {"nmcli": {"con": "connection", "c": "connection", "dev": "device", "d": "device", "mod": "modify"}}
# options that take a value: "oc -n ns get pods" has the verb after the value
_VALUE_FLAGS = {"-n", "--namespace", "--context", "--kubeconfig", "--as", "-s", "--server", "--user", "--token",
                "-u", "-p", "-c", "-l", "-o", "-f", "-H"}
_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*([^*`\n]{3,200})\*\*")
_FENCE = re.compile(r"```([^\n]*)\n(.*?)(?:```|\Z)", re.S)
_SEG = re.compile(r"\|\||&&|\||;|\s--\s|\$\(")
_WORD = re.compile(r"^[a-z][a-z0-9_.-]*$")
_LONGFLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]+", re.A)
_PATH = re.compile(r"(?<![\w./~$-])(?:~?/(?:etc|var|usr|opt|home|root|tmp|run|sys|proc|boot|srv|dev|mnt|sysroot|lib|bin|sbin)"
                   r"(?:/[\w.@%+-]*[\w@%+-])+|(?:\./|~/|\$HOME/)[\w.@%+/-]*[\w@%+-]|[\w.-]+\.(?:sh|py|service|repo|conf)\b)", re.A)
_PRODUCT_VER = (r"(?:OpenShift Container Platform|OpenShift|OCP|RHEL|Red Hat Enterprise Linux|Kubernetes|etcd|kubelet|"
                r"버전|version|v)")
_VERSION = re.compile(
    rf"{_PRODUCT_VER}\s*(\d+\.\d+(?:\.\d+)?)(?![\d])"                                   # product + dotted number
    r"|(?:RHEL|Red Hat Enterprise Linux|버전|version)\s*(\d+)(?![\d.]|\s*[대개번명])"     # major only for these
    r"|(?<![\w.])(\d+\.\d+(?:\.\d+)?)\s*(?:\+|이상|이후|부터|or later)"                   # "4.15+" / "4.15 이상"
    r"|(?<![\d.])((?!(?:19|20)\d\d\b)\d+\.\d+\.\d+)(?!\.?\d)", re.I | re.A)              # bare x.y.z (not an IP/date)
# A clause denies its command when it says so about the command/option itself ("존재하지 않습니다", "no such
# subcommand"); a bare "없습니다" only counts when the clause is about a command/option/flag ("다운타임이 없습니다" is not).
_NEG_STRONG = re.compile(r"존재하지 않|없는 (?:명령|옵션|플래그)|지원하지 않|지원되지|제공하지 않|does not exist|doesn't exist|"
                         r"there is no|no such (?!file)|not exist|is not (?:a )?(?:valid|supported|available)|"
                         r"not supported|잘못된 (?:명령|옵션|플래그)", re.I)
_NEG_WEAK = re.compile(r"없습니다|없다(?!면)|없고|없으며|없음")
_ABOUT_CMD = re.compile(r"명령|옵션|플래그|서브커맨드|command|option|flag|subcommand", re.I)
_CLAUSE_AFTER = re.compile(r"(?:니다만|지만|는데|으나|므로|으며|으니|않고|없고),?\s+|;\s*")
_CLAUSE_BEFORE = re.compile(r"[,;]\s*(?=(?:but|however|instead|so|use|run)\b)|(?<=\s)대신에?(?=\s)|(?<=\s)(?=(?:but|however|instead)\b)",
                            re.I)
_PROMPT = re.compile(r"^\s*(?:\[[^\]\n]*\]\s*[#$]|[\w.@:~/-]*[#$>])\s+")
_LEAD = re.compile(r"^(?:(?:sudo|do|then|exec|echo|time|nohup)\s+(?:-u\s+\S+\s+)?|watch(?:\s+-\w+\s+\S+)*\s+|ssh\s+\S+\s+|"
                   r"sh\s+-c\s+|[A-Za-z_]\w*=\S*\s+|chroot\s+\S+\s+|[\"'(]+)+")
_HANGUL_ANY = re.compile(r"[가-힣]")


def _denies(clause: str) -> bool:
    return bool(_NEG_STRONG.search(clause) or (_NEG_WEAK.search(clause) and _ABOUT_CMD.search(clause)))


def _clauses(sent: str) -> list[str]:
    cuts = {0, len(sent)}
    for m in _CLAUSE_AFTER.finditer(sent):
        cuts.add(m.end())
    for m in _CLAUSE_BEFORE.finditer(sent):
        cuts.update((m.start(), m.end()))
    pts = sorted(cuts)
    return [sent[a:b] for a, b in zip(pts, pts[1:]) if sent[a:b].strip()]


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?。])\s+|\n+", text or "") if s.strip()]


def _command_tokens(line: str) -> list[Token]:
    line = line.rstrip()
    if line.lstrip().startswith("#!"):                   # shebang, not a command
        return []
    line = re.sub(r"\\\s*$", "", line)
    if line.lstrip().startswith("#") and _HANGUL_ANY.search(line):        # a Korean comment, not a root prompt
        return []
    line = _PROMPT.sub("", line.strip(), count=1)
    out = []
    for seg in _SEG.split(line):
        seg = _LEAD.sub("", seg.strip())
        words = seg.split()
        if not words or words[0] not in _BINARIES:
            continue
        i = 1
        while i < len(words) and words[i].startswith("-"):        # options before the verb: oc -n ns get pods
            i += 2 if (words[i] in _VALUE_FLAGS and "=" not in words[i] and i + 1 < len(words)) else 1
        phrase = [words[0]]
        depth, taken = 1, 0
        while i < len(words) and taken < depth and taken < 4:
            w = _ALIASES.get(words[0], {}).get(words[i], words[i])
            if not _WORD.match(w) or w.startswith("-"):
                break
            phrase.append(w)
            if w in _GROUPS:
                depth = taken + 2
            taken += 1
            i += 1
        out.append(Token("command", " ".join(phrase)))
    return out


def extract_tokens(text: str) -> list[Token]:
    """Commands (from code spans, fenced blocks and bold text, so ordinary prose does not count), flags, paths and
    versions the text asserts. A clause that denies the command ("존재하지 않습니다", "does not exist") is skipped, the
    rest of its sentence is not ("없습니다만 `oc adm upgrade` 를 쓰세요" still asserts that command)."""
    text = re.sub(r"\\\r?\n[ \t]*", " ", text or "")
    out: list[Token] = []
    fences = [(m.group(1).strip().lower(), m.group(2)) for m in _FENCE.finditer(text)]
    for lang, block in fences:
        if lang in ("yaml", "yml", "json", "xml", "ini", "toml"):
            continue
        for line in block.splitlines():
            out += _command_tokens(line)
    prose = _FENCE.sub("\n", text)
    for sent in _sentences(prose):
        for clause in _clauses(sent):
            if _denies(clause):
                continue
            for m in _CODE.finditer(clause):
                out += _command_tokens(m.group(1))
            for m in _BOLD.finditer(clause):
                out += _command_tokens(m.group(1))
            out += [Token("flag", f) for f in _LONGFLAG.findall(clause)]
            out += [Token("path", p) for p in _PATH.findall(clause)]
            out += [Token("version", next(g for g in m if g)) for m in _VERSION.findall(clause) if any(m)]
    for lang, block in fences:                         # flags / paths inside fences are claims too
        body = "\n".join(ln for ln in block.splitlines() if not ln.lstrip().startswith("#"))
        out += [Token("flag", f) for f in _LONGFLAG.findall(body)]
        out += [Token("path", p) for p in _PATH.findall(body)]
    seen, uniq = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _norm(s: str) -> str:
    return " ".join(str(s or "").split()).casefold()


_TAGS = re.compile(r"</?(?:code|b|strong|em|kbd|pre|span|a|p|br)\b[^<>\n]{0,300}>", re.I)


def clean_evidence(text: str) -> str:
    """Documentation markup must not hide a literal: HTML entities and tags, backticks/asterisks, backslash-escaped
    punctuation and line continuations are removed before matching."""
    t = html.unescape(str(text or "")).replace("\u00a0", " ")
    t = re.sub(r"\\\r?\n[ \t]*", " ", t)
    t = _TAGS.sub("", t)
    t = re.sub(r"[`*]", "", t)
    t = re.sub(r"\\(?=[^\w\s])", "", t)
    return t


_HEADER = re.compile(r"^\[[^\[\]\n]+\] \([^)\n]*\)\n")
_FLAGS_BETWEEN = r"(?:\s+-{1,2}[\w-]+(?:[=\s](?!-)\S+)?)*\s+"


def _present(tok: Token, hay: str) -> bool:
    t = _norm(tok.text)
    if tok.kind == "version":
        if "." not in t:                                  # a lone number only counts next to a product word
            return re.search(rf"(?:rhel|linux|버전|version|/)\s*{re.escape(t)}(?![\d])", hay) is not None
        return re.search(rf"(?<![\d.]){re.escape(t)}(?!\d)", hay) is not None      # 4.14 is in 4.14.10; 4.2 is not in 4.20
    words = _FLAGS_BETWEEN.join(re.escape(w) for w in t.split())                    # options may sit between words
    return re.search(rf"(?<![\w-]){words}(?![\w-])", hay, re.A) is not None


def unsupported_tokens(answer: str, question: str, evidence: Evidence) -> list[Token]:
    """Tokens the answer asserts that appear neither in the question nor anywhere in the evidence.
    Matching is contiguous and boundary-aware: 'oc adm upgrade' does not support 'oc adm backup', '4.20' does
    not support '4.2'. The `[path:a-b] (why)` header of a retrieved hit is not evidence. Empty evidence supports
    nothing."""
    hay = _norm(clean_evidence("\n".join(_HEADER.sub("", str(t or "")) for _, t in evidence)))
    asked = _norm(question)
    return [t for t in extract_tokens(answer) if not _present(t, asked) and not _present(t, hay)]


# ----------------------------------------------------------------------------- citations
_LABEL = re.compile(r"\[([1-9]\d{0,2}|e-[0-9a-f]{6,}|[^\[\]\s][^\[\]\n]*?:\d+(?:-\d+)?)\]")
_QUOTE = re.compile(r"`([^`\n]{3,})`|\"([^\"\n]{4,})\"")


@dataclass
class CitationReport:
    missing_ids: list[str] = field(default_factory=list)       # cited labels that match no evidence item
    uncited: list[str] = field(default_factory=list)           # sentences with a command/path/flag but no citation
    quote_misses: list[tuple[str, str]] = field(default_factory=list)   # (label, quoted text not in that item)

    @property
    def ok(self) -> bool:
        return not (self.missing_ids or self.uncited or self.quote_misses)


def _resolve(label: str, evidence: Evidence) -> str | None:
    ids = [i for i, _ in evidence]
    if label in ids:
        return label
    if label.isdigit() and 1 <= int(label) <= len(ids):
        return ids[int(label) - 1]
    return None


def check_citations(answer: str, evidence: Evidence, require: bool = True) -> CitationReport:
    """Every cited label must resolve to an evidence item ([n] = n-th item, [e-xxxxxxxx], [path:a-b]); every
    backticked or quoted span in a cited sentence must occur in a cited item; with require=True a sentence that
    asserts a command, path or flag must carry a citation."""
    rep = CitationReport()
    text_of = dict(evidence)
    for sent in _sentences(answer):
        if _denies(sent) and not _CODE.search(sent):
            continue
        labels = _LABEL.findall(_CODE.sub(" ", sent))          # "[0]" inside a code span is a jsonpath, not a citation
        resolved = []
        for lb in labels:
            r = _resolve(lb, evidence)
            if r is None:
                rep.missing_ids.append(lb)
            else:
                resolved.append(r)
        claim = any(t.kind in ("command", "flag", "path") for t in extract_tokens(sent))
        if require and claim and not labels:
            rep.uncited.append(sent.strip()[:160])
        if resolved:
            hay = _norm(clean_evidence("\n".join(text_of[r] for r in resolved)))
            for m in _QUOTE.finditer(sent):
                q = m.group(1) or m.group(2)
                if _norm(q) not in hay:
                    rep.quote_misses.append((resolved[0], q))
    rep.missing_ids = list(dict.fromkeys(rep.missing_ids))
    return rep


# ----------------------------------------------------------------------------- product / version scope
_OCP = re.compile(r"(?:OpenShift(?: Container Platform)?|OCP|오픈시프트)\s*v?(\d+\.\d+)|openshift_container_platform/(\d+\.\d+)", re.I)
_RHEL = re.compile(r"(?:RHEL|Red Hat Enterprise Linux)\s*(\d+)(?:\.\d+)?|red_hat_enterprise_linux/(\d+)", re.I)


def scope_of(text: str) -> set[tuple[str, str]]:
    out = {("ocp", a or b) for a, b in _OCP.findall(text or "")}
    out |= {("rhel", a or b) for a, b in _RHEL.findall(text or "")}
    return out


def scope_mismatch(question: str, evidence: Evidence) -> list[dict]:
    """Evidence items about another version than the one asked. kind='mismatch' (names other versions of the same
    product only) or 'unknown' (the item states no version of that product). Nothing is reported for a product
    the question does not name with a version."""
    asked: dict[str, set[str]] = {}
    for prod, ver in scope_of(question):
        asked.setdefault(prod, set()).add(ver)
    out = []
    for eid, text in evidence:
        found = scope_of(_HEADER.sub("", str(text or "")))
        for prod, wanted in sorted(asked.items()):
            vers = {v for p, v in found if p == prod}
            label = f"{prod} {'/'.join(sorted(wanted))}"
            if not vers:
                out.append({"id": eid, "asked": label, "found": [], "kind": "unknown"})
            elif not (vers & wanted):            # "from 4.14 to 4.15": a source for either version is in scope
                out.append({"id": eid, "asked": label, "found": sorted(vers), "kind": "mismatch"})
    return out


# ----------------------------------------------------------------------------- report and gate
_ABSTAIN = re.compile(r"출처에서 찾지 못|근거를 (?:찾|확인)(?:지 못|할 수 없)|자료에서 확인되지|확인할 수 없|"
                      r"not found in the (?:sources|documents|provided)|cannot be confirmed|no (?:source|evidence)", re.I)


def coverage_report(answer: str, question: str, evidence: Evidence, require_citations: bool = False) -> dict:
    """status: grounded | partial | abstained | unchecked. 'unchecked' = the answer asserts commands/paths/flags/
    versions but there is no evidence at all to check them against."""
    toks = extract_tokens(answer)
    bad = unsupported_tokens(answer, question, evidence)
    cites = check_citations(answer, evidence, require=require_citations)
    scope = scope_mismatch(question, evidence)
    if _ABSTAIN.search(answer or "") and not bad and cites.ok:
        status = "abstained"
    elif toks and not evidence:
        status = "unchecked"
    elif bad or not cites.ok or any(s["kind"] == "mismatch" for s in scope):
        status = "partial"
    else:
        status = "grounded"
    return {"status": status, "tokens": len(toks), "unsupported": [t.__dict__ for t in bad],
            "citations": {"missing": cites.missing_ids, "uncited": cites.uncited, "quote_misses": cites.quote_misses},
            "scope": scope}


def _question_of(messages: list[dict]) -> str:
    """What the person asked: user turns minus tool results and minus text the loop itself wrote (gate feedback,
    goal continuations, folded summaries). Without this a retry would see its own complaint as 'the question'
    and an invented command named in that feedback would count as asked-for."""
    from .learn import _typed_part
    out = []
    for m in messages:
        c = content_text(m.get("content"))
        if m.get("role") == "user" and not c.startswith("<tool_result "):
            out.append(_typed_part(c))
    return "\n".join(x for x in out if x.strip())


def support_gate(require_citations: bool = False, when_empty: str = "fail", ledger: EvidenceLedger | None = None,
                 evidence_from: Callable[[list[dict]], Evidence] | None = None, session: str | None = "default",
                 question: str | None = None):
    """A GoalLoop / VerifiedAgent gate (session= must match the loop's session id, "goal" for GoalLoop). Fails an answer that asserts commands, flags, paths or versions the retrieved
    evidence does not contain (feedback names them), cites labels that resolve to nothing, or quotes text its cited
    source lacks. when_empty="fail": an answer with such claims and NO evidence at all fails (it should retrieve or
    say it could not confirm); "pass" lets it through. An answer that states it found nothing passes."""
    from .goal import GateResult

    def gate(answer: str, result) -> "GateResult":
        evidence = (evidence_from or (lambda ms: evidence_items(ms, ledger, session)))(result.messages)
        rep = coverage_report(answer, question if question is not None else _question_of(result.messages), evidence,
                              require_citations)
        if rep["status"] in ("grounded", "abstained"):
            return GateResult(True, "", "support")
        if rep["status"] == "unchecked":
            if when_empty == "pass":
                return GateResult(True, "", "support")
            return GateResult(False, "No source was consulted, yet the answer states commands, paths, flags or versions. "
                                     "Look them up with a tool, or say plainly that they are unverified.", "support")
        why = []
        if rep["unsupported"]:
            why.append("not found in any retrieved source: " + ", ".join(f"`{t['text']}`" for t in rep["unsupported"][:8]))
        c = rep["citations"]
        if c["missing"]:
            why.append("citations that match nothing retrieved: " + ", ".join(c["missing"][:5]))
        if c["quote_misses"]:
            why.append("quoted text not in the cited source: " + ", ".join(f"`{q}`" for _, q in c["quote_misses"][:5]))
        if c["uncited"]:
            why.append("claims without a citation: " + "; ".join(c["uncited"][:3]))
        for s in rep["scope"]:
            if s["kind"] == "mismatch":
                why.append(f"source {s['id']} is about {', '.join(s['found'])}, the question asks {s['asked']}")
        return GateResult(False, "Remove or correct these, or say they could not be confirmed. " + " | ".join(why), "support")
    return gate
