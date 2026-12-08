# 능동형 에이전트를 위한 4개 저장소 재조사와 반영 (2026-12-09)

대상(모두 읽기 전용 얕은 복제): `open-webui/open-webui`(f8e9e6c, 약 87만 줄, 커스텀 BSD-3 + 브랜딩 조항 → 설계만 참고), `yjj3019/AI-Harness`(MIT, 4e14263),
`yjj3019/skill-myway`(Apache-2.0, 8530818), `tomowang/dsh-tui`(MIT, bae321d). 목표: MCP·커넥터·스킬·툴을 갖춘 **능동형 에이전트**.

## 0. 조사 방법과 한계 (먼저 읽을 것)
"소스 한 줄까지"는 이 규모(합계 약 100만 줄)에서 **하지 못했다.** 실제로 한 일과 분모:
- Open WebUI는 백엔드 `.py` 360개(라우터 44개), 프런트엔드 1,145개 파일이다. 이 중 **약 40개 백엔드 파일만** 배정했다(자동화·타이머·인박스·알림·캘린더, 도구·플러그인·샌드박스·검색, MCP·스킬·머신, 서브에이전트·압축·기억·`middleware.py`). 나머지 라우터 대부분, retrieval, models, socket, migrations, 프런트엔드는 **배정하지 않았다**.
- AI-Harness(toolbroker·tests·scripts·skills·docs 전체), skill-myway(plugins·scripts·tests·루트 문서), dsh-tui(전체 약 104개 파일)는 배정 범위가 저장소 전체에 가깝지만, 읽기는 하위의 하위 에이전트(haiku)가 했다.
- **나는 보고서 본문을 줄 단위로 검증하지 않았고**, 보고서 파일 8개 중 6개만 저장됐다(`ow_mcp_skills`, `sm_plugins`는 에이전트가 메시지로만 돌려줘 저장되지 않았다). 3절의 보류 표는 이 요약들에 근거하며 줄 번호는 근사값이다.
- 읽지 않은 곳: `tool_approval.py`, `models/automations.py`, `oauth.py` 일부, `middleware.py`의 승인 함수 본문, 보고서 쪽 테스트 실행.
- 구현한 항목은 모두 **lacore 쪽 소스를 내가 직접 읽고** 빈틈을 확인한 뒤 만들었고, 외부 저장소의 해당 부분 설계는 요약으로만 접했다.

## 0-1. 요청하신 4가지 현황 (MCP · 커넥터 · 스킬 · 툴)
| 항목 | 상태 | 근거 |
|---|---|---|
| MCP | 기존 클라이언트(HTTP·stdio, 읽기 전용 기본, 주입 격리)에 **stdio 자동 재시작·결과 불명 표시·타임아웃 상한** 추가. 미반영: `list_changed`, OAuth, 서버 요청(sampling) | `tests/test_active_agent.py`: 실제 stdio 스텁 서버를 루프로 구동(읽기 도구 전 구간, 쓰기 도구 크래시 후 원장 UNKNOWN과 동일 재시도 거부) |
| 커넥터 | **발신** 커넥터 `Notifier`(파일·콜백·웹훅, 대상별 격리, SSRF 거부)와 **수신** 이벤트 `trigger_server`(토큰·크기 제한). Slack/메일 등 서비스별 커넥터는 없다(웹훅·콜백으로 연결) | 같은 테스트 파일 |
| 스킬 | 무인 작업이 `load_skill`로 스킬을 읽는 경로를 시험으로 확인(`skill_tool` + `Automation(skills=)`이 색인을 시스템 텍스트에 추가). **미반영**: 번들 파일·쪽 단위 읽기·스킬 버전 롤백·활성화 측정(3절) | `test_skill_is_loaded_by_an_unattended_run` |
| 툴 | 작업별 **허용 도구 목록**(목록 밖은 존재하지 않음), 부작용 원장(`ToolRegistry(ledger=)`), 정책 게이트(`hard_deny`·`reviewer`·감사 로그를 무인 실행에도 적용). 미반영: 지연 도구 검색의 일반화(현재 MCP 한정) | 위 테스트들 |

## 1. 보고서 주장 중 소스 확인으로 틀린 것
| 주장 | 확인 결과 |
|---|---|
| "lacore에 승인 게이트 없음 / 기본 허용" | 틀림. `policy.py:100-135`가 읽기 전용이 아니거나 `CONFIRM_KINDS`면 승인자 없을 때 거부. 기본 허용은 `readonly=True` 도구뿐 |
| "MCP 결과가 잘리지 않음" | 틀림. `ToolRegistry.call`이 `truncate_to_tokens`로 자른다(`tools.py` call 끝) |
| "404 재시도가 쓰기를 재생" | 근거 없음. 404는 세션 만료로 요청이 처리되지 않은 경우. 단 **중간 끊김**은 실제로 모호했고(2절 ②) 그쪽을 고쳤다 |
| "SkillLibrary는 learn.py" | 틀림. `memory.py:259`(`SkillLibrary`), `learn.py`는 `SkillStore` |

## 2. 반영한 것 (파일 → 근거 빈틈)
핵심 발견: `Scheduler`·`Suggestions`·`Watcher`는 **테스트에서만 쓰이고** 실제로 "시각 → 에이전트 실행 → 정책 → 결과 전달 → 승인 대기 보존"을 잇는 코드가 없었다(grep 확인). 모듈은 있으나 무인 경로가 끊겨 있었다.

① **`automation.py` (+`cron.py`, `notify.py`, `trigger.py`)** — 선언형 무인 작업
- `JobSpec`(프롬프트 + **허용 도구 목록** + cron/주기/1회 + 승인 방식 + 알림 대상)을 JSON으로 저장. 코드가 아니라 데이터.
- 슬롯을 **실행 전에** 저장(크래시 재생 방지), 멈춘 사이 놓친 슬롯은 건너뜀, 작업당 동시 1개, 연속 실패 N회면 일시중지하고 알림.
- 작업에는 목록의 도구만 존재(이름 오타는 등록 시 오류). 사람이 없으면 쓰기 도구는 거부(기본), 또는 `approval="queue"`면 서명된 `needs_approval` 상태를 inbox에 보관하고 `resolve()`가 한 번만 재개.
- 에이전트는 `propose_job`으로 **제안만** 가능. 사람이 `accept()`하면 읽기 전용 도구만 남기고 승인 큐 없이 등록.
- 외부 이벤트: `trigger()`/`make_server()`(127.0.0.1, Bearer 토큰 상수시간 비교, 본문 16KB, 202 즉시 응답, 작업의 `triggerable`·`min_gap` 확인, 본문은 `<event>` 울타리 안의 비신뢰 데이터).
- 커넥터(발신): `Notifier`가 대상별로 격리(한 곳 실패가 다른 곳을 막지 않음), 텍스트는 redact+제어문자 제거+4000자 제한. `WebhookSink`는 http/https만, 사설·루프백 주소 거부(옵트인), 리다이렉트 불가, 토큰은 환경변수 이름으로만, 타임아웃은 재시도하지 않음(중복 전송 방지).
- 출처 설계: Open WebUI `utils/automations.py`(스케줄러·실행 시 권한 재확인·무인 시 승인 거부), `routers/automations.py`(웹훅 토큰), `notifications.py`(대상 격리), skill-myway/AI-Harness의 "사람 없이 승인 우회 금지". 코드 복사 없음.

② **`sidefx.py` + `ToolRegistry(ledger=)`** — 부작용 원장(AI-Harness ToolBroker의 IN_FLIGHT/UNKNOWN, Open WebUI tether의 "비멱등 호출은 재시도하지 않음", skill-myway devlog의 "응답 유실은 재전송이 아니라 재확인")
- 읽기 전용이 아닌 호출은 **실행 전에** IN_FLIGHT를 기록(fsync), 끝나면 DONE/FAILED. 타임아웃·연결 끊김(`MCPError.outcome_unknown`)·프로세스 종료는 UNKNOWN.
- UNKNOWN이 있는 동안 **같은 도구+같은 인자** 호출은 거부("이미 일어났을 수 있음, 사람이 확인"). 해제는 호스트 코드 `reconcile()`만 가능(모델은 못 함). 이전 프로세스의 IN_FLIGHT는 UNKNOWN으로 취급.
- 기본 꺼짐(`ledger=None`), 기존 동작 불변.

③ **MCP 장기 가동 (`mcp.py`)**: stdio 서버가 죽으면 **다음 호출 전에** 최대 3회 재시작(`restart=` 팩토리, `config`로 만든 서버만). 진행 중이던 호출은 **재생하지 않고** `outcome_unknown`으로 실패. 이전에는 서버가 죽으면 영구히 "server connection closed".

④ **`settings.mcp_entry`**: `timeout`을 1~3600초로 제한(무제한 호출 방지, Open WebUI의 무제한 기본값을 따라 하지 않음).

테스트: `tests/test_active_agent.py` 36개(cron 경계·요일 OR 규칙, 원장 UNKNOWN 차단·해제·크래시·찢어진 줄, MCP 재시작·상한, 작업 파이프라인 전 구간을 **실제 stdio MCP 스텁 서버**와 루프로 구동, 변조된 inbox 거부, HTTP 트리거 401/413/404/202, Notifier 격리·SSRF 거부). 전체 스위트: 686개 통과(기존 650 + 신규 36).

## 3. 반영하지 않은 후보 (가치 평가와 이유)
| 출처 | 항목 | 평가 | 이유 / 다음 단계 |
|---|---|---|---|
| OW tool_search / skill_files | 스킬에 번들 파일, 목록+쪽 단위 읽기, 파일 내 grep | HIGH | lacore 스킬은 SKILL.md 한 개. 스킬 형식 확장이 필요해 별도 설계 |
| OW MCP client | `tools/list_changed` 반영, 서버 ping 응답 | MED | 리더가 id 없는 메시지를 버림(`mcp.py` 읽기 루프). 재목록 시 읽기 전용 게이트·주입 격리를 다시 적용하는 설계 필요 |
| OW oauth | MCP OAuth(RFC 9728, DCR, CIMD) | HIGH(설계) | 로컬 우선 목표와 거리, 브라우저 흐름 필요. 현재는 `bearer_env`만 |
| OW subagents | 비동기 하위 에이전트 + 결과 재주입 | MED | 보고서 스스로 "무기한 대기로 멈출 위험"을 지적. 타임아웃 설계와 함께 |
| OW middleware | 인용 id(N#P), 회상 측 기억 중복 제거, 턴 후 기억 점검 | MED | `ground`/`memory`와 겹침. 효과 측정 후 |
| skill-myway | 증거 원장 + 답변 검사기, 활성화를 로그로 측정 | HIGH | lacore `ground.py`/`bench.py`와 합칠 설계 필요. 자체 코드 확인 후 |
| AI-Harness | 위상 증거 체인(트리 해시), 시험 수 하한, 컨텍스트 계약(압축 후에도 유지되는 제약) | HIGH | CI·평가 설계와 함께 |
| AI-Harness | 호출 단위 서명 승인 토큰(payload 해시·nonce) | MED | 현재 대기 목록 다이제스트 HMAC+TTL+1회용이 있음 |
| dsh-tui | steer / follow-up 분리, 이벤트 seq 중복 제거, 도구 표시 폴백, 선택 서비스 저하 | MED | 웹 UI·세션 계층 작업 |
| OW machines | 원격 실행 머신 프로비저닝 | LOW | 보고서가 "프로세스 샌드박스 없음", 평문 API 키 등 따라 하면 안 되는 점을 지적 |
| OW | `ow` 승인 상태를 채팅 메시지에 보관 | — | lacore가 서명·TTL·1회용으로 더 강함 |

## 4. 알려진 한계 (반영한 것)
- 작업 실행기는 **한 프로세스, 호출한 스레드에서 순차 실행**이다. 다중 프로세스 동시 실행·잠금 임대는 없다(OW `timers.py`의 영속 임대는 반영하지 않음).
- cron은 5필드·고정 UTC 오프셋만(DST 표, `@daily`, `L/W/#` 미지원). 놓친 슬롯은 따라잡지 않는다.
- 보류된 승인(`approval="queue"`)은 `state_key`가 필수이고 기본 7일 후 만료된다. 사전 거부(만료·변조)된 항목은 보존되고(`discard()`로 삭제), 실행이 시작된 항목만 소모된다.
- 알림 대상이 없거나 모두 실패하면 결과는 `<dir>/outbox.jsonl`에 남는다(상태 `reported:outbox`). 사용자에게 도달했다는 뜻이 아니다.
- 원장은 한 프로세스가 쓴다고 가정(다중 쓰기 프로세스 미지원). 인자가 조금만 달라도 다른 호출로 본다.
- WebhookSink의 주소 검사는 이름을 한 번 확인하고 HTTP 라이브러리가 다시 해석한다(DNS 재바인딩 가능성).
- HTTP 트리거에 TLS·IP별 제한 없음(로컬 바인딩 전제). 인증 실패 횟수 제한 없음.
- 모델이 실제로 이 경로를 잘 쓰는지는 **측정하지 않았다**(스크립트 모델로 배관만 검증). 실제 모델 서버·실제 MCP 서버와의 시험은 하지 않았다.
- 승인 `queue` 모드의 inbox는 대화 전체를 담으므로 디스크 권한 관리가 호스트 책임이다(파일은 서명되지만 암호화되지 않음).

## 5. 사용 예
```python
auto = Automation("state/auto", router, registry, Notifier({"log": FileSink("state/out.jsonl")}), state_key=KEY)
auto.add_job(JobSpec("disk", "디스크 사용률이 85%를 넘었는지 확인", tools=["disk_usage"], cron="*/30 * * * *", notify=["log"]))
registry.register(auto.propose_tool())          # 에이전트가 '제안'만 할 수 있음 → 사람이 auto.accept(key)
threading.Thread(target=auto.run_forever, args=(stop,), daemon=True).start()
```
