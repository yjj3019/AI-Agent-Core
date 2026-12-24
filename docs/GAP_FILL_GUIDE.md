# 부족한 부분 보충 실행 가이드 (2026-12-17)

이 문서는 지시서다. `GUIDELINE_AGENT_CORE.md`가 "무엇이 맞는가"를 정한다면, 이 문서는 "무엇을 어떤 순서로 만들고 어떻게 끝났다고 판정하는가"를 정한다. 작업 하나(G1~G8)를 골라 §5의 지시 템플릿에 ID를 넣어 맡기면 된다.

기준 코드: 이 저장소의 `feat/bot-gateway` 변경(게이트웨이·작업 모드·KB Finder 도구·도구 회복)이 적용된 상태. 줄 번호 대신 함수 이름으로 접점을 적었다. 코드가 바뀌어도 이름으로 찾는다.

## 1. 공통 규칙 (모든 작업에 적용)

- 표준 라이브러리만 쓴다. Python 3.11에서 문법 오류가 없어야 한다. f-string 안에 백슬래시를 넣지 않는다.
- 참고 저장소(hermes-agent, Orca, DeepSeek Harness)의 코드와 프롬프트 문장은 복사하지 않는다. 동작만 참고하고 `NOTICE.md`에 파일 이름을 적는다.
- 새 기능은 기본값을 끈 상태(옵트인)로 넣는다. 기본값으로 켜는 것은 §4 측정에서 이긴 뒤에 따로 결정한다.
- 모델에게 보이는 새 문구는 모듈 상수로 두고, 골든 테스트(`tests/golden/prompt_surface.json`)를 검토한 뒤에만 갱신한다.
- 가드를 넣으면 그 가드를 되돌렸을 때 실패하는 테스트를 함께 넣는다. 작업 끝에 가드를 하나씩 되돌려 확인한다(뮤테이션).
- 공개 저장소다. 실명, 내부 주소, 호스트명, 로컬 경로, 토큰, 비공개 저장소의 내부 구조를 넣지 않는다.
- push, main 머지, 기존 동작을 바꾸는 기본값 변경은 사용자 승인 없이 하지 않는다.

멈춤 조건: 같은 원인으로 3번 실패하면 멈추고 가설·시도·증거·필요한 입력을 보고한다. 기존 테스트가 깨졌는데 원인이 이 작업 범위 밖이면 고치지 말고 보고한다.

## 2. 작업 목록과 순서

| ID | 공백 | 의존 | 우선 | 비고 |
|---|---|---|---|---|
| G1 | 명령 허용 목록 | 없음 | P0 | G2의 전제 |
| G2 | 장기 실행 작업 | G1 | P0 | 운영 업무에서 가장 크게 막히는 곳 |
| G3 | 학습·계획 연결 | 없음 | P0 | 기존 기능 연결 위주 |
| G4 | 실행 중 지시 추가(steer) | 없음 | P1 | 루프 내부 변경 |
| G5 | 라운드 중간 저장 | 없음 | P1 | 기존 체크포인트 재사용 |
| G6 | 외부 도구 호출 보호 | 없음 | P1 | 읽기 도구만 |
| G7 | 요구사항별 충족 판정 | 없음 | P1 | 모델 문구 변경, 측정 필수 |
| G8 | 외부 작업자 위임 | G1, G2 | P2 | 별도 합의 후 |
| M | 측정 | 없음 | P0 | 서버에서만 가능 |

권장 순서: G1 → G2 → G3 → M(1차) → G5 → G4 → G6 → G7 → M(2차).

## 3. 작업별 명세

### G1. 명령 허용 목록

- **목표:** 에이전트가 실행할 수 있는 명령을 호스트가 정한 형태로만 제한한다. 셸 문자열이 아니라 인자 배열(argv)만 받는다.
- **근거:** DeepSeek Harness `docs/defensive-patterns/general.md`(하위 프로세스에 비밀 환경변수 제거, 예측 불가 임시 경로), 2026-12-10 검토의 결정적 검사 원칙.
- **새 파일:** `src/lacore/commands.py`
- **설계:**
  - `CommandRule(program, args_pattern, readonly, max_runtime)`: `program`은 절대 경로 또는 PATH에서 찾은 실행 파일 이름. `args_pattern`은 인자 하나하나에 대한 정규식 목록 또는 호출 가능한 검사 함수.
  - `CommandPolicy(rules, max_args=32, max_len=400)`의 `check(argv) -> (ok, reason, rule)`: 목록 밖 프로그램, 셸 메타문자(`;|&$\`<>`), 줄바꿈, 비밀값 모양 경로(`.ssh`, `*.pem`, `*token*` 등)를 거부한다. 판단이 안 서면 거부한다.
  - `clean_env()`: 상속 환경변수에서 `KEY`, `SECRET`, `TOKEN`, `PASSWORD`가 들어간 이름을 뺀다.
  - `command_tools(policy)`: `run_command(argv)` 도구. 규칙이 읽기 전용이면 kind `read`, 아니면 kind `exec`(승인 필요). 출력은 앞뒤 일부만 남기고 줄인다.
- **테스트(필수):** 목록 밖 프로그램 거부, 셸 메타문자 거부, 인자 패턴 불일치 거부, 비밀 경로 거부, 비밀 환경변수가 자식 프로세스에 안 넘어감(자식에서 `os.environ` 출력해 확인), 쓰기 규칙은 `PolicyGate`에서 PENDING, 시간 초과 시 프로세스가 실제로 종료됨.
- **완료 기준:** 위 테스트 통과, 뮤테이션으로 각 거부 규칙이 테스트에 걸림, 전체 테스트 통과(3.11·3.13).
- **하지 말 것:** `shell=True`, 모델이 만든 문자열을 그대로 실행, 기본 허용 목록에 쓰기 명령 넣기.

### G2. 장기 실행 작업

- **목표:** 오래 걸리는 명령을 띄워 두고 작업을 대기시켰다가, 끝나면 작업을 깨워 결과를 확인하게 한다. 재시작 후에도 상태를 잃지 않는다.
- **근거:** DeepSeek Harness `packages/jobs/jobs/README.md`(작업 id, 출력 읽기, 대기, 취소, 완료 이벤트), hermes-agent `gateway/AGENTS.md` "Background process notifications".
- **새 파일:** `src/lacore/jobs.py`
- **설계:**
  - `JobManager(directory, policy: CommandPolicy, max_jobs=4, lifetime=24h, max_output=8MiB, workdir_root=None)`: `start(argv, task_key) -> job_id`(G1 검사 통과 필수), `status(id)`, `output(id, tail_lines)`, `cancel(id)`, `finished_since(ts)`.
  - 상태 파일 `jobs/<id>.json`(0600): argv, 시작 시각, pid, 상태(running/done/failed/cancelled/lost), 종료 코드. 출력은 `jobs/<id>.out`(0600, 크기 상한·회전).
  - 시간 제한: `lifetime`(초, 기본 24시간)은 `JobManager` 생성자 인자이며 설정 파일로는 바꾸지 않는다. 감독 프로세스(`_jobrunner.py`)가 시작 시점부터 스스로 강제한다. 조회가 없어도 마감에 `.timeout` 표식과 종료 파일을 쓰고 명령과 그 자손을 종료한다. `CommandRule.max_runtime`은 한 번의 호출 안에서 끝나는 명령(`run_command`)의 제한이며 작업에는 쓰지 않는다.
  - 작업 폴더: 작업마다 `tempfile.mkdtemp`로 만든 소유자 전용 폴더에서 실행한다(상태 폴더 밖). 끝났을 때 비어 있으면 지우고, 파일이 남아 있으면 보존하며 기록에 위치와 파일 수를 남긴다(`leftover`). 보존 폴더는 자동으로 지우지 않는다. 지우려면 `clean_workdir(job_id)`를 호출한다. 파일이 없어도 지우지 못한 폴더(사용 중이거나 빈 하위 폴더만 있는 경우)는 `busy`로 기록하며, 이것도 `clean_workdir` 요청으로만 지운다. 일부라도 남으면 `False`를 돌려주고 상태(`kept`·`busy`)를 그대로 두므로 다시 요청할 수 있다. `jobs` 폴더를 가리키는 경로 모양 인자(`--x=값` 포함)는 시작 전에 거부한다. 인자 검사일 뿐 샌드박스가 아니다.
  - 취소: 감독 프로세스가 없어진 것을 확인해야 `cancelled`로 기록한다. 아직 살아 있으면 `running`으로 두고 사유에 미확인이라고 적는다(시간 제한은 계속 적용되고 다시 취소할 수 있다). 감독 프로세스는 없어졌지만 종료 명령이 실패를 알렸으면 `lost`다. Windows에서 Job Object를 쓸 수 없으면 `taskkill /T`로 종료하며, 부모가 먼저 끝난 자손은 찾지 못한다고 답에 적는다.
  - 보존 폴더 조회: `kept_folders(task_key=None)`가 남아 있는 작업 폴더의 개수(`folders`, 그중 `busy`), 파일 수, 바이트 수를 부를 때마다 디스크에서 다시 센다. 아무것도 지우지 않는다. `busy`(파일이 없지만 지우지 못한 폴더)도 포함한다. 링크는 따라가지 않는다. 읽지 못한 항목이 있으면 `unreadable`에 세며 이때 합계는 하한값이다. 기록에는 있지만 이미 없는 폴더는 `gone`에 따로 센다. 바이트 수는 파일 길이의 합이며 디스크 점유량이 아니다. 라이브러리 메서드이며 모델에게 주는 도구가 아니다.
  - 취소 요청 기록: 종료를 시도하기 전에 `cancel_requested`(요청 시각)를 먼저 저장하고 상태는 `running`으로 둔다. 호스트가 도중에 죽어도 요청 사실이 남고, 그 뒤 `done`·`failed`·`lost`로 끝나면 사유에 "cancel requested"가 붙는다. 이 저장이 실패해도 종료는 시도한다.
  - 출력 저장 실패: 출력 파일을 열기·쓰기·크기 정리·닫기 중 어느 것이 실패해도 그 출력만 버리고 파이프는 계속 읽는다. 시간 제한과 종료 코드 기록은 그대로다. 빠진 출력이 있으면 빈 파일 `jobs/<id>.partial`을 만들고, 사유와 `output`에 빠졌다고 적는다. 표식도 만들 수 없으면 빠진 사실이 남지 않는다. 종료 파일까지 쓸 수 없으면 `lost`다. 크기 정리가 계속 실패하면 상한의 약 2배에서 저장을 멈춘다. 감독 프로세스가 예상 밖 오류로 끝날 때는 먼저 명령과 그 자손을 종료한다(강제 종료 신호로 감독 프로세스만 죽은 경우는 해당하지 않는다).
  - 재시작 시: pid가 없거나 다른 프로세스면 `lost`로 표시한다. 결과를 모르므로 다시 실행하지 않는다.
  - 도구: `job_start`(kind `exec`, 승인 필요. 읽기 전용 규칙이면 `read`), `job_status`, `job_output`, `job_cancel`.
  - 작업 모드 연결: 에이전트가 `job_start` 후 판정자가 wait를 내면 지금처럼 `waiting`이 된다. 추가로 `TaskAgent.due()`가 "그 작업이 시작한 job이 끝났는가"도 깨움 조건으로 본다. 깨울 때 메모 상수 `NOTES["job"]`에 "끝난 job의 상태와 출력을 먼저 확인하라"를 넣는다.
- **접점:** `taskbot.TaskAgent.due`, `taskbot.NOTES`, `gateway.Gateway.tick`.
- **테스트(필수):** 짧은 실제 프로세스(`python -c "import time; time.sleep(0.2); print('ok')"`)로 시작 → 완료 → 출력 확인, 정책 위반 argv 거부, 재시작 시뮬레이션에서 `lost` 표시와 재실행 안 함, job 완료가 대기 중 작업을 깨움, 취소 시 프로세스 종료 확인, 출력 파일 0600.
- **완료 기준:** 위 테스트와 뮤테이션 통과. 예제 봇(`examples/bot/telegram_bot.py`)에 허용 목록 예시를 주석으로 추가.
- **하지 말 것:** 끝나지 않은 job을 재시작 후 다시 띄우기, 출력 전체를 모델에 넣기.

### G3. 학습·계획 연결

- **목표:** 끝난 작업에서 배운 절차를 다음 작업이 쓰게 하고, 긴 작업은 계획판으로 단계를 유지한다.
- **근거:** hermes-agent 사후 리뷰(2026-12-03 ROADMAP C4), 이 저장소의 `Automation`이 이미 하는 방식(`automation.py`의 `learner` 처리).
- **접점:** `learn.Reviewer.review`, `learn.SkillStore.index_block`·`record`·`tool`, `context.PlanBoard`, `goal.GoalLoop(plan=...)`, `taskbot.TaskAgent._run`, `taskbot.TaskAgent._end`.
- **설계:**
  - `TaskAgent(reviewer=None, skills=None, plan=False)` 옵트인 인자 추가.
  - `skills`가 있으면 새 작업의 system 문구에 `skills.index_block()`을 붙이고, 작업 레지스트리에 `skills.tool()`을 더한다.
  - 작업이 `done`·`unverified`·`failed`로 끝나면 `reviewer.review(messages, succeeded=(status == "done"), allow_auto=False)`를 백그라운드 스레드에서 실행한다. 보고는 기다리지 않는다. 제안된 스킬은 사람이 승인해야 쓰인다(`allow_auto=False`).
  - 작업 중 불러 쓴 스킬은 결과에 따라 `skills.record(name, success, calls)`로 점수를 남긴다.
  - `plan=True`면 작업마다 `PlanBoard`를 만들어 `GoalLoop`에 넘긴다(작업 세션 id 기준).
- **테스트(필수):** 끝난 작업 뒤 리뷰가 한 번 호출됨(가짜 Reviewer), 리뷰 실패가 보고를 막지 않음, 스킬 목록이 다음 작업 system에 들어감, 사용한 스킬의 성공·실패가 기록됨, 계획판 도구가 작업 레지스트리에만 생기고 호스트 레지스트리는 그대로임.
- **완료 기준:** 테스트·뮤테이션 통과. 효과 측정은 M에서 "같은 과제 2회차 호출 수"로 한다.

### G4. 실행 중 지시 추가 (steer)

- **목표:** 작업이 도는 중에 사용자가 보낸 말을 다음 모델 요청에 넣는다. 들어가지 못하면 잃지 않고 다음 턴으로 넘긴다.
- **근거:** hermes-agent `gateway/run_busy.py`(steer 실패 시 queue로 강등, 하위 에이전트·압축 중에는 interrupt를 queue로 강등), DeepSeek Harness `agent.inject()`(다음 요청에 들어감).
- **접점:** `loop.AgentLoop._drive`의 반복 시작 부분(취소 확인 직후), `gateway.Gateway._submit`, `taskbot.TaskAgent`.
- **설계:**
  - `AgentLoop(inbox=None)`: `inbox(session_id) -> list[str]` 호출 가능 객체. 반복마다 꺼내서 사용자 메시지로 붙인다. 마지막 메시지가 사용자면 합치고, 도구 결과 다음이면 새 사용자 메시지로 붙인다. 머리 문구는 상수 `STEER_HEADER`로 둔다.
  - `Gateway(busy="steer")`: 실행 중이면 `agent.steer(key, text)`를 부르고, False가 오면 기존 queue로 처리한다.
  - `TaskAgent.steer(key, text)`: 작업별 메모리 큐에 넣는다. 라운드가 끝날 때 남아 있으면 다음 라운드 메모에 합친다.
- **테스트(필수):** 실행 중 보낸 말이 다음 요청 메시지에 있음, 메시지 역할 교대가 깨지지 않음, 실행이 끝나 못 넣은 말은 다음 턴으로 넘어감(유실 0), steer 미지원 에이전트면 queue로 처리됨.
- **완료 기준:** 테스트·뮤테이션·골든 검토 통과.

### G5. 라운드 중간 저장

- **목표:** 라운드 도중 프로세스가 죽어도 그 라운드에서 실행된 도구 결과를 잃지 않는다.
- **근거:** DeepSeek Harness "Model-visible means logged"(`docs/architecture.md`), 이 저장소의 `resume.CheckpointStore`.
- **접점:** `goal.GoalLoop.__init__`(지금은 `checkpoint=`를 거부함), `goal.GoalLoop._drive`의 `self._loop().run(...)` 호출, `loop.AgentLoop.resume_checkpoint`, `taskbot.TaskAgent.recover`.
- **설계:**
  - `GoalLoop(checkpoint=store, run_prefix=None)`: 턴마다 `run_id = f"{run_prefix}:{turn}"`로 `AgentLoop.run(..., run_id=...)`을 부른다.
  - `TaskAgent(checkpoint=store)`: 작업마다 `run_prefix = f"task:{id}"`. 복구 시 가장 최근 체크포인트가 있으면 그 메시지 목록을 GoalOutcome 상태 메시지에 이어 붙인 뒤 "상태부터 확인" 메모로 재개한다.
  - 응답 없는 도구 호출은 기존 `repair_history`처럼 "적용됐을 수 있으니 확인하라" 합성 결과로 채운다.
- **테스트(필수):** 도구 실행 직후 강제 중단(예외 주입) → 재시작 → 그 도구 결과가 메시지에 있음, 같은 쓰기 도구가 다시 실행되지 않음, 체크포인트 저장 실패가 작업을 멈추지 않음(`on_error="ignore"`).
- **완료 기준:** 테스트·뮤테이션 통과.

### G6. 외부 도구 호출 보호

- **목표:** 외부 시스템이 느리거나 죽었을 때 같은 실패를 반복 호출하지 않는다.
- **근거:** 공개 자료 기준의 일반 패턴(짧은 캐시, 같은 요청 합치기, 연속 실패 시 차단 후 반개방 시험). 수치는 호스트 설정으로 받는다.
- **새 파일:** `src/lacore/toolguard.py`
- **설계:** `guard(spec, ttl=600, fail_threshold=3, open_seconds=60, negative_ttl=60) -> ToolSpec`. kind가 `read`인 도구에만 적용한다(아니면 `ValueError`). 키는 도구 이름 + 정렬된 인자 JSON이다. 차단 중에는 "잠시 차단됨, n초 뒤 재시도 가능"을 실패 결과로 돌려주고, 그러면 도구 회복 안내(`alternatives`)가 이어서 붙는다.
- **테스트(필수):** 같은 인자 두 번째 호출은 캐시, 3회 연속 실패 후 차단, 차단 시간 뒤 한 번만 시험, 쓰기 도구에 적용 시 거부, 동시 호출이 한 번으로 합쳐짐.
- **완료 기준:** 테스트·뮤테이션 통과. `kbfinder_tools`와 MCP 읽기 도구에 옵트인으로 연결.

### G7. 요구사항별 충족 판정

- **목표:** 여러 요구가 섞인 일에서 일부만 하고 `[완료]`가 나오는 것을 막는다.
- **근거:** 공개 저장소 기준의 일반 원칙("문서 수가 충분해 보여도 요구 충족은 아니다"). 구현은 이 저장소 판정자 구조를 따른다.
- **접점:** `goal.Contract`, `goal.JUDGE_SYSTEM`, `goal.GoalLoop._drive`의 판정 처리.
- **설계:** `Contract.requirements: tuple[str, ...]`(선택). 있으면 판정자가 항목별로 `met/unmet`과 근거 한 줄을 JSON으로 내고, 하나라도 `unmet`이면 `continue`와 빠진 항목 목록을 다음 턴 메모에 넣는다. 요구 항목을 모델이 뽑게 할지는 별도 옵션으로 두고 기본은 끈다.
- **테스트(필수):** 한 항목 unmet이면 done이 아님, 판정 JSON이 깨지면 기존 "판정 불가" 처리, requirements가 없으면 기존 동작과 같음(회귀).
- **완료 기준:** 테스트·뮤테이션·골든 검토 통과. 기본값 켜기는 M 결과로 결정.

### G8. 외부 작업자 위임 (P2, 착수 전 합의 필요)

- **목표:** 코드 수정 같은 긴 작업을 별도 프로세스 작업자(예: 사내에서 허용된 코딩 에이전트 CLI)에게 맡기고, 결과를 코어가 검증한 뒤에만 완료 처리한다.
- **근거:** Orca 작업자 위임 가이드(작업자가 결과물을 소유하고, 수정 시도 횟수에 상한), DeepSeek Harness 외부 프로세스 하위 에이전트.
- **전제:** G1·G2. 어떤 작업자 프로그램을 허용할지, 작업 디렉터리를 어떻게 격리할지 사용자와 먼저 정한다.

## 4. 측정 (M)

서버(내부 모델 접근 가능)에서만 한다. 평가 질문과 실제 대화는 서버 밖으로 내보내지 않는다.

1. **과제 세트:** 실제 업무 과제 20~30건을 벤치 형식(JSONL)으로 만든다. 한 줄 예시:
   ```json
   {"id": "ops-01", "tier": "gold", "kind": "positive", "query": "<맡길 일>", "groups": [["<결과에 반드시 있어야 할 표현>"]], "criteria": ["<사람이 보는 완료 기준>"]}
   ```
   AIBox·kb-finder의 기존 평가 세트를 옮길 때는 정답을 원본 데이터에서 다시 계산한 것만 `gold`로 표시한다.
2. **실행:** 먼저 과제 파일을 검사한다(요청을 보내지 않는다). 질문만 되풀이해도 통과하는 채점 규칙이 있으면 고친 뒤에 실행한다.
   ```bash
   python3 -m lacore.bench --cases ops.jsonl --validate
   python3 -m lacore.bench --cases ops.jsonl --runner loop,task --repeats 3 --judge-role reasoning --save-answers --out results/
   ```
   - `--save-answers`가 없으면 보고서에 답변 본문이 없어 4단계(사람이 거짓 완료를 세는 일)를 할 수 없다.
   - `task` 실행기의 답변은 목표 원문과 "검증:" 줄을 함께 담는다(`taskbot.py`의 `TEXTS`, `bench.py`의 task 실행기). 질문에 있는 표현이 규칙 채점에 걸려 쉽게 통과하고, 판정자가 "검증:" 줄에 끌릴 수 있다. 위 `--validate`를 건너뛰지 않는다. 채점 대상을 최종 답변 본문으로 한정하는 일은 bench 확장과 함께 정한다(보류).
3. **기록:** `results/bench-loop.json`, `results/bench-task.json`, 출력된 비교 결과, 사용한 모델과 설정.
4. **거짓 완료율:** `task` 결과 중 `[완료]` 보고를 사람이 전부(30건 이하면) 또는 표본으로 확인해 센다. 실사용에서는 `/label`과 `/labels`로 같은 값을 잰다.
5. **판정 규칙:** 완수율이 높아도 거짓 완료율이 나빠지면 채택하지 않는다. G3·G7처럼 모델 문구가 바뀌는 작업은 이 비교를 통과해야 기본값을 켠다. 아래를 실행 전에 정해 적어 둔다.
   - **거짓 완료율 공식:** `[완료]`로 보고된 것 중 사람이 correct가 아니라고 라벨한 것 ÷ `[완료]` 보고 수. 반복마다 센 값을 합치되, 과제별로 묶어 비교한다(3회 반복은 독립 표본이 아니다). **[제안]** `partial`은 거짓 완료로 계산한다. (사용자가 확정하기 전까지 제안값이다.)
   - **`[검증 안 됨]` 비율을 같이 보고한다.** 완료를 `[검증 안 됨]`으로 돌리기만 해도 거짓 완료율은 공짜로 내려간다. 거짓 완료율과 `[검증 안 됨]` 비율, 완수율을 한 표에 둔다.
   - **채택 조건:** 완수율 개선의 최소 폭, 허용하는 거짓 완료 증가(예: 후보가 기준보다 나쁘지 않거나 차이가 0건), 신뢰구간 보고 여부를 숫자로 정한다. **[제안]** 거짓 완료율 5% 이하이면서, 실제 달성률(최종 상태가 맞은 비율)이 일반 대화 모드(`loop` 실행기)보다 낮지 않을 것. `loop`는 완료를 주장하지 않으므로 완수율로는 비교할 수 없다. (사용자가 확정하기 전까지 제안값이다.)
   - **표본 크기의 한계:** `compare`의 부호 검정은 결과가 바뀐 과제만 센다. 20~30건에서는 큰 차이만 보인다(예: 8승 1패는 p=0.035, 7승 1패는 p=0.070, 8승 2패는 p=0.109). `[완료]` 30건 중 거짓 3건이면 95% 구간이 대략 3.5~25.6%라 5%와 10%를 구분하지 못한다. 보고서에 구간을 함께 적는다. (수치는 Opus 검토의 계산이며 이 저장소에서 따로 재계산하지 않았다 [unverified].)
   - **판정자:** 루프 안 판정자와 bench 판정자가 같은 `reasoning` 역할이면 오류가 같이 간다. 사람 라벨은 실행기 이름을 가리고, 표본 일부는 두 사람이 보고 불일치를 조정한다.

## 5. 작업 지시 템플릿

아래를 복사해 `{ID}`만 바꿔 맡긴다.

```text
[작업 지시] AI-Agent-Core {ID}

기준: docs/GAP_FILL_GUIDE.md 의 {ID} 명세와 §1 공통 규칙. 설계 기준은 docs/GUIDELINE_AGENT_CORE.md.
브랜치: feat/bot-gateway 에서 새 브랜치 feat/{ID}-<짧은이름> 을 만든다.

1. 명세의 "접점" 함수들을 먼저 읽고, 명세와 실제 코드가 다르면 차이를 보고한 뒤 멈춘다.
2. 명세의 설계대로 구현한다. 새 기능은 옵트인(기본 꺼짐)으로 넣는다.
3. 명세의 "테스트(필수)"를 모두 작성한다.
4. 검증: PYTHONPATH=src python -m unittest discover -s tests (3.11 이상). 새 가드를 하나씩 되돌려 테스트가 실패하는지 확인한다.
5. 모델에게 보이는 문구를 바꿨다면 골든 차이를 보고서에 붙이고, 검토 후에만 LACORE_UPDATE_GOLDEN=1 로 갱신한다.
6. 로컬 브랜치에 커밋한다. push·머지는 하지 않는다.
7. 보고: 변경 파일, 테스트 결과 마지막 3줄, 뮤테이션 결과(가드 이름별 killed/survived), 명세와 달라진 점과 이유, 남은 위험.
```

## 6. 보고 형식

| 항목 | 내용 |
|---|---|
| 변경 | 파일과 요지 |
| 검증 | 전체 테스트 결과, 뮤테이션 결과, 골든 차이 |
| 명세와 다른 점 | 무엇을 왜 바꿨는지 |
| 남은 위험 | 확인 못 한 것은 [unverified]로 표시 |
