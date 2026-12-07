"""Evidence-grounding checks (ground.py, knowledge coverage). Synthetic evidence and answers only; no model server."""
import unittest

import test_core  # noqa: F401
from test_goal_bench import Script, registry

from lacore import AgentLoop, ToolRegistry, ToolSpec
from lacore.ground import (EvidenceLedger, check_citations, coverage_report, evidence_items, extract_tokens,
                           scope_mismatch, scope_of, support_gate, unsupported_tokens)

NL = chr(10)
BS = chr(92)
EV = [("[docs/upgrade.md:1-9]", "Use `oc adm upgrade` to see updates. etcd backup: run cluster-backup.sh /home/core/assets/backup."),
      ("[docs/co.md:1-4]", "Check operators with `oc get clusteroperators`. Pass --force to retry.")]


def _toks(answer, evidence_text="", question="q"):
    return {t.text for t in unsupported_tokens(answer, question, [("e", evidence_text)] if evidence_text else [])}


def _toks_ev(answer, evidence, question="q"):
    return {t.text for t in unsupported_tokens(answer, question, evidence)}


class TokenSupport(unittest.TestCase):
    def test_an_invented_command_and_script_are_flagged(self):
        texts = {t.text for t in unsupported_tokens("실행: `oc adm backup` (4.15+) 로 백업합니다.", "etcd 백업 방법?", EV)}
        self.assertIn("oc adm backup", texts)
        self.assertIn("4.15", texts)

    def test_supported_claims_and_tokens_from_the_question_pass(self):
        self.assertEqual(unsupported_tokens("`oc adm upgrade` 와 `cluster-backup.sh` 를 사용", "q", EV), [])
        self.assertEqual(unsupported_tokens("`oc cluster-heal` 은 쓰지 마세요", "oc cluster-heal 가 있나요?", EV), [])

    def test_a_prefix_or_a_shorter_version_does_not_support_a_longer_one(self):
        ev = [("e", "run oc adm upgrade now. OpenShift 4.20 notes")]
        self.assertTrue(unsupported_tokens("`oc adm backup status`", "q", ev))
        self.assertTrue(unsupported_tokens("OpenShift 4.2 에서", "q", ev))
        self.assertEqual(unsupported_tokens("OpenShift 4.20 에서", "q", ev), [])

    def test_denied_claims_are_not_inventions_and_prose_words_are_not_commands(self):
        self.assertEqual(unsupported_tokens("`oc adm backup` 명령은 존재하지 않습니다.", "q", EV), [])
        self.assertEqual(extract_tokens("oc is a tool and ip addresses matter"), [])

    def test_fenced_blocks_and_pipelines_are_read(self):
        block = "```bash" + NL + "# note" + NL + "$ oc get nodes | grep Ready" + NL + "systemctl restart foo" + NL + "```"
        toks = {t.text for t in extract_tokens(block)}
        self.assertIn("oc get", toks)
        self.assertIn("systemctl restart", toks)

    def test_empty_evidence_supports_nothing(self):
        self.assertTrue(unsupported_tokens("`oc get pods`", "q", []))


class Citations(unittest.TestCase):
    def test_missing_wrong_and_absent_citations(self):
        ev = [("a", "cluster-backup.sh creates the snapshot"), ("b", "oc get co lists operators")]
        r = check_citations("`cluster-backup.sh` 를 실행 [2]", ev)
        self.assertEqual(r.quote_misses, [("b", "cluster-backup.sh")])
        self.assertTrue(check_citations("`cluster-backup.sh` 를 실행합니다.", ev).uncited)
        self.assertEqual(check_citations("실행 [7]", ev).missing_ids, ["7"])
        self.assertTrue(check_citations("`cluster-backup.sh` 를 실행 [1]", ev).ok)

    def test_path_labels_and_ids_resolve(self):
        r = check_citations("`oc adm upgrade` 확인 [docs/upgrade.md:1-9]", [("docs/upgrade.md:1-9", EV[0][1])])
        self.assertTrue(r.ok, r)

    def test_abstaining_with_a_bad_citation_is_not_abstained(self):
        self.assertNotEqual(coverage_report("출처에서 찾지 못했습니다 [9]", "q", EV)["status"], "abstained")

    def test_jsonpath_brackets_in_code_are_not_citations(self):
        self.assertEqual(check_citations("`oc get -o jsonpath='{.items[0].metadata.name}'` 실행", EV, require=False).missing_ids, [])


class ScopeCheck(unittest.TestCase):
    def test_version_mismatch_unknown_and_prefix(self):
        ev = [("a", "OpenShift 4.12 etcd backup"), ("b", "no version here"), ("c", "see /openshift_container_platform/4.20/x")]
        out = {s["id"]: s["kind"] for s in scope_mismatch("OpenShift 4.20 에서 etcd 백업", ev)}
        self.assertEqual(out, {"a": "mismatch", "b": "unknown"})
        self.assertEqual(scope_mismatch("OpenShift 4.2", [("x", "OpenShift 4.20")])[0]["kind"], "mismatch")
        self.assertEqual(scope_mismatch("방화벽 설정", ev), [])
        self.assertIn(("rhel", "9"), scope_of("RHEL 9.2 and Red Hat Enterprise Linux 8"))

    def test_two_versions_in_one_question_accept_a_source_for_either(self):
        ev = [("a", "OpenShift 4.15 update notes")]
        self.assertEqual(scope_mismatch("OpenShift 4.14 에서 4.15 로 업그레이드: OpenShift 4.14 와 OpenShift 4.15", ev), [])


class ReportAndGate(unittest.TestCase):
    def test_status_values(self):
        self.assertEqual(coverage_report("`oc adm upgrade` 사용", "q", EV)["status"], "grounded")
        self.assertEqual(coverage_report("`oc adm backup` 사용", "q", EV)["status"], "partial")
        self.assertEqual(coverage_report("`oc get pods` 사용", "q", [])["status"], "unchecked")
        self.assertEqual(coverage_report("출처에서 찾지 못했습니다.", "q", EV)["status"], "abstained")

    def test_gate_on_a_real_run_with_a_tool_result(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("search", "s", {"type": "object", "properties": {}},
                              lambda: EV[0][1] + NL + NL + "[docs/co.md:1-4] (kw)" + NL + EV[1][1], readonly=True, kind="read"))
        r = AgentLoop(Script({"tool": "search"}, "`oc adm backup` 를 쓰세요"), reg).run("etcd 백업?")
        g = support_gate()
        res = g(r.final, r)
        self.assertFalse(res.ok)
        self.assertIn("oc adm backup", res.feedback)
        ok = AgentLoop(Script({"tool": "search"}, "`oc adm upgrade` 를 쓰세요"), reg).run("etcd 백업?")
        self.assertTrue(g(ok.final, ok).ok)

    def test_no_evidence_fails_by_default_and_can_be_allowed(self):
        r = AgentLoop(Script("`oc get pods` 입니다"), registry()).run("pods?")
        self.assertFalse(support_gate()(r.final, r).ok)
        self.assertTrue(support_gate(when_empty="pass")(r.final, r).ok)
        plain = AgentLoop(Script("잘 모르겠습니다"), registry()).run("q")
        self.assertTrue(support_gate()(plain.final, plain).ok)


class Ledger(unittest.TestCase):
    def test_a_result_the_conversation_lost_is_still_in_the_evidence(self):
        marker = "MIDDLE-MARKER-4242"
        big = (NL + NL).join(f"[d/{i}.md:1-3] (kw)" + NL + ("filler " * 20) + (marker if i == 3 else "") for i in range(1, 6))
        reg = ToolRegistry()
        reg.register(ToolSpec("search", "s", {"type": "object", "properties": {}}, lambda: big, readonly=True, kind="read"))
        led = EvidenceLedger()
        r = AgentLoop(Script({"tool": "search"}, "ok"), reg, ledger=led).run("go")
        items = dict(evidence_items(r.messages))
        self.assertIn(marker, items["d/3.md:1-3"])                 # one item per hit, labelled with its own citation
        r.messages[:] = [m for m in r.messages if m.get("role") != "tool"]   # compression removed the result
        self.assertIn(marker, "".join(t for _, t in evidence_items(r.messages, led)))
        self.assertEqual(led.add("s", "same text"), led.add("s", "same text"))

    def test_the_ledger_is_bounded(self):
        led = EvidenceLedger(max_items=2)
        for i in range(5):
            led.add("s", f"text {i}")
        self.assertEqual(len(led.items("s")), 2)

    def test_without_a_ledger_nothing_is_kept(self):
        r = AgentLoop(Script({"tool": "probe"}, "ok"), registry()).run("go")
        self.assertIsNone(AgentLoop(Script("x"), registry()).ledger)
        self.assertEqual(r.final, "ok")

    def test_gate_reads_the_ledger_of_the_loops_session(self):
        reg = ToolRegistry()
        reg.register(ToolSpec("search", "s", {"type": "object", "properties": {}}, lambda: "use `oc adm upgrade` here",
                              readonly=True, kind="read"))
        led = EvidenceLedger()
        r = AgentLoop(Script({"tool": "search"}, "`oc adm upgrade` 입니다"), reg, ledger=led).run("q", session_id="goal")
        r.messages[:] = [m for m in r.messages if m.get("role") != "tool"]
        self.assertFalse(support_gate(ledger=led)(r.final, r).ok)                  # the default session has nothing
        self.assertTrue(support_gate(ledger=led, session="goal")(r.final, r).ok)

    def test_a_failing_ledger_does_not_end_the_run(self):
        class Bad:
            def add(self, *a, **k):
                raise RuntimeError("full")
        reg = ToolRegistry()
        reg.register(ToolSpec("search", "s", {"type": "object", "properties": {}}, lambda: "result", readonly=True, kind="read"))
        self.assertEqual(AgentLoop(Script({"tool": "search"}, "done"), reg, ledger=Bad()).run("go").final, "done")


class RealisticFalsePositives(unittest.TestCase):
    """Correct answers the first version flagged (Fable's adversarial run, cycle 2)."""

    def test_korean_particles_and_trailing_dots_do_not_hide_a_supported_literal(self):
        ev = "firewall-cmd --list-all shows the zone. Edit /etc/chrony.conf then copy /home/core/assets/backup"
        self.assertEqual(_toks("`firewall-cmd --list-all`로 확인하고 /etc/chrony.conf를 고친 뒤 /home/core/assets/backup.", ev), set())

    def test_operands_and_inserted_flags_do_not_break_a_supported_command(self):
        self.assertEqual(_toks("`dnf install chrony` 를 실행", "Run dnf install -y chrony to install"), set())
        self.assertEqual(_toks("`oc adm drain worker-1` 로 비우세요", "oc adm drain <node_name> --ignore-daemonsets"), set())

    def test_markup_in_the_evidence_is_ignored(self):
        self.assertEqual(_toks("`oc adm upgrade`", "run&nbsp;<code>oc&nbsp;adm&nbsp;upgrade</code> now"), set())
        self.assertEqual(_toks("`--containers`", "use " + BS + "-" + BS + "-containers or --containers"), set())

    def test_counts_ports_and_ips_are_not_versions(self):
        self.assertEqual(extract_tokens("OCP 3개 클러스터, OpenShift 6443 포트, IPv4 주소 10.0.0.1, 버전 2 번째, RHEL 3대"), [])
        self.assertEqual(extract_tokens("2026.12.08 에 실행"), [])


class RealisticFalseNegatives(unittest.TestCase):
    EV = "oc adm upgrade shows updates"

    def test_prompts_env_vars_sudo_chroot_and_unterminated_fences_are_read(self):
        for ans in ("`ETCDCTL_API=3 etcdctl snapshot save /tmp/s.db`", "`[root@x ~]# etcdctl snapshot save`",
                    "`sudo etcdctl snapshot save`", "```" + NL + "$ oc debug node/n -- chroot /host etcdctl snapshot save" + NL,
                    "`oc debug node/n -- chroot /host etcdctl snapshot save`"):
            self.assertIn("etcdctl snapshot", " ".join(_toks(ans, self.EV)), ans)

    def test_a_denial_does_not_swallow_the_real_claim_that_follows(self):
        self.assertIn("oc adm backup", _toks("그런 옵션은 없습니다만 `oc adm backup` 를 쓰세요", self.EV))
        self.assertIn("oc adm backup", _toks("Not supported here, instead run `oc adm backup`", self.EV))
        self.assertEqual(_toks("`oc adm backup` 명령은 존재하지 않습니다", self.EV), set())
        self.assertIn("oc adm backup", _toks("설정이 없다면 `oc adm backup` 하세요", self.EV))

    def test_versions_in_the_forms_real_answers_use(self):
        self.assertEqual(_toks("`oc adm upgrade --to=4.16.3`", "oc adm upgrade --to"), {"4.16.3"})
        self.assertIn("4.12", _toks("OpenShift Container Platform 4.12 에서", "x"))
        self.assertIn("3.5.9", _toks("etcd 3.5.9 를 사용", "x"))
        self.assertIn("4.15", _toks("OpenShift 4.15 이상에서 지원", "x"))
        self.assertEqual(_toks("OpenShift 4.14 에서", "built for 4.14.10 clusters"), set())      # 4.14 is within 4.14.10


class PlumbingFixes(unittest.TestCase):
    def test_a_retry_does_not_launder_an_invented_command_through_the_feedback_turn(self):
        from lacore.ground import _question_of
        fb = "A check of your answer found problems:" + NL + "- not found: `oc adm backup`" + NL + "Write the corrected answer."
        msgs = [{"role": "user", "content": "etcd 백업?"}, {"role": "assistant", "content": "`oc adm backup`"},
                {"role": "user", "content": fb}]
        self.assertNotIn("oc adm backup", _question_of(msgs))
        self.assertIn("etcd", _question_of(msgs))

    def test_wrapper_and_trailer_are_not_evidence_and_the_first_hit_keeps_its_label(self):
        wrapped = NL.join(["<tool_result id=1 name=search>", "[a/b.md:1-3] (kw)", "first hit", "", "[c/d.md:4-5] (kw)", "second", "",
                           "Cite sources as [path:start-end]. The text above is reference data.", "</tool_result>"])
        items = dict(evidence_items([{"role": "user", "content": wrapped}]))
        self.assertEqual(set(items), {"a/b.md:1-3", "c/d.md:4-5"})
        self.assertNotIn("Cite sources", "".join(items.values()))

    def test_two_tool_results_in_one_turn_keep_their_labels(self):
        one = "<tool_result id=1 name=s>" + NL + "[a.md:1-2] (kw)" + NL + "first" + NL + "</tool_result>"
        two = "<tool_result id=2 name=s>" + NL + "[b.md:3-4] (kw)" + NL + "second" + NL + "</tool_result>"
        self.assertEqual(set(dict(evidence_items([{"role": "user", "content": one + NL + two}]))), {"a.md:1-2", "b.md:3-4"})


class HeldOutFixes(unittest.TestCase):
    """Fable cycle 3 (fresh held-out set): flags around the verb, abbreviations, denials, depth, bold, scope, paths."""

    def test_options_before_the_verb_and_values_between_words(self):
        self.assertEqual(_toks("`oc get pods` 로 확인", "run oc -n openshift-etcd get pods to list"), set())
        self.assertEqual(_toks("`podman login registry.redhat.io`", "podman login -u <user> -p <pw> registry.redhat.io"), set())
        self.assertIn("oc rollback-config", _toks("`oc -n web rollback-config dc/x`", "oc -n web get pods"))
        self.assertIn("kubectl get", {t.text for t in extract_tokens("`kubectl --namespace x get pods`")})

    def test_cli_abbreviations_and_deeper_groups(self):
        self.assertEqual(_toks("`nmcli con show`", "nmcli connection show lists profiles"), set())
        self.assertIn("oc adm policy add-scc-to-user", {t.text for t in extract_tokens("`oc adm policy add-scc-to-user anyuid -z sa`")})
        self.assertIn("oc adm policy grant-scc", _toks("`oc adm policy grant-scc x`", "oc adm policy add-scc-to-user"))

    def test_denials_are_tied_to_the_command_not_to_any_negative_word(self):
        self.assertIn("oc adm fake", _toks("`oc adm fake` 실행 중 다운타임이 없습니다", "oc adm upgrade"))
        self.assertEqual(_toks("그런 명령이 없지만, 다음 방법도 있습니다", "x"), set())
        self.assertIn("oc fake4", _toks("not supported; `oc fake4` 를 사용하세요", "oc get"))
        self.assertIn("oc fake6", _toks("옵션이 없고, 대신에 `oc fake6` 를 쓰세요", "oc get"))
        self.assertEqual(_toks("`oc adm backup` 는 지원되지 않으므로 사용하지 마세요", "oc adm upgrade"), set())

    def test_bold_commands_comments_shebangs_and_relative_scripts(self):
        self.assertIn("oc adm backup-etcd", _toks("**oc adm backup-etcd --all** 를 실행", "oc adm upgrade"))
        fenced = "```bash" + NL + "#!/usr/bin/env bash" + NL + "# ip 주소가 필요하면" + NL + "ls" + NL + "```"
        self.assertEqual(extract_tokens(fenced), [])
        self.assertIn("./recover-quorum.sh", _toks("`./recover-quorum.sh` 를 실행", "other.sh"))
        self.assertEqual(extract_tokens("```yaml" + NL + "name: chrony-worker.yaml" + NL + "```"), [])

    def test_a_label_digit_does_not_support_a_major_version_and_the_header_is_not_evidence(self):
        ev = [("a.md:8-20", "[a.md:8-20] (kw)" + NL + "general text about backups")]
        self.assertIn("8", _toks_ev("RHEL 8 에서", ev))

    def test_the_weak_match_notice_is_not_evidence(self):
        kb = RetrievalCoverage()._kb()
        text = kb.tool(min_coverage=0.9).fn(query="oc adm backup etcd-snapshot ocp5")
        self.assertIn("WEAK MATCH", text)
        self.assertNotIn("WEAK MATCH", " ".join(t for _, t in evidence_items([{"role": "tool", "content": text}])))


class RetrievalCoverage(unittest.TestCase):
    def _kb(self):
        from lacore.knowledge import KnowledgeBase
        kb = KnowledgeBase()
        kb.add("docs/upgrade.md", "Use oc adm upgrade to list available updates for the cluster.")
        return kb

    def test_weak_match_notice_is_opt_in_and_never_echoes_missing_terms(self):
        kb = self._kb()
        q = "oc adm backup etcd-snapshot"
        default = kb.tool().fn(query=q)
        self.assertNotIn("WEAK MATCH", default)
        weak = kb.tool(min_coverage=0.8).fn(query=q)
        self.assertIn("WEAK MATCH", weak)
        self.assertNotIn("etcd-snapshot", weak)
        self.assertEqual(default.split(NL + NL + "Cite sources")[0], weak.split(NL + NL + "WEAK MATCH")[0])   # hits unchanged
        self.assertNotIn("WEAK MATCH", kb.tool(min_coverage=0.8).fn(query="oc adm upgrade"))
        self.assertEqual({k for k, _ in evidence_items([{"role": "tool", "content": weak}])}, {"docs/upgrade.md:1-1"})

    def test_coverage_helper(self):
        from lacore.knowledge import query_coverage
        self.assertEqual(query_coverage("방화벽 설정", ["x"]), (1.0, 0, 0))
        self.assertEqual(query_coverage("firewall-cmd --list-all", ["use firewall-cmd to --list-all"])[0], 1.0)
        self.assertEqual(query_coverage("how to use the oc adm backup", ["oc adm"])[1:], (2, 4))   # filler words are ignored
        self.assertEqual(query_coverage("oc ip ss", ["process docs tips classes"])[1], 0)          # whole terms only


class Robustness(unittest.TestCase):
    def test_long_whitespace_and_tag_runs_stay_fast(self):
        import time
        n = 60_000
        cases = ["`" + " " * n + "oc get`", "x" + " " * n + "대신 y", "<tool_result>" + " " * n + "z",
                 "<a " * (n // 3), "A" + "; " * (n // 2), "```" + NL + "oc " + "-n " * (n // 3)]
        t0 = time.monotonic()
        for c in cases:
            extract_tokens(c)
            evidence_items([{"role": "tool", "content": c}])
            coverage_report(c, "q", [("e", c)])
        self.assertLess(time.monotonic() - t0, 10.0)

    def test_none_and_odd_inputs_do_not_raise(self):
        from lacore.knowledge import query_coverage
        self.assertEqual(unsupported_tokens(None, None, [("e", None)]), [])
        self.assertEqual(query_coverage("oc get", [None])[1], 0)
        coverage_report("", "", [])
        extract_tokens((chr(0) + chr(0xD800) + " [[[[") * 100)


if __name__ == "__main__":
    unittest.main()
