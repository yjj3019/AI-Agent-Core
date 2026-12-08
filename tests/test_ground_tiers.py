"""Three-tier support: Lexicon (plausible vs suspect), adequacy_floor, unverified status. Synthetic data only."""
import shutil
import unittest

import test_core  # noqa: F401

from lacore.ground import Lexicon, coverage_report, support_gate

EV = [("1", "OpenShift upgrade notes: use oc adm upgrade to see updates.")]
STRONG = [("1", "etcd backup: run cluster-backup.sh on a control plane node using oc debug node.")]
Q = "etcd 백업 cluster-backup.sh 절차"


class R:
    messages = []


class Tiers(unittest.TestCase):
    def test_default_statuses_are_unchanged(self):
        self.assertEqual(coverage_report("`oc adm backup` 사용", "q", EV)["status"], "partial")
        self.assertEqual(coverage_report("`oc get pods` 사용", "q", [])["status"], "unchecked")
        r = coverage_report("`oc adm upgrade` 사용", "q", EV)
        self.assertEqual((r["status"], r["plausible"], r["adequacy"]), ("grounded", [], None))

    def test_a_known_but_unretrieved_command_is_unverified_and_an_unknown_one_is_still_partial(self):
        lex = Lexicon(["firewall-cmd --list-all --get-active-zones oc get pods"])
        ok = coverage_report("`firewall-cmd --list-all` 로 봅니다", "q", EV, lexicon=lex)
        self.assertEqual(ok["status"], "unverified")
        self.assertEqual({t["text"] for t in ok["plausible"]}, {"firewall-cmd", "--list-all"})
        bad = coverage_report("`oc adm backup` 으로 합니다", "q", EV, lexicon=lex)
        self.assertEqual(bad["status"], "partial")
        self.assertEqual([t["text"] for t in bad["suspect"]], ["oc adm backup"])

    def test_one_suspect_claim_keeps_the_whole_answer_partial(self):
        lex = Lexicon(["firewall-cmd --list-all"])
        r = coverage_report("`firewall-cmd --list-all` 후 `oc adm backup`", "q", EV, lexicon=lex)
        self.assertEqual(r["status"], "partial")

    def test_no_evidence_all_plausible_is_unverified_but_suspect_is_unchecked(self):
        lex = Lexicon(["journalctl"])
        self.assertEqual(coverage_report("`journalctl -u x`", "q", [], lexicon=lex)["status"], "unverified")
        self.assertEqual(coverage_report("`oc adm backup`", "q", [], lexicon=lex)["status"], "unchecked")

    def test_weak_retrieval_downgrades_unsupported_claims(self):
        a = "`firewall-cmd --list-all` 로 봅니다"
        q = "firewall-cmd zone nmcli bonding teaming 설정"
        self.assertEqual(coverage_report(a, q, EV)["status"], "partial")
        weak = coverage_report(a, q, EV, adequacy_floor=0.5)
        self.assertEqual(weak["status"], "unverified")
        self.assertLess(weak["adequacy"], 0.5)

    def test_adequate_retrieval_keeps_the_strict_verdict(self):
        r = coverage_report("`oc adm backup` 으로 합니다", Q, STRONG, adequacy_floor=0.5)
        self.assertEqual(r["status"], "partial")
        self.assertGreaterEqual(r["adequacy"], 0.5)

    def test_weak_retrieval_does_not_hide_a_citation_problem(self):
        r = coverage_report("`firewall-cmd` 입니다 [9]", "firewall-cmd zone nmcli bonding", EV, adequacy_floor=0.9)
        self.assertEqual(r["status"], "partial")


class Gate(unittest.TestCase):
    def _gate(self, **kw):
        return support_gate(evidence_from=lambda ms: EV, question="q", **kw)

    def test_unverified_passes_with_a_note_by_default(self):
        res = self._gate(lexicon=Lexicon(["firewall-cmd --list-all"]))("`firewall-cmd --list-all`", R())
        self.assertTrue(res.ok)
        self.assertIn("firewall-cmd", res.feedback)

    def test_unverified_can_be_made_to_fail(self):
        res = self._gate(lexicon=Lexicon(["firewall-cmd --list-all"]), on_unverified="fail")("`firewall-cmd --list-all`", R())
        self.assertFalse(res.ok)

    def test_a_suspect_claim_still_fails(self):
        res = self._gate(lexicon=Lexicon(["firewall-cmd --list-all"]))("`oc adm backup`", R())
        self.assertFalse(res.ok)
        self.assertIn("oc adm backup", res.feedback)


class LexiconHost(unittest.TestCase):
    def test_help_harvest_ignores_bad_names_and_missing_tools(self):
        lex = Lexicon().add_help(["rm -rf /", "no-such-tool-xyz", "", None, "../../x"])
        self.assertEqual(lex._parts, [])

    @unittest.skipUnless(shutil.which("python"), "python not on PATH")
    def test_help_harvest_reads_a_real_tool(self):
        lex = Lexicon().add_help(["python"])
        self.assertTrue(lex._parts)
        r = coverage_report("`python --version` 으로 확인", "q", EV, lexicon=lex)
        self.assertIn("--version", {t["text"] for t in r["plausible"]})


if __name__ == "__main__":
    unittest.main()


class QuoteFalsePositives(unittest.TestCase):
    EVID = [("1", "Use oc adm upgrade to see updates.")]

    def test_a_suggested_command_found_in_no_source_is_not_a_quote_miss(self):
        from lacore.ground import check_citations
        self.assertEqual(check_citations("`firewall-cmd --list-all` 로 봅니다 [1]", self.EVID).quote_misses, [])

    def test_a_korean_rendering_of_an_english_source_is_not_a_quote_miss(self):
        from lacore.ground import check_citations
        self.assertEqual(check_citations('"업데이트 목록을 확인합니다" 라고 되어 있습니다 [1]', self.EVID).quote_misses, [])

    def test_a_wrong_english_quote_is_still_a_miss(self):
        from lacore.ground import check_citations
        r = check_citations('The notes say "run the backup before you upgrade the cluster" [1]', self.EVID)
        self.assertTrue(r.quote_misses)
