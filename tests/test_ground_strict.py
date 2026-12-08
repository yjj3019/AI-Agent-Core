"""strict=True grounding: unknown binaries (hard), flag binding and unit values (warnings). Synthetic data only."""
import unittest

import test_core  # noqa: F401

from lacore.ground import coverage_report, extract_tokens, soft_warnings, support_gate, unsupported_tokens

NL = chr(10)
FENCE = chr(96) * 3
EV = [("a", "Use `oc delete pod x --force` to remove a stuck pod. Check with `oc get pods`. Set timeout to 300 seconds."),
      ("b", "kubeadm is not used on OpenShift. Run `oc adm upgrade` for updates. The flag --grace-period=0 belongs to delete.")]


def sh(*lines):
    return FENCE + "bash" + NL + NL.join(lines) + NL + FENCE


class UnknownBinary(unittest.TestCase):
    def test_default_ignores_unknown_binaries(self):
        self.assertEqual(extract_tokens(sh("ufw allow 22")), [])

    def test_strict_flags_an_unknown_binary_in_a_shell_block(self):
        bad = unsupported_tokens(sh("ufw allow 22"), "방화벽?", EV, strict=True)
        self.assertEqual([(t.kind, t.text) for t in bad], [("binary", "ufw")])

    def test_binary_named_in_evidence_or_question_is_supported(self):
        self.assertEqual(unsupported_tokens(sh("kubeadm reset"), "q", EV, strict=True), [])
        self.assertEqual(unsupported_tokens(sh("ufw allow 22"), "ufw 로 열려면?", EV, strict=True), [])

    def test_common_tools_output_and_prose_spans_are_not_claims(self):
        block = sh("cat hosts | grep core", "NAME READY STATUS", "error: failed to connect", "pod/x created")
        self.assertEqual(unsupported_tokens(block, "q", EV, strict=True), [])
        self.assertEqual(unsupported_tokens("값은 `replicas 3` 입니다", "q", EV, strict=True), [])

    def test_yaml_and_comments_are_skipped(self):
        self.assertEqual(unsupported_tokens(FENCE + "yaml" + NL + "kind pod" + NL + FENCE, "q", EV, strict=True), [])
        self.assertEqual(unsupported_tokens(sh("# ufw allow 22 는 쓰지 않음"), "q", EV, strict=True), [])

    def test_known_binaries_still_use_the_phrase_check(self):
        r = coverage_report(sh("oc adm backup"), "q", EV, strict=True)
        self.assertEqual(r["status"], "partial")
        self.assertEqual(coverage_report(sh("oc get pods"), "q", EV, strict=True)["status"], "grounded")


class Warnings(unittest.TestCase):
    def test_flag_from_another_command(self):
        w = soft_warnings("`oc get pods --force` 로 지우세요", "q", EV)
        self.assertEqual([(x["kind"], x["text"]) for x in w], [("flag_binding", "oc get --force")])

    def test_flag_on_its_own_command_is_fine(self):
        self.assertEqual(soft_warnings("`oc delete pod x --force`", "q", EV), [])

    def test_flag_missing_everywhere_is_left_to_unsupported_tokens(self):
        self.assertEqual(soft_warnings("`oc get pods --bogus`", "q", EV), [])

    def test_unseen_number_with_unit(self):
        w = soft_warnings("타임아웃은 600초, 복제본은 3 replicas 입니다", "q", EV)
        self.assertEqual({x["text"] for x in w}, {"600초", "3 replicas"})

    def test_seen_numbers_and_versions_are_fine(self):
        self.assertEqual(soft_warnings("타임아웃은 300 seconds, OpenShift 4.14 에서", "q", EV), [])
        self.assertEqual(soft_warnings("복제본 3개", "복제본 3개를 만들려면?", EV), [])

    def test_numbers_in_code_blocks_are_not_checked(self):
        self.assertEqual(soft_warnings(sh("sleep 600초"), "q", EV), [])

    def test_report_carries_warnings_only_in_strict_mode(self):
        a = "`oc get pods --force` 로 지우세요"
        self.assertNotIn("warnings", coverage_report(a, "q", EV))
        self.assertEqual(len(coverage_report(a, "q", EV, strict=True)["warnings"]), 1)
        self.assertEqual(coverage_report(a, "q", EV, strict=True)["status"], "grounded")


class Gate(unittest.TestCase):
    class _R:
        messages = []

    def _gate(self, **kw):
        return support_gate(evidence_from=lambda ms: EV, question="q", **kw)

    def test_warnings_do_not_fail_by_default(self):
        self.assertTrue(self._gate(strict=True)("`oc get pods --force`", self._R()).ok)

    def test_warnings_fail_when_asked_and_are_named(self):
        res = self._gate(strict=True, warnings_fail=True)("`oc get pods --force`", self._R())
        self.assertFalse(res.ok)
        self.assertIn("oc get --force", res.feedback)

    def test_unknown_binary_fails_in_strict_only(self):
        a = sh("ufw allow 22")
        self.assertTrue(self._gate()(a, self._R()).ok)
        res = self._gate(strict=True)(a, self._R())
        self.assertFalse(res.ok)
        self.assertIn("ufw", res.feedback)


if __name__ == "__main__":
    unittest.main()


class HeldOutFixes(unittest.TestCase):
    def test_bare_target_version_is_asked(self):
        from lacore.ground import scope_mismatch
        ev = [("x", "OpenShift 4.15 upgrade notes")]
        self.assertEqual([s for s in scope_mismatch("OCP 4.14에서 4.15로 올리려면?", ev) if s["kind"] == "mismatch"], [])
        self.assertTrue([s for s in scope_mismatch("OCP 4.14 에서", ev) if s["kind"] == "mismatch"])

    def test_service_unit_supported_by_bare_name(self):
        ev = [("e", "restart with `systemctl restart chronyd` to apply")]
        self.assertEqual(unsupported_tokens("`/etc/systemd/system/chronyd.service` 를 보세요", "q", ev)
                         and [t.text for t in unsupported_tokens("chronyd.service 를 재시작", "q", ev)], [])

    def test_more_units(self):
        w = soft_warnings("지연은 25ms, 노드는 7대", "q", [("e", "x")])
        self.assertEqual({x["text"] for x in w}, {"25ms", "7대"})
