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
from typing import Callable, Iterable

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
_SHELL_LANGS = ("", "sh", "bash", "shell", "console", "zsh", "shell-session", "terminal")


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


# Everyday tools that are not worth checking against the evidence; any OTHER first word of a shell line is an
# "unknown binary" claim under strict=True ("kubeadm init", "ufw allow").
_COMMON = frozenset((
    "cat ls cd echo grep egrep awk sed head tail cp mv rm mkdir rmdir chmod chown chgrp tar gzip gunzip zip unzip find "
    "sort uniq wc cut tr xargs tee diff ps kill pkill df du free top htop vi vim nano less more touch ln date sleep "
    "export source set unset env printf test read exit if then else elif fi for do done while until case esac function "
    "return true false wget ssh scp rsync sudo su id whoami hostname uname dmesg python python3 pip pip3 git make docker "
    "bash sh zsh stat file which whereis type alias history watch timeout nohup basename dirname realpath readlink "
    "base64 jq yq column nl od hexdump strings lsof netstat dig nslookup ping traceroute telnet nc tcpdump pwd "
    "umount blkid fdisk reboot shutdown logout clear eval exec trap wait yes seq expr bc cmp comm paste "
    "split install groupadd useradd usermod passwd crontab at nice renice ulimit sysctl modprobe lsmod uptime vmstat "
    "iostat sar mpstat").split())


def _segments(line: str, strict: bool = False, shellish: bool = False) -> list[tuple[str, list[str], int]]:
    """(phrase, words, index of the first operand) for every command in a shell line."""
    line = line.rstrip()
    if line.lstrip().startswith("#!"):                   # shebang, not a command
        return []
    line = re.sub(r"\\\s*$", "", line)
    if line.lstrip().startswith("#") and _HANGUL_ANY.search(line):        # a Korean comment, not a root prompt
        return []
    prompted = bool(_PROMPT.match(line))
    line = _PROMPT.sub("", line.strip(), count=1)
    out = []
    for seg in _SEG.split(line):
        seg = _LEAD.sub("", seg.strip())
        words = seg.split()
        if not words:
            continue
        if words[0] not in _BINARIES:
            if (strict and (shellish or prompted) and words[0] not in _COMMON and len(words) > 1
                    and re.fullmatch(r"[a-z][a-z0-9_-]{1,30}", words[0]) and re.match(r"-|[a-z]", words[1])):
                out.append((words[0], words, 1))             # unknown binary: the name alone is the claim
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
        out.append((" ".join(phrase), words, i))
    return out


def _command_tokens(line: str, strict: bool = False, shellish: bool = False) -> list[Token]:
    return [Token("binary" if p == w[0] and w[0] not in _BINARIES else "command", p) for p, w, _ in _segments(line, strict, shellish)]


def extract_tokens(text: str, strict: bool = False) -> list[Token]:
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
            out += _command_tokens(line, strict, lang in _SHELL_LANGS)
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
    if tok.kind == "path" and t.endswith(".service"):                               # `systemctl restart chronyd` names it
        words = words[:-len(re.escape(".service"))] + r"(?:\.service)?"
    return re.search(rf"(?<![\w-]){words}(?![\w-])", hay, re.A) is not None


def unsupported_tokens(answer: str, question: str, evidence: Evidence, strict: bool = False) -> list[Token]:
    """Tokens the answer asserts that appear neither in the question nor anywhere in the evidence.
    Matching is contiguous and boundary-aware: 'oc adm upgrade' does not support 'oc adm backup', '4.20' does
    not support '4.2'. The `[path:a-b] (why)` header of a retrieved hit is not evidence. Empty evidence supports
    nothing."""
    hay = _norm(clean_evidence("\n".join(_HEADER.sub("", str(t or "")) for _, t in evidence)))
    asked = _norm(question)
    return [t for t in extract_tokens(answer, strict) if not _present(t, asked) and not _present(t, hay)]


# --- soft claims (strict mode): reported as warnings, they never fail a gate unless the caller asks for that
_NUMVAL = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*(%|ms|초|분|시간|일|대|Gbps|Mbps|GiB|MiB|GB|MB|Gi|Mi|개|회|replicas?|seconds?|minutes?|hours?)"
                     r"(?![\w])", re.I | re.A)


def _command_flags(text: str) -> list[tuple[str, str]]:
    """(command phrase, long flag) pairs the text writes on one command line (fences and code spans)."""
    text = re.sub(r"\\\r?\n[ \t]*", " ", text or "")
    lines = []
    for m in _FENCE.finditer(text):
        if m.group(1).strip().lower() not in ("yaml", "yml", "json", "xml", "ini", "toml"):
            lines += m.group(2).splitlines()
    lines += [m.group(1) for m in _CODE.finditer(_FENCE.sub("\n", text))]
    out = []
    for ln in lines:
        for phrase, words, _ in _segments(ln):
            out += [(phrase, f) for w in words for f in [w.split("=")[0]] if _LONGFLAG.fullmatch(f)]
    return list(dict.fromkeys(out))


def _together(cmd: Token, flag: Token, item: str) -> bool:
    """The flag and the command phrase sit in the same sentence or line of one retrieved item."""
    for part in re.split(r"\n|(?<=[.!?])\s", item):
        if _present(flag, part) and _present(cmd, part):
            return True
    return False


def soft_warnings(answer: str, question: str, evidence: Evidence) -> list[dict]:
    """Claims that are probably wrong but too often legitimate to fail an answer for:
    - flag_binding: the command and the flag each occur in the evidence, never together in one retrieved item
      ("oc get pods --force": the flag belongs to `oc delete`);
    - number: a value with a unit ("300초", "3 replicas") that neither the question nor any evidence contains."""
    items = [_norm(clean_evidence(_HEADER.sub("", str(x or "")))) for _, x in evidence]
    hay, asked = " ".join(items), _norm(question)
    out: list[dict] = []
    for phrase, flag in _command_flags(answer):
        tc, tf = Token("command", phrase), Token("flag", flag)
        if not _present(tc, hay) or not _present(tf, hay) or _present(tf, asked):
            continue                                       # missing on its own: unsupported_tokens already reports it
        if not any(_together(tc, tf, it) for it in items):
            out.append({"kind": "flag_binding", "text": f"{phrase} {flag}"})
    for m in _NUMVAL.finditer(_FENCE.sub("\n", answer or "")):
        n = m.group(1)
        if not re.search(rf"(?<![\d.]){re.escape(n)}(?![\d])", hay) and not re.search(rf"(?<![\d.]){re.escape(n)}(?![\d])", asked):
            out.append({"kind": "number", "text": m.group(0).strip()})
    seen, uniq = set(), []
    for w in out:
        if (w["kind"], w["text"]) not in seen:
            seen.add((w["kind"], w["text"]))
            uniq.append(w)
    return uniq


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
    all_hay = _norm(clean_evidence("\n".join(str(x or "") for _, x in evidence)))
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
                if (m.group(1) is not None and (len(q) < 24 or " " not in q) and _norm(q) not in all_hay
                        and extract_tokens("`" + q + "`")):
                    continue         # a short backticked span found in NO source is the answer's own suggestion: the token
                                     # layer judges it; found in another source than the cited one it is a mis-citation
                if _HANGUL_ANY.search(q) and not _HANGUL_ANY.search(hay):
                    continue         # a Korean rendering of an English source is a paraphrase, not a quotation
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
    if "ocp" in asked:                       # "OCP 4.14에서 4.15로": a bare 4.x next to a named OCP version is asked too
        asked["ocp"] |= set(re.findall(r"(?<![\d.])([45]\.\d{1,2})(?![\d.])", question or ""))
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


# ----------------------------------------------------------------------------- lexicon
class Lexicon:
    """Words that are known to exist, independent of what was retrieved for this question. A command or flag the
    answer asserts that retrieval did not return is `plausible` when it is here and `suspect` when it is not. Fill it
    from any text (documentation you hold, a man page, `--help` output) with add_text(), or from the tools installed
    on this host with add_help(): that runs `<binary> --help` (no shell, a timeout, output capped) and nothing else."""

    def __init__(self, texts: Iterable[str] = ()):
        self._parts: list[str] = []
        self.add_text(*texts)

    def add_text(self, *texts: str) -> "Lexicon":
        self._parts += [_norm(clean_evidence(str(x))) for x in texts if x]
        self._hay = None
        return self

    def add_help(self, binaries: Iterable[str], timeout: float = 5.0, max_chars: int = 200_000) -> "Lexicon":
        import subprocess
        for b in binaries:
            if not isinstance(b, str) or not re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", b):
                continue
            try:
                import shutil
                p = subprocess.Popen([shutil.which(b) or b, "--help"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL)
            except OSError:
                continue
            timer = threading.Timer(timeout, p.kill)         # a tool that hangs or floods is killed; at most max_chars are read
            timer.start()
            try:
                out = p.stdout.read(max_chars)
            except (OSError, ValueError):
                out = b""
            finally:
                timer.cancel()
                p.kill()
                p.wait()
                p.stdout.close()
            self.add_text(b + "\n" + out.decode("utf-8", "replace"))
        return self

    def has(self, tok: Token) -> bool:
        if self._hay is None:
            self._hay = " ".join(self._parts)
        return _present(tok, self._hay)


# ----------------------------------------------------------------------------- report and gate
_ABSTAIN = re.compile(r"출처에서 찾지 못|근거를 (?:찾|확인)(?:지 못|할 수 없)|자료에서 확인되지|"
                      r"not found in the (?:sources|documents|provided)|cannot be confirmed|"
                      # "제공된 자료에는 X 가 포함되어 있지 않습니다" (the way a local model really says it). The negation must
                      # follow the verb closely: "명시되어 있으며 재부팅은 필요하지 않습니다" is not a refusal.
                      r"자료\s*(?:\[\d+\]\s*)*(?:에서는|에는|에서|에도|에)[^.\n]{0,80}?(?:포함|명시|기술|언급|기재|나와|나타나|확인)"
                      r"[가-힣 ]{0,6}?(?:지 않|지 못|할 수 없|되지 않)", re.I)


def coverage_report(answer: str, question: str, evidence: Evidence, require_citations: bool = False,
                    strict: bool = False, lexicon: "Lexicon | None" = None, adequacy_floor: float | None = None) -> dict:
    """status: grounded | partial | abstained | unchecked | unverified. 'unchecked' = the answer asserts commands/paths/
    flags/versions but there is no evidence at all to check them against.
    Both options below are opt-in (None = the statuses above are exactly as before):
    lexicon: a claim that retrieval did not return but the lexicon knows is `plausible`, not `suspect`; an answer whose
        only problem is plausible claims is `unverified` (also when there is no evidence at all and every claim is
        plausible). Only suspect claims keep the answer `partial`/`unchecked`.
    adequacy_floor: when fewer than this fraction of the question's identifier terms occur in the evidence, retrieval
        is too weak to judge the answer by it: unsupported claims alone then make it `unverified`, not `partial`."""
    toks = extract_tokens(answer, strict)
    bad = unsupported_tokens(answer, question, evidence, strict)
    plausible = [t for t in bad if lexicon is not None and lexicon.has(t)]
    suspect = [t for t in bad if t not in plausible]
    adequacy = None
    if adequacy_floor is not None and evidence:
        from .knowledge import query_coverage
        frac, _found, total = query_coverage(question, [str(x or "") for _, x in evidence])
        adequacy = frac if total else None
    cites = check_citations(answer, evidence, require=require_citations)
    scope = scope_mismatch(question, evidence)
    weak = adequacy is not None and adequacy < adequacy_floor
    others = (not cites.ok) or any(s["kind"] == "mismatch" for s in scope)
    if _ABSTAIN.search(answer or "") and not bad and cites.ok:
        status = "abstained"
    elif toks and not evidence:
        status = "unverified" if (lexicon is not None and bad and not suspect) else "unchecked"
    elif (suspect and (not weak or lexicon is not None)) or others:      # a lexicon's "suspect" is not softened by weak retrieval
        status = "partial"
    elif bad:
        status = "unverified"          # only plausible claims, or weak retrieval: cannot be judged by the evidence
    else:
        status = "grounded"
    rep = {"status": status, "tokens": len(toks), "unsupported": [t.__dict__ for t in bad],
           "plausible": [t.__dict__ for t in plausible], "suspect": [t.__dict__ for t in suspect], "adequacy": adequacy,
           "citations": {"missing": cites.missing_ids, "uncited": cites.uncited, "quote_misses": cites.quote_misses},
           "scope": scope}
    if strict:
        rep["warnings"] = soft_warnings(answer, question, evidence) if evidence else []
    return rep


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
                 question: str | None = None, strict: bool = False, warnings_fail: bool = False,
                 lexicon: "Lexicon | None" = None, adequacy_floor: float | None = None, on_unverified: str = "pass"):
    """A GoalLoop / VerifiedAgent gate (session= must match the loop's session id, "goal" for GoalLoop). Fails an answer that asserts commands, flags, paths or versions the retrieved
    evidence does not contain (feedback names them), cites labels that resolve to nothing, or quotes text its cited
    source lacks. when_empty="fail": an answer with such claims and NO evidence at all fails (it should retrieve or
    say it could not confirm); "pass" lets it through. An answer that states it found nothing passes.
    strict=True also checks unknown binaries in shell blocks (hard) and reports flag-to-command binding and unit
    values as rep["warnings"]; those fail the answer only with warnings_fail=True.
    lexicon= / adequacy_floor= add the `unverified` status (see coverage_report). on_unverified="pass" lets such an
    answer through (the feedback names what could not be verified); "fail" sends it back like a partial one."""
    from .goal import GateResult

    def gate(answer: str, result) -> "GateResult":
        evidence = (evidence_from or (lambda ms: evidence_items(ms, ledger, session)))(result.messages)
        rep = coverage_report(answer, question if question is not None else _question_of(result.messages), evidence,
                              require_citations, strict, lexicon, adequacy_floor)
        warn = rep.get("warnings") or []
        if rep["status"] in ("grounded", "abstained") and not (warn and warnings_fail):
            return GateResult(True, "", "support")
        if rep["status"] == "unverified" and on_unverified == "pass":
            names = ", ".join(f"`{t['text']}`" for t in rep["unsupported"][:6])
            return GateResult(True, f"Not verifiable from the retrieved sources (retrieval was weak or the claim is known "
                                    f"but was not retrieved): {names}" if names else "", "support")
        if rep["status"] == "unchecked":
            if when_empty == "pass":
                return GateResult(True, "", "support")
            return GateResult(False, "No source was consulted, yet the answer states commands, paths, flags or versions. "
                                     "Look them up with a tool, or say plainly that they are unverified.", "support")
        why = []
        if warn and warnings_fail:
            why.append("unverified: " + ", ".join(f"`{w['text']}` ({w['kind']})" for w in warn[:6]))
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
