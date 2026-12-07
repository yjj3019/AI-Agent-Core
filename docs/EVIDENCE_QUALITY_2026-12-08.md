# Evidence-grounded answering: what was added (2026-12-08)

**Not shown: that answers got better.** These are deterministic checks plus an evidence record. Whether a real
model's answers improve, how often correct answers are wrongly flagged on real Korean text, and whether the
revision loop repairs or merely deletes flagged content are all unmeasured (no model server was used).

## What exists (all opt-in; defaults unchanged)
- `lacore.ground` (new): `extract_tokens`, `unsupported_tokens`, `check_citations`, `scope_mismatch`,
  `coverage_report` (grounded / partial / abstained / unchecked), `support_gate` (a `GoalLoop` / `VerifiedAgent`
  gate), `evidence_items`, `EvidenceLedger`.
- `AgentLoop(ledger=EvidenceLedger())`: keeps every tool result per retrieved hit, even after compression.
  The ledger holds what the model SAW (results are capped to the context budget before the model gets them).
- `KnowledgeBase.tool(min_coverage=0.8)`: adds a WEAK MATCH notice when few of the query's identifiers occur
  literally in the hits. It never names the missing terms. `None` keeps the output byte-identical.
- `support_gate` already forces a revision whatever the LLM verifier says (gates run before it), so a separate
  "verify_grounded" was not built.

## How it was tuned
Three Fable rounds on synthetic Korean/English ops answers (cycle 2: 24 + 8 held-out cases; cycle 3: 20 fresh).
Round-3 baseline on fresh data: 7 of 12 correct answers flagged, 5 of 8 inventions missed. The round-3 fixes were
prototyped in memory by the reviewer (21 of 22 probe cases right) and then implemented; the final code was NOT
re-run on a fresh set, so the current rates are unknown. The sets are white-box and tiny.

## Known gaps
- Unknown binaries (anything outside `_BINARIES`, e.g. `kubeadm`, `ufw`) are not checked.
- A flag is matched anywhere in the evidence, not on the command it belongs to (a real flag of another command passes).
- Plain numeric values (`maxPods 110`) and user-chosen operands are not checked.
- A correct command that the retrieved text does not contain is reported as unsupported.
- Retrieval misses (the dominant failure in the 24-question run) are untouched.
- A pass-rate metric will count abstentions as fails; use unsupported-claim rate or correct/abstained/wrong.
