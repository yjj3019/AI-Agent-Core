# 참고 저장소 3개 조사와 반영 (2026-12-09)

대상(모두 얕은 복제, 읽기 전용): `tomowang/dsh-tui` (MIT, bae321d, TypeScript 터미널 UI), `yjj3019/AI-Harness` (MIT, 4e14263, v3.0.0),
`yjj3019/skill-myway` (Apache-2.0, 8530818, v1.38.0). haiku 에이전트 6개가 영역별로 읽고(줄 번호 포함) 요약했다. 저장소 전체를 줄 단위로 읽은 것은
아니다: AI-Harness `docs/practice/*`(렌더 샘플)와 일부 상세 문서, skill-myway SKILL.md 본문은 훑기만 했다. 코드는 복사하지 않고 설계만 보고 새로 썼다.

## 1. 반영한 것 (lacore에서 빈틈을 직접 확인한 항목)
1. **`lacore.textsafe` 신설 + `ToolRegistry`가 도구 결과를 정제** (dsh-tui `sanitize.ts` 설계 참고). lacore에는 터미널 제어 시퀀스 처리가 없었다
   (grep 확인). 도구 결과나 모델 답에 ESC 시퀀스가 있으면 터미널 색·제목(OSC 0/2)·링크(OSC 8)를 바꾸거나 화면을 지울 수 있고, `ls --color`나 진행 막대는
   모델 문맥만 낭비한다.
   - `strip`: C0/C1 제어문자와 CSI·OSC·DCS 문자열을 제거(탭·개행만 유지, CRLF→LF). 끝이 닫히지 않은 문자열은 시작 부호만 지우고 본문은 남긴다.
   - `terminal_output`: SGR 색만 유지하고 `\r` 덮어쓰기를 마지막 상태로 정리(진행 막대).
   - `title`(한 줄·120자), `safe_link`(http/https/mailto만), `sanitize_deep`(딕셔너리·리스트 재귀, 변경 없으면 같은 객체).
   - `ToolRegistry(sanitize_output=True)`가 기본이다. 원문이 필요하면 `False`.
2. **`evalkit.report`가 빈 집합을 "n/a (no cases)"로 표시** (AI-Harness `evaluation-accounting`의 "분모 0이면 0이 아니라 null" 원칙). 값 자체(0.0)는
   기존 테스트가 고정하고 있어 바꾸지 않고 표시만 고쳤다.
테스트 `tests/test_webui_ref_gaps.py`에 추가(전체 16개).

## 2. 반영하지 않은 후보와 이유
| 출처 | 아이디어 | 이유 |
|---|---|---|
| AI-Harness ToolBroker | 부작용 호출 원장: 전송 전 IN_FLIGHT 기록, 불확실하면 UNKNOWN으로 두고 자동 재시도 금지 | lacore에 같은 장치가 없음(loop/resume grep). 가치는 크지만 도구 계약 변경이 커서 별도 설계가 필요 |
| AI-Harness ToolBroker | 승인 토큰을 payload 해시·만료·nonce에 묶기 | lacore는 대기 목록 다이제스트를 HMAC으로 서명·TTL 적용. 호출 단위 토큰은 별도 설계 |
| AI-Harness / skill-myway | 평가 입력 해시 고정, 홀드아웃 분리, 시험 수 하한·skip 0 규칙 | lacore 쪽 평가 도구에는 해시 고정이 없음. 필요하지만 CI 설계와 함께 다룬다 |
| skill-myway | PASS/FAIL/NOT VERIFIED/NOT APPLICABLE 게이트 상태, 점수 축을 비워 두기 | `ground`의 상태(grounded/partial/abstained/unchecked/unverified)와 `bench.answer_class`가 이미 비슷한 구분을 한다. 용어 통일은 보류 |
| dsh-tui | 이벤트 seq 단조 증가로 재생과 실시간 중복 제거, 스트림 프레임 {attemptId, revision}으로 낡은 조각 버리기, 실행 중이면 steer·아니면 followup | 세션/UI 계층 기능. lacore 웹 UI(`webui/`)에 쓰려면 별도 작업 |
| dsh-tui | 표 정렬에 표시 폭 함수 | lacore는 터미널 표를 그리지 않음 |
| 공통 | 문자열 매칭 훅은 우회 가능(래퍼, xargs, `sh -c`) | 두 저장소가 스스로 인정한 한계. lacore의 `PolicyGate`도 "휴리스틱 가드, 보안 경계 아님"으로 문서화돼 있어 추가 조치 없음 |

## 3. 두 저장소가 스스로 적은 한계 (그대로 옮김)
- AI-Harness ToolBroker는 프로토타입이고 같은 OS 계정의 에이전트가 우회할 수 있다. 재시도 3회 한도는 정책일 뿐 코드 카운터가 없다. 모델 품질 결과는 측정되지 않았다.
- skill-myway는 자동 활성화(라우팅)를 해결하지 못했고(D-049), 활성화 시험은 실행 1회 수준이며, 렌더 게이트는 미구현이다.

## 4. 한계
읽기는 요약 기반이다. 반영한 두 항목은 단위 테스트로만 검증했고 모델 호출 평가는 하지 않았다.
