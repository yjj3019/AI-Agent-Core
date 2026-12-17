# 봇 서비스 분석과 lacore 반영: hermes-agent, Orca, DeepSeek Harness (2026-12-17)

세 저장소 모두 MIT 라이선스다(Nous Research 2025, Lovecast Inc. 2026, DeepSeek 2026). 이 저장소 밖의 얕은 클론으로 읽었다(hermes-agent 2f1169e7, Orca a62628d8, deepseek-harness d87fa15e, 모두 2026-12-16 커밋). 코드·프롬프트 문장은 복사하지 않았고 아래 수치(만료 시간, 횟수 한도)는 공개된 동작을 참고해 새로 구현했다. 2026-12-10 문서(`REFERENCE_HERMES_ORCA_2026-12-10.md`)는 루프·재시도 쪽을 다뤘고, 이 문서는 메신저 봇(대화형 게이트웨이) 쪽만 다룬다.

근거 표기: "원문 확인"은 메인 모델이 해당 줄을 직접 읽은 것, "실행 확인"은 이 저장소 테스트로 동작을 돌려 본 것이다. 줄 번호는 위 커밋 기준이다.

## 1. lacore의 출발점

lacore에는 봇의 양 끝만 있었다. 밖으로 알리는 `notify.py`(파일·콜러블·웹훅 싱크)와, 안으로 작업을 깨우는 `trigger.py`(`POST /hook/<job>`)다. 둘 다 한 방향이다. 채팅방에서 사람이 말을 걸고, 대화별로 세션이 이어지고, 같은 방에 답이 돌아가는 양방향 경로는 없었다(grep: `telegram|slack|discord|pairing|allowlist` 결과 없음).

## 2. hermes-agent 게이트웨이에서 확인한 것

`gateway/`만 Python 약 15.9만 줄이다(`wc -l`). 플랫폼 어댑터는 `plugins/platforms/` 아래 20개(telegram, slack, discord, matrix, mattermost, signal 등)다. lacore에 의미 있는 메커니즘만 골랐다.

| # | 메커니즘 | 근거(원문 확인) | lacore 반영 |
|---|---|---|---|
| H1 | 세션 키 규칙: 플랫폼·채팅 유형·채팅 id, 스레드, 그룹에서는 참여자별 분리(옵션) | `gateway/session.py:752-799` `build_session_key` | `gateway.session_key` (DM=채팅당 1세션, 그룹=기본 사용자별) |
| H2 | 페어링: 혼동 문자 제외 32자 알파벳 8자리 코드, 1시간 만료, 플랫폼당 대기 3건, 사용자당 10분 1회, 실패 5회 후 잠금, 솔트 해시만 저장, 0600 | `gateway/pairing.py:1-7, 28-37, 506-520` | `PairingStore` (같은 한도, 승인은 소유자 CLI로만) |
| H3 | 봇끼리 무한 대화 방지: 사람 메시지가 체인을 열고 봇 메시지마다 1홉(기본 4홉), 별도로 300초 창 20건 초과 시 600초 냉각 | `gateway/bot_loop_guard.py:1-14, 39-46, 105-150` | `LoopGuard` (같은 구조, 동일 텍스트 반복 판정과 결제 실패 보류는 제외) |
| H4 | 메시지 가드 두 개: 실행 중 들어온 메시지는 대기열, /stop·/new·/approve 등은 대기열을 우회해 즉시 처리 | `gateway/AGENTS.md:19-27`, `gateway/run_busy.py:1273-1285` | 명령은 모델 턴 없이 즉시 처리, 일반 메시지는 대기열 |
| H5 | 바쁠 때 모드 queue/steer/interrupt, 하위 에이전트·압축 중이면 interrupt를 queue로 강등 | `gateway/run_busy.py:930-987` | queue(기본)·interrupt 두 가지. steer는 AgentLoop에 실행 중 주입 API가 없어 제외 |
| H6 | 짧은 연속 메시지 묶기(0.3초 기본, 상한 2초) | `gateway/platforms/base.py:2305-2321` | 시간 창 대신 "실행 중 쌓인 메시지를 다음 한 턴으로 합침"으로 대체 |
| H7 | /mute: 하네스가 결정적으로 처리하는 상태 명령, 명령은 뮤트를 통과, 저장소 손상 시 "뮤트 없음"으로 읽음 | `gateway/chat_mute.py:1-25` | `/mute` `/unmute` (재시작 후 유지, 손상 시 fail-open) |
| H8 | 재전달 업데이트 중복 제거, 24시간 보존 | `plugins/platforms/telegram/update_admission.py:1-35` | `_Seen` (플랫폼·채팅·메시지 id, 24시간, 파일 보존) |
| H9 | INFO 이상 로그에 사용자 내용 금지(길이·해시 id만) | `gateway/AGENTS.md:58-62` | 게이트웨이 로그는 해시 id와 길이만 기록 |

반영하지 않은 것: 스트리밍 초안 편집(Slack 네이티브 스트림 계약), 멀티 프로필 라우팅·호스티드 룸, 전달 원장 재전송, 미디어·음성, 웜 풀. lacore 단일 엔드포인트·폐쇄망 전제에서 비용 대비 효과가 낮다.

## 3. Orca 봇에서 확인한 것

Orca의 봇은 "소유자가 있는 지속 에이전트가 이벤트(Slack 멘션, GitHub, Linear, 웹훅, 일정)로 깨어나 깨운 곳에 답하는" 모델이다. `src/main/bots/` 527개 파일, `src/main/telegram/` 약 1.5만 줄(TypeScript).

| # | 메커니즘 | 근거(원문 확인) | lacore 반영 |
|---|---|---|---|
| O1 | 깨운 곳에 답한다. 다른 사람의 메일·이벤트·파일은 데이터로 감싸고 지시로 취급하지 않는다 | `src/cli/skills/guides/orca-cli/references/bots.md:3` | 답장은 원 메시지 위치(스레드·reply_to)로, 남의 글(인용 답장)은 `<untrusted>`로 감싸 전달 |
| O2 | 조용히 끝내기 마커 `NO_REPLY`, 마크다운 장식이 붙어도 인식 | `src/shared/bot-quiet-result.ts:3-24` | lacore에 이미 있음(`proactive.silent`). 게이트웨이 답장에 재사용 |
| O3 | 텔레그램 롱폴링: 토큰당 폴러 1개, 오프셋 저장, `allowed_updates` 제한, 409 충돌·401 인증 실패 시 정지, 429는 retry_after, 그 외 지수 백오프, 실패 업데이트 3회 재시도 후 건너뜀 | `src/main/telegram/telegram-poller.ts:1, 12-15, 190-257` | `TelegramBot.run`/`poll_once` 동일 정책 |
| O4 | 그룹 주소 판정: 봇 답장에 대한 답장 또는 @멘션. 포럼 토픽 루트에 대한 "답장"은 답장이 아님 | `src/main/telegram/telegram-addressing.ts:120-157` | `TelegramBot.to_inbound` |
| O5 | 4096자 분할, 태그·서로게이트 중간 절단 금지 | `src/main/telegram/telegram-format.ts:6, 214-258` | `gateway.chunk` (줄 경계 우선, 코드 펜스 닫고 다시 열기). parse_mode 없이 평문 전송 |
| O6 | 첫 사용자 소유권 주장 코드 `pair NNNNNN`, 1시간, 오답 5회 제한 | `src/main/telegram/telegram-claim-codes.ts:1-30` | 채택하지 않음. 소유자는 설정으로만 지정(채팅으로 소유권 획득 불가)하고 신규 사용자는 H2 방식으로 승인 |
| O7 | 읽기만 한 턴이 빈 답으로 끝나면 같은 대화에서 도구 없이 한 번 더 묻는다. 행동했을 수 있는 턴은 다시 묻지 않는다 | `src/main/external-conversations/external-conversation-reply-empty-retry.ts:23-30` | lacore 루프에 빈 응답 1회 재시도가 이미 있음(`loop.py:728` 근처). 게이트웨이는 빈 답을 "답을 마치지 못했습니다(사유)"로 알림 |
| O8 | 끝내지 못한 실행은 소유자에게 알림(배너·푸시) | `src/main/bots/bot-could-not-finish.ts:1-30` | `owner_notice` 콜백(오류 턴, 페어링 요청) |
| O9 | 수신 확인 반응(👀), 입력 중 표시 | `src/main/telegram/telegram-bridge-slots.ts:51-74` | 입력 중 표시(`sendChatAction typing`)만 반영 |

Orca의 봇 성능에 대한 벤치마크는 이번에도 찾지 못했다: 미확인.

## 4. DeepSeek Harness에서 도출한 장점

DSH는 메신저 봇 게이트웨이가 없다. `packages/connector/`(feishu, dingtalk, wecom, notion 등)는 모델이 쓰는 CLI·스킬 연결이고 대화 채널이 아니다(`packages/connector/feishu/README.md` 요약). 대신 하네스 설계에서 lacore에 도움이 될 장점이 있다. 우선순위는 lacore 현재 상태 기준이다.

| 우선 | 장점 | 근거(원문 확인) | lacore 현재 | 제안 |
|---|---|---|---|---|
| P1 | 사람 명령은 모델 턴 없이 처리하고 세션 로그에는 남긴다 | `docs/architecture.md:155`, `packages/interaction/commands/README.md` 요약 | 이번에 게이트웨이 명령으로 일부 반영. 실행 기록은 남기지 않음 | 명령 실행을 감사 로그(`PolicyGate` audit)에 남기는 것 검토 |
| P1 | 승인은 요청 단위 1회, 응답자 없음·실패 시 `unavailable`로 닫힘(fail-closed), 전부 감사 기록 | `packages/interaction/user-approval/README.md` 요약 | 승인자 없으면 기본 거부(`policy.py:81-82`), 재개 상태 서명·1회 사용(`loop.py:457-497`) | 이미 대등. 추가 없음 |
| P1 | 웹훅 규칙 런타임: 규칙은 세션 요청 또는 null을 돌려주고, 한 규칙의 예외가 다른 규칙을 막지 않으며, 한계(중복 제거 없음, 크래시 시 유실, 완료 결과 없음)를 문서에 명시 | `packages/experimental/webhook/README.md` Rule interface, Known Limitations 절 | `trigger.py`는 작업 id 하나에 고정, 규칙 매칭 없음 | 여러 규칙을 매칭하는 구조로 확장 시 이 한계 목록을 그대로 체크리스트로 사용 |
| P1 | "모델이 보는 것은 모두 로그에 있다": 모든 요청을 세션 로그로 재구성 가능 | `docs/architecture.md:130` | `RunResult.messages`·체크포인트는 있으나 `note`(요청 전용 시스템 텍스트)·넛지는 기록에 남지 않음(ADOPTION_LEDGER #10) | 재현성이 필요한 평가 실행에서 요청 원문 로그 옵션 검토 |
| P2 | 패키지마다 "Model Experience" 절: 모델이 실제로 보는 문장, 토큰 영향, KV 캐시 영향을 기록 | `packages/experimental/webhook/README.md` Model Experience 절 | 골든 테스트(`tests/golden/prompt_surface.json`)로 문구는 고정, 토큰·캐시 영향 기록은 없음 | 새 프롬프트 레이어를 추가할 때 문서에 이 세 항목을 필수로 |
| P2 | 방어 패턴 문서: 독립된 결과는 독립적으로 보고(시간 초과와 종료 코드 0 동시 가능), 해제는 요청이 아니라 정지까지 대기, 리스너 예외 격리, 하위 프로세스에 비밀 환경변수 제거·예측 불가 임시 경로 | `docs/defensive-patterns/general.md:7, 225, 231, 245` | 결과 분리는 `bench.py outcome_of`에 일부. 하위 프로세스 환경변수 정리는 확인 안 함 | `command_gate`·exec 도구의 환경변수 상속 여부 점검(미확인) |
| P2 | 같은 도구·같은 인자 반복 시 3·5·8회에 권고만(차단 안 함), 새 사용자 메시지로 초기화 | `packages/guard/repeat-tool-reminder/README.md:12, 41` | 반복 감지 후 정지(`max_repeats=8`, `tool_repeat`)와 순환 넛지가 이미 있음 | 권고 단계(3·5회)를 추가할지 측정 후 결정 |
| P2 | 도구 호출 협조적 시간 제한: 취소가 정리된 뒤 명확한 시간 초과 오류를 모델에 반환 | `packages/guard/timeout-policy/README.md` 요약 | `ToolSpec.timeout`, `isolate`(강제 종료)로 이미 있음 | 추가 없음 |
| P2 | 포스트모템 문서화(사고별 번호 문서) | `docs/postmortem/0001~0004` | 측정·리뷰 문서는 많으나 사고 단위 문서 없음 | 실제 장애가 생기면 같은 형식 적용 |

판단: DSH의 강점은 기능보다 "확장 지점과 계약을 문서로 고정하는 방식"이다. lacore는 stdlib 단일 패키지라 Cordis식 플러그인 구조를 들여올 이유는 없다. 문서·계약 규율(Model Experience, Known Limitations, 방어 패턴)만 가져오는 것이 비용 대비 맞다.

## 5. 이번에 구현한 것

목표는 대화를 잘하는 봇이 아니라 맡긴 일을 끝까지 끝내는 봇이다. 그래서 기본 에이전트는 작업 모드(`TaskAgent`)이고, 한 메시지에 한 번 답하는 대화 모드(`LoopAgent`)는 선택지로 남겼다.

| 파일 | 내용 |
|---|---|
| `src/lacore/gateway.py` | 플랫폼 공통 게이트웨이: 입장 판정, 페어링, 루프 가드, 명령, 대기열, 분할 전송, `tick()`/`run_ticker()`(예약 재개, 재개 시 발신자 재확인) |
| `src/lacore/taskbot.py` | `TaskAgent`, `TaskStore`: 메시지를 작업으로 받아 `GoalLoop`으로 검증 완료까지 진행 |
| `src/lacore/telegram.py` | `TelegramBot`(롱폴링·전송·입력 중 표시·주소 판정), `gateway_for`, `lacore-bot pair` CLI |
| `tests/test_gateway.py`, `tests/test_taskbot.py` | 37개 + 17개 테스트 |
| `examples/bot/telegram_bot.py` | 실행 템플릿(작업 모드 기본, `LACORE_BOT_MODE=chat`이면 대화 모드) |

### 작업 모드의 완수 정책

| 상황 | 동작 | 근거 |
|---|---|---|
| 판정자가 done | `[완료]` 보고. 판정자·게이트가 받아들인 근거(`검증:`)와 턴 수, 변경 작업 여부를 붙임 | lacore `GoalLoop` 판정 구조 |
| 턴 한도·같은 보고 반복·예산·도구 반복 실패 | 사유를 적은 메모와 함께 자동으로 다음 라운드(기본 최대 3라운드). 다 쓰면 `[미완료]`로 사유와 진행분을 보고하고, 사용자가 답하면 같은 작업을 이어 감 | hermes `/goal` 연속 루프(`gateway/run_goals.py:40-100`) |
| 모델 서버 장애(아무 도구도 실행 전) | 60·300·900초 뒤 재시도(파일에 기록, 재시작해도 유지). 다 실패하면 `[실패]`와 소유자 알림 | 2026-12-10 문서 #1(hermes `cron/unreachable_retry.py`), Orca `bot-could-not-finish.ts` |
| 인증·모델 없음 등 재시도로 안 풀리는 오류 | 즉시 `[실패]`, 사유 표시, 소유자 알림 | `errors.Reason` 분류 |
| 판정자가 wait | 지정 시간 뒤 자동 확인(파일에 기록) | hermes 루프 웨이크업(`run_goals.py:722`) |
| 판정자가 blocked | `[확인 필요]`로 필요한 것을 말함. 사용자의 다음 메시지는 새 작업이 아니라 같은 작업의 답으로 이어짐 | GoalLoop blocked 의미 |
| 판정 불가 | `[검증 안 됨]`. 완료로 보고하지 않음 | 증거 규율 |
| 승인이 필요한 도구 | 채팅으로 승인 요청. 재시작 후에도 `/approve`로 같은 목표가 이어짐(서명 검증, 1회용) | lacore 재개 상태 서명 |
| 작업 중 프로세스 종료 | 재시작 시 "현재 상태부터 확인하고 반복하지 말라"는 메모와 함께 재시도 | hermes 세션 복구 취지 |
| 예약 재개 시점에 발신자 승인 취소됨 | 실행하지 않고 작업 취소 | hermes `_revived_sender_authorized`(`run_goals.py:216-227`) |

## 6. 검증 결과

- 전체 1074개 테스트 통과(Python 3.13, 3.11). 기준선은 1020개였다.
- 뮤테이션: 게이트웨이 가드 17개 모두 테스트가 잡았다. 작업 모드 가드 15개 중 14개를 잡았다. 남은 1개(작업 파일 `restrict_to_owner`)는 Linux에서 `mkstemp`가 이미 0600으로 만들기 때문에 결과가 같은 동등 변이다. Windows ACL에서는 의미가 있으나 이 환경에서 확인하지 못했다.
- 골든 테스트(`test_prompt_surface`)가 새 모델 대상 문구(`DEFAULT_VERIFICATION`)를 잡았다. 검토 후 골든을 갱신했다. `NOTES`(라운드 이어가기 메모) 사전은 골든 검사 대상에 들어가지 않는다.
- 예제 템플릿을 루프백 가짜 Telegram 서버와 가짜 OpenAI 호환 모델 서버(HTTP)로 끝까지 실행했다. 한 메시지가 작업 파일 1개로 기록되고 `[완료]` 보고가 전송됐다. 로그에는 해시 id와 길이만 남았다.

## 7. 한계 (미확인 포함)

- 실제 Telegram과 실제 모델 서버로는 돌리지 않았다: [unverified]. "끝까지 해내는" 비율도 측정하지 않았다. 완수율은 실제 업무 과제 세트로 기준선(대화 모드)과 비교해야 주장할 수 있다.
- GoalLoop는 라운드 중간 상태를 밖에 내주지 않는다. 라운드 도중 프로세스가 죽으면 마지막 저장(라운드 경계) 이후의 진행은 메시지 기록에서 사라지고, 이미 실행된 도구의 결과는 "상태부터 확인" 메모로만 보완된다.
- 판정자가 done이라 해도 근거는 판정자 판단이다. 되돌릴 수 없는 결과는 호스트가 `command_gate` 같은 결정적 검사를 붙여야 판정자를 이길 수 있다.
- 폐쇄망에서는 Telegram에 닿지 않는다. 사내 메신저 어댑터는 없다.
- 페어링·작업 저장소 잠금은 프로세스 안에서만 유효하다. 봇과 `lacore-bot pair` CLI가 동시에 쓰면 승인 1건이 유실될 수 있다.
- 대화 모드의 대기열은 메모리에만 있다. 작업 모드는 작업 상태가 파일에 남지만, 실행 중에 들어와 대기열에 있던 메시지는 재시작 시 사라진다.
- 작업 파일은 암호화하지 않는다(대화 내용 포함, 0600). `Automation`의 cipher 옵션은 연결하지 않았다.
