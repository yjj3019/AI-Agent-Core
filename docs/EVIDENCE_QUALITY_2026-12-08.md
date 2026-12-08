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

## 한계 항목 후속 (strict 모드) — 2026-12-08

추가 (모두 `strict=True` 로만 켜짐, 기본 동작 불변):
- 지원 안 되는 실행 파일: 셸 코드 블록의 첫 단어가 근거·질문에 없으면 `binary` 토큰으로 미지원 처리 (hard).
- 플래그 결합: 명령과 플래그가 각각 근거에 있으나 같은 문장/줄에 없으면 경고 `flag_binding`.
- 단위 값: 근거·질문에 없는 `600초`, `7대` 등은 경고 `number`.
- 경고는 `support_gate(strict=True, warnings_fail=True)` 일 때만 실패 처리.

새 보류 세트(16건, Fable 이 직접 작성·사전 라벨) 결과, 최종 코드 기준:
- 정답 8건 중 오탐: 기본 모드 1건(`OCP 4.14에서 4.15로` 범위 오판 → 수정), 바꿔 쓴 표현 2건(`chronyd.service`→수정, `2개` vs `두 파일`은 경고만).
- 지어낸 8건 중 기본 모드 4건, strict 포함 7건 탐지. 미탐: 인라인 코드 스팬의 미지원 실행 파일(`ufw ...`).
- 수정 후 같은 세트로 재측정하지 않았음. 세트가 작아(16건) 비율로 해석하면 안 됨.
- 의도적으로 미구현: 코드 스팬/굵은 글씨의 미지원 실행 파일 검사(설정 줄 오탐 위험을 측정하지 못함), 단독 단어 `kubeadm`, `-Z` 같은 짧은 플래그, 오타 피연산자.
