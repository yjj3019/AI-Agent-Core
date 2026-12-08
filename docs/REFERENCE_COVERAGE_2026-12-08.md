# 참고 저장소별 검토·반영 대조표 (2026-12-08)

`REFERENCE_ANALYSIS_2026-12-07.md`(후보 순위표)와 `ADOPTION_LEDGER_2026-12-07.md`(반영 현황)만 근거로 만든 표다. 새로 저장소를 읽지 않았고 네트워크를 쓰지 않았다. 상태 값은 원장 표를 그대로 옮겼다. "구현"은 모두 단위 테스트만 통과했고 실제 모델 서버로 측정하지 않았다.

깊이: A = 후보가 나왔고 구현까지 됨, B = 후보는 나왔으나 대부분 "이미 있음/해당 없음", C = 후보 없음(읽었으나 채택한 것이 없다), D = 본문 미분석.

| 저장소 | 읽은 방식 | 후보(번호) | 반영 상태 | 깊이 |
|---|---|---|---|---|
| SWE-bench/SWE-bench | API로 README·핵심 파일 | 1, 2, 3 | 구현, 구현, 구현(훅만, 러너 미연결) | A |
| deepseek-ai/deepseek-harness | 〃 | 7, 8 | 구현 옵트인, 구현 옵트인(선언만) | A |
| NousResearch/hermes-agent | 〃 (일부 파일은 메인 모델이 직접 확인) | 4, 5, 17 | 이미 있음, 구현(조회만 미연결), 구현(표만 미연결) | A |
| rlaope/oh-my-hermes | 〃 | 6, 18 | 이미 있음(부분, 열린 위험 있음), 구현 옵트인 | A |
| google-gemini/gemini-cli | 〃 | 9, 10, 16 | 이미 있음(부분), 구현 옵트인, 이미 있음(부분) | A |
| langchain-ai/open-swe | 〃 | 19 | 구현 옵트인 | A |
| CopilotKit/OpenBot | 〃 | 19 | 구현 옵트인 | A |
| langchain-ai/langgraph | 〃 | 20 | 구현 옵트인 | A |
| pydantic/pydantic-ai | 〃 | 20 | 구현 옵트인 | A |
| crewAIInc/crewAI | 〃 | 20 | 구현 옵트인 | A |
| deepset-ai/haystack | 〃 | 11, 15, 21, 22 | 구현 미연결, 구현 옵트인, 구현(대체 형태 미연결), 보류(부분) | A |
| langgenius/dify | 〃 (코드 차용 금지) | 11, 21 | 위와 같음 | B |
| FlowiseAI/Flowise | 〃 (archived, 차용 금지) | 11, 21 | 위와 같음 | B |
| mastra-ai/mastra | 〃 (ee/ 차용 금지) | 12 | 이미 있음(부분: 도구 결과·검색 텍스트·PII 미검사) | B |
| Significant-Gravitas/AutoGPT | 〃 (platform/ 차용 금지) | 13 | 구현 미연결 | B |
| oracle/opengrok | 〃 (개념만) | 14 | 이미 있음(부분: 심볼 필드·파일당 상한 없음) | B |
| browser-use/browser-use | 〃 | 23 | 해당 없음(브라우저 도구 없음) | B |
| openclaw/openclaw | 〃 (ROADMAP: 일부 파일만 직접 확인) | 없음 | 반복 호출 탐지 등은 이미 있음 | C |
| HKUDS/nanobot | 〃 | 없음 | 채택 없음 | C |
| langchain-ai/langchain | 〃 | 없음 | 채택 없음 | C |
| microsoft/autogen | 〃 (archived) | 없음 | 채택 없음 | C |
| OpenHands/OpenHands | 〃 | 없음(재시도 조건식 의심만 기록) | 채택 없음, 실행으로 검증 안 함 | C |
| e2b-dev/awesome-ai-agents | 라이선스만 | - | - | D |
| m13v/awesome-agents | 라이선스만 | - | - | D |
| jim-schwoebel/awesome_ai_agents | 분석 제외 | - | - | D |
| kaushikb11/awesome-llm-agents | 분석 제외 | - | - | D |
| Shubhamsaboo/awesome-llm-apps | 분석 제외 | - | - | D |

## 읽은 결과가 약한 곳

1. C등급 5개(openclaw, nanobot, langchain, autogen, OpenHands)는 읽고도 아무 후보를 만들지 못했다. 하위 모델이 훑은 수준이라 "가져올 것이 없다"가 아니라 "깊이 보지 못했다"일 가능성이 있다.
2. D등급 5개는 본문을 읽지 않았다. awesome 목록은 다른 저장소로 가는 링크 모음이라 후속 조사의 입구로만 쓸 수 있다.
3. 후보 공백 판정("미확인(추정: 없음)")은 lacore 소스를 열지 않은 추정이었다. 원장에서 일부는 소스를 확인해 "이미 있음"으로 바뀌었지만 나머지는 구현 시점에 확인한 것에 그친다.
4. 평가 방법론(SWE-bench 외 OpenHands 벤치, open-swe 평가)은 후보 1~3 이후 더 읽지 않았다.
5. 참고 저장소의 벤치 수치·내부 평가 결과는 재현하지 않았다.

## 재조사 제안 (미실행, 승인 전)

- 대상: C등급 5개만 우선(langchain, autogen, nanobot, openclaw, OpenHands). 평가 쪽은 OpenHands 벤치 한 곳.
- 방식: GitHub API 읽기만, 클론·코드 실행 없음. 저장소당 파일 최대 12개, 저장소 5개를 한 번에 1개씩 순차(동시 1). 하위 모델(haiku) 사용, 실패 시 재시도 없음.
- 산출: 후보가 나오면 이 표의 C를 A/B로 바꾸고, 없으면 "읽었으나 없음"으로 근거와 함께 확정.
- 예상 부하: GitHub API 약 60~100회, 모델 서버 호출 없음.

## 재조사 결과 (2026-12-08, C등급 5개)

방식: GitHub API 읽기만, 저장소당 호출 20회·파일 12개 이내, 동시 1, 재시도 없음, haiku 리더, 모델 서버 호출 없음. 실제 호출은 저장소당 8~16회, 열람 파일 3~7개. 리더의 주장은 미검증이다. "lacore 대조"는 `src/lacore`를 grep으로만 확인한 것이라 동작까지 확인한 것은 아니다. 코드·문장은 복사하지 않고 패턴만 기록한다. 라이선스는 리더가 확인하지 않았다(원 분석표 기준: langchain·openclaw·nanobot·OpenHands MIT 루트, autogen 코드 MIT·문서 CC-BY-4.0).

OpenHands 메모: OpenHands/OpenHands 본선은 이제 TypeScript 프런트엔드이고 `evaluation/`, `openhands/controller`가 404다. 에이전트 코어는 software-agent-sdk, 평가 하니스는 benchmarks 저장소에 있다. 이 둘은 원래 27개 목록에 없던 저장소라 리더가 대신 읽었다(목록 밖 확장이므로 명시한다).

### 가치 순위 (lacore 대조 포함)

| # | 패턴 | 출처(열람 파일) | lacore 대조 | 크기 | 판단 |
|---|---|---|---|---|---|
| 1 | **다중 시나리오 정체 감지**: 최근 20이벤트 창에서 동일 호출·오류 반복·독백(도구 없이 반복 발화)·교대 반복·컨텍스트 초과 오류 반복을 구분. 오류 연속은 응답 단위로 세어 병렬 호출을 1회로 취급, 재개 시 창 초기화 | OpenHands software-agent-sdk `conversation/stuck_detector.py`(앞 300줄만 열람) | `loop.py` 는 "같은 호출·같은 결과" 반복(`max_repeats`)과 잘못된 호출 `strikes`만 있음. 독백·교대·응답 단위 계수 없음(grep 기준) | S-M | **최우선**. 약한 로컬 모델의 실패 형태와 직접 맞음 |
| 2 | **실패 분류 → 재시도/상향 분리**: 예외 체인을 순서 있는 정규식 표로 분류, 자원 오류만 자원 배수를 올려 재시도하고 모델·프로토콜 오류는 같은 조건 재시도, 미분류는 자원 쪽 기본값 | OpenHands benchmarks `utils/failure_classifier.py`, SDK `event/error_classification.py` | `errors.py` 에 Reason·`RECOVERY` 표가 있으나 라우터·루프가 읽지 않음(원장 #17). 벤치의 인프라 실패/에이전트 실패 분리는 7분류에 일부 반영 | S | 표를 실제로 연결하는 근거가 됨 |
| 3 | **LLM 재시도에 파싱 오류를 되먹임**: 원 프롬프트+잘못된 출력+오류 문자열로 최대 N회 재호출 | langchain `output_parsers/retry.py`, `fix.py` | `goal.py` 의 수리 예산·게이트 피드백이 같은 취지. 구조화 출력 파서 단위의 되먹임은 grep으로 확인 못 함 | S | 부분 보유 추정 |
| 4 | **JSON 진행 장부 + 정체 카운터 + 재계획** (진행 여부·루프 여부를 JSON으로 받고 키 검증, 정체가 쌓이면 사실·계획 장부를 다시 만듦) | autogen `_magentic_one_orchestrator.py` | `goal.py` 에 게이트·수리 예산은 있으나 정체 시 재계획은 확인 못 함 | M | 1번과 묶으면 효과 가능, 단독은 보류 |
| 5 | **모델 입력 거버넌스**: 입력 예산 = 창 − 최대 출력 − 안전 여유, 초과하면 전송 전에 예외, 중단된 호출은 자리표시로 채우고, 형식이 깨진 도구 호출은 모델용 사본에서만 제거(기록은 유지) | nanobot `agent/context_governance.py`(일부 열람), `runner.py`(grep만) | `budget.py`·`compress.py`·중단 호출 합성(원장 #7)이 있음. "전송 전 예외"와 "모델 사본에서만 제거"는 확인 못 함 | M | 비교 후 부분 채택 가능 |
| 6 | **도구 결과 꼬리 보존 + 생략 고지**: 큰 도구 결과를 잘라도 진단용 꼬리를 남기고 잘렸다고 명시 | openclaw `tool-result-context-guard.ts`(앞 120줄만 열람) | 도구 결과 절단은 있음(원장 #9). 꼬리 보존 여부는 확인 못 함 | S | 확인 후 판단 |
| 7 | **지연 도구 노출**: 직접 도구 + 검색·호출 게이트웨이 2개만 모델에 보이고 MCP 스키마는 검색 시 페이지(5개)로 로드 | nanobot `agent/tools/tool_search.py` | `mcp.py`·`tools.py` 에 비슷한 이름이 있으나 동작 미확인 | S-M | 도구가 많을 때만 의미 |
| 8 | **커서는 성공 시에만 전진하는 기억 정리 + 변경분 기록**: 직렬 실행, 임시 세션·제한 도구, 완료 보고가 있을 때만 커서 이동, 실패는 기록 | nanobot `agent/dream.py` | `memory.py` 에 정리 기능은 있으나 커서 방식은 미확인 | M | 기억 정리를 확장할 때 |
| 9 | 정지 조건 모음(메시지·토큰·출처 필터 텍스트 조건, 래치+reset) | autogen `conditions/_terminations.py` | 예산·`max_steps`·`stop_reason` 이 이미 있음 | S | 신규 가치 작음 |
| 10 | 순서 있는 응축 파이프라인(첫 응축에서 중단) | OpenHands SDK `condenser/pipeline_condenser.py` | `compress.py` 가 단계적 처리. 구성 가능한 파이프라인 형태는 아님 | S | 리팩터링 성격 |
| 11 | 메모리 시간 감쇠·MMR | openclaw `temporal-decay.ts`, `mmr.ts` | **이미 있음**: `knowledge.py` `half_life_days`; 다양성 옵션은 `diversity` 로 존재 | - | 새 가치 없음 |
| 12 | 도구 입력 검증 오류를 관찰로 반환 | langchain `tools/base.py` | **이미 있음**: `tools.py` `validate_args`, "invalid arguments: …" 반환 | - | 새 가치 없음 |
| 13 | 느슨한 JSON 추출(펜스 제거) | langchain `output_parsers/json.py` | **이미 있음**: `textcall.py` 펜스·태그·맨 JSON 추출 | - | 새 가치 없음 |
| 14 | 팀 상태 저장을 참가자 이름 키로, 정지 시에만 저장 | autogen `_base_group_chat.py` | SQLite 체크포인트가 있음. 이름 키·정지 시 저장 규칙은 부가 가치 작음 | M | 보류 |
| 15 | 평가 점수 파서(1~5 정수만 허용, 범위 밖·소수 거부) | langchain `trajectory_eval_chain.py` | 판정 모델 점수 형식 엄격도는 확인 못 함 | S | 부가 |

### 등급 갱신

- OpenHands(SDK·benchmarks 포함): C → A 후보 (후보 1, 2, 10).
- autogen: C → B (후보 4, 9, 14, 중복 많음).
- nanobot: C → B (후보 5, 7, 8).
- openclaw: C → B (후보 6; 감쇠·MMR은 이미 있음). 열지 못한 목록: `hybrid.ts`, `attempt-orphan-repair.ts`, `compaction-cut-point.ts`, `tool-call-repair/*`, 기억 캡처 정제 파일.
- langchain: C → B (후보 3; 나머지는 이미 있음).

### 한계

- 리더 보고는 미검증이다. 파일을 열었다고 한 것도 일부(앞 120~300줄)만 읽은 경우가 있다.
- 1번(정체 감지)은 `stuck_detector.py` 300줄 이후(독백·교대 로직)를 읽지 못했다. 구현 전에 그 부분과 `tests/cross/test_stuck_detector.py` 를 먼저 읽어야 한다.
- 이번에도 어떤 후보도 구현·측정하지 않았다. 채택 여부는 미정이다.

### 구현: 후보 1 정체 감지의 교대 반복 (옵트인, 구현됨 미측정)

- `AgentLoop(max_cycles=N)`, 기본 0(꺼짐). 최근 도구 묶음 서명(호출+결과)에서 2~3개짜리 순환(A B A B…, A B C A B C…)이 N회 나오면 마지막 도구 결과에 변경 지시를 한 번 덧붙이고, 2N회까지 이어지면 `tool_cycle` 로 멈춘다. 같은 묶음이 연달아 나오는 경우는 기존 `max_repeats` 몫이다.
- 1은 2로 올린다(1이면 서로 다른 두 호출만으로 오탐). `max_repeats=0` 이어도 동작한다. 서명 창은 `max(24, 6*N)`.
- Fable 검토(읽기 전용)가 지적한 3건(max_repeats=0 이면 무력, max_cycles=1 오탐, 큰 N 에서 도달 불가)을 고치고 테스트에 넣었다.
- 한계: 결과가 시각이나 인자 순서 때문에 달라지는 순환은 놓친다. 승인 재개를 낀 순환은 횟수가 초기화된다. 같은 순환이 두 번째로 나오면 안내 없이 바로 멈출 수 있다. 상태 확인용 폴링이 결과까지 같으면 2N회 뒤 멈춘다. 독백·오류 연속(응답 단위 계수)은 구현하지 않았다. 실제 모델에서 효과는 측정하지 않았다.
