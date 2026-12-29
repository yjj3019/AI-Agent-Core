# 소규모 시험 실행 안내서 (`lacore.taskbench --run --stage pilot`)

**이 문서는 준비용이다.** 측정 M의 실행은 보류 상태이며, 실행 승인을 받은 뒤에만 5단계를 진행한다. 이 문서의 명령은 가짜 서버로만 확인했고 실제 모델 서버에서는 실행한 적이 없다.

- 대상: Linux 서버의 `bash`. 같은 터미널에서 위에서부터 차례로 붙여 넣는다.
- `<...>`는 자리표시다. 실제 주소·모델 이름·경로를 이 문서나 저장소에 적지 않는다.
- 보내는 요청: 한 번에 1건, 재시도 없음. 예상 약 70회, 상한 250회.
- 결과는 가짜 도구 기반이며 실제 업무 완수율이 아니다. 첫 측정은 기준선이고 합격·불합격을 판정하지 않는다.

## 1. 코드 준비

Python 3.11 이상과 git이 필요하다. 추가 패키지는 없다.

```bash
WORK='<작업_폴더>'          # 코드를 둘 폴더 (새 폴더)
COMMIT='<커밋_해시>'        # 승인받은 커밋
REPO='<저장소_주소>'        # 또는 옮겨 온 묶음 파일의 경로
```

```bash
python3 -c 'import sys; print(sys.version); assert sys.version_info >= (3, 11)'
git clone "$REPO" "$WORK" && cd "$WORK" && WORK=$PWD && git checkout --detach "$COMMIT"   # WORK를 절대 경로로 바꾼다
export PYTHONPATH="$WORK/src"
git status --short; git rev-parse HEAD
```

`git status`에 아무것도 나오지 않고 해시가 승인받은 커밋과 같아야 한다. 서버에서 GitHub에 접속할 수 없으면 다른 PC에서 `git bundle create lacore.bundle HEAD main`으로 묶어 옮긴 뒤 `REPO`에 그 파일의 경로를 넣는다.

## 2. 주소·토큰·모델 입력

주소와 토큰은 옵션으로 줄 수 없고 환경변수로만 받는다. `read`로 입력하면 값이 셸 기록에 남지 않고, 토큰은 화면에도 보이지 않는다. **세 줄을 한 줄씩 실행한다.** 한꺼번에 붙여 넣으면 다음 줄이 입력값으로 들어간다.

```bash
IFS= read -rp  '주소(http(s)://…/v1): ' LACORE_BENCH_URL
```

```bash
IFS= read -rsp '토큰(없으면 Enter): ' LACORE_BENCH_TOKEN; echo
```

```bash
IFS= read -rp  '모델 이름: ' MODEL
```

```bash
export LACORE_BENCH_URL LACORE_BENCH_TOKEN
OUT='<결과_폴더>'           # git 작업 폴더 밖. 안쪽이면 명령이 거부한다
```

- 주소는 `/chat/completions` 바로 앞까지 적는다(보통 `/v1`로 끝난다). 주소 안에 계정·토큰·`?` 뒤의 값을 넣으면 거부한다.
- `export LACORE_BENCH_TOKEN=값`처럼 직접 쓰지 않는다. 셸 기록에 남는다.
- 사설 인증서를 쓰는 https 서버면 `export SSL_CERT_FILE='<CA_파일>'`을 추가한다.

## 3. `--window` 값 확인

lacore가 모르는 모델은 `--window`가 없으면 시작하지 않는다. 아래 명령은 모델 목록을 1회 조회한다. 토큰은 표준 입력으로 넘기므로 프로세스 목록(`ps`)에 보이지 않는다.

```bash
{ printf 'url = "%s/models"\n' "${LACORE_BENCH_URL%/}"
  [ -n "$LACORE_BENCH_TOKEN" ] && printf 'header = "Authorization: Bearer %s"\n' "$LACORE_BENCH_TOKEN"
} | curl -sS --fail --noproxy '*' --max-time 30 -K - | python3 -c '
import json, sys
for m in json.load(sys.stdin)["data"]:
    print(m["id"], next((m[k] for k in ("max_model_len", "context_length", "max_context_length") if m.get(k)), "길이 정보 없음"))'
```

- 모델 이름 옆의 숫자를 쓴다. `길이 정보 없음`이면 서버 운영자에게 실제 설정값(vLLM이면 `--max-model-len`)을 확인한다. **추측해서 넣지 않는다.**
- 모델 카드의 최대치가 아니라 서버에 설정된 값이어야 한다. 크게 넣으면 400 오류로 중단될 수 있고, 작게 넣으면 결과가 나빠질 수 있다.
- 답변 한 번의 최대 길이는 이 값의 10%로 정해진다(추론이 긴 모델로 등록된 것은 25%).

```bash
WINDOW='<확인한_숫자>'
```

### 추론형 모델의 답변 길이

추론(생각) 과정을 먼저 쓰는 모델은 길이 제한을 생각에 다 써서 답이 비거나 잘릴 수 있다. 작업 모델의 한도는 `--max-tokens`(지정하지 않으면 위의 10% 또는 25%), 판정 모델의 한도는 `--judge-max-tokens`(지정하지 않으면 4096)로 정한다. 둘 다 `WINDOW`의 절반 이하여야 하며, 넘으면 아무 요청도 보내지 않고 종료 코드 2로 끝난다.

```bash
EXTRA=''      # 추론형 모델일 때의 예: EXTRA='--max-tokens 8000 --judge-max-tokens 8000'
```

- 8000은 예시이며 측정으로 정한 값이 아니다. 모델 카드나 운영 경험으로 정하고, `WINDOW`의 절반을 넘기지 않는다.
- `--max-tokens`를 키우면 그만큼 대화를 더 일찍 압축한다.
- 판정 모델의 답이 비고 잘리면 한 번 더 요청한다. 이때 길이는 지정한 값보다 작아지지 않으며, `WINDOW`가 크면 16384까지 늘 수 있다.
- 실제로 보낸 값은 결과 화면의 `보낸 답변 최대 길이`와 결과 파일에 남는다.

## 4. 사전 점검

```bash
( cd "$WORK/tests" && python3 -m unittest test_taskbench test_taskbench_run 2>&1 | tail -3 )
[ -n "$LACORE_BENCH_URL" ] && [ -n "$MODEL" ] && echo "주소·모델 입력됨"
[ -n "$LACORE_BENCH_TOKEN" ] && echo "토큰 입력됨" || echo "토큰 없음"
case "$WINDOW" in ''|*[!0-9]*) echo "WINDOW가 숫자가 아님";; *) echo "window $WINDOW";; esac
mkdir -p "$OUT" && chmod 700 "$OUT" && git -C "$OUT" rev-parse --show-toplevel 2>/dev/null && echo "git 폴더 안: 다른 곳으로 바꿀 것"
df -h "$OUT" | tail -1
```

첫 줄의 테스트는 이 서버 안의 가짜 서버만 쓰며 `OK`로 끝나야 한다. 다음을 모두 확인한 뒤 진행한다.

- [ ] 측정 M의 실행 승인을 받았다.
- [ ] 서버 운영자에게 예상 약 70회, 상한 250회, 동시 1건임을 알렸다.
- [ ] 같은 모델 서버에 다른 측정이나 큰 작업이 돌고 있지 않다.
- [ ] 연결이 끊겨도 계속되도록 `tmux`나 `screen` 안에서 실행한다. (새로 연 터미널에는 앞에서 입력한 값이 없을 수 있다. 그 안에서 `WORK='<코드를_받은_폴더의_절대_경로>'; cd "$WORK"; export PYTHONPATH="$WORK/src"`를 실행하고, 2단계와 3단계의 `WINDOW`, `EXTRA`를 다시 입력한다.)

## 5. 실행 (승인 뒤에만)

```bash
python3 -m lacore.taskbench --run --stage pilot --model "$MODEL" --window "$WINDOW" \
  --max-calls 250 --confirm --out "$OUT" --keep-text $EXTRA; echo "종료 코드 $?"
```

실행이 하나 끝날 때마다 한 줄씩 나온다. 모두 10줄이다(과제 5개 × loop·task).

| 종료 코드 | 뜻 | 할 일 |
|---|---|---|
| 0 | 끝까지 실행됨 | 6단계 |
| 3 | 중단됨 (이유가 함께 나옴) | 이유를 보고한다. 바로 다시 실행하지 않는다 |
| 2 | 시작하지 못함 (옵션·주소·폴더) | 안내문대로 고친다 |

스스로 중단하는 조건: 인증 오류·없는 모델(즉시), 요청 오류 400·스키마 오류(1건), 연속 장애 2회, 승인 없는 변경 1건, 호출 상한.

기본으로 환경의 프록시 변수를 쓰지 않는다. 프록시를 거쳐야만 닿는 서버일 때만 `--use-env-proxy`를 붙인다. 응답이 느린 서버는 `--timeout 초`로 요청별 제한(기본 600초)을 바꾼다.

## 6. 결과 확인

```bash
RESULT=$(ls -t "$OUT"/taskbench-pilot-*.jsonl | grep -v '\.text\.jsonl$' | head -1)
python3 -m lacore.taskbench --show "$RESULT"
ls -l "$OUT"
```

- `상태: 완료`인지 본다. `중단됨`이면 비율과 비교가 나오지 않으며, 끝난 실행의 건수만 참고한다.
- `전체 측정 전 확인:`에 걸리는 항목이 없는지 본다.
- `길이 제한에 잘린 호출`이나 `판정 사용 불가`가 있으면 **전체 측정으로 넘어가지 않는다.** 아래처럼 한다.
  1. 작업 모델이 잘렸으면 `--max-tokens`를, 판정 모델이 잘렸으면 `--judge-max-tokens`를 약 2배로 늘린다(`WINDOW`의 절반 이하).
  2. 잘림 없이 `판정 사용 불가`만 있으면 길이 문제가 아닐 수 있다. 원문 파일에서 `role`이 `bench-judge`인 답을 읽고 형식을 확인한다.
  3. 이미 절반인데도 잘리면 `WINDOW`와 서버 설정을 운영자와 확인한다.
  4. 다시 실행하는 것은 새 측정이다. 승인을 받고 서버 운영자에게 알린 뒤 한다. 앞의 결과 파일은 지우지 않는다.
- 원문 파일(`….text.jsonl`)에서 답변이 잘리거나 도구 호출 형식이 깨지지 않았는지 10건을 모두 읽는다.
- 주소와 토큰은 가려서 저장하지만, 모델이 다른 형태로 바꿔 쓴 값은 가리지 못한다. 옮기기 전에 확인한다.
- 결과·원문 파일을 **공개 저장소에 커밋하지 않는다.**
- 장애가 난 실행은 바로 끝내므로, 이 측정은 작업 모드의 장애 재시도 효과를 재지 않는다.
- 전체 측정 결과의 표 위에 `주의:`가 있으면 비율에 잘린 답이나 판정하지 못한 실행의 영향이 섞여 있다. 그 비율을 모델의 완수 능력으로 읽지 말고, 적힌 건수와 함께 보고한다.
- 여기서 멈춘다. 전체 측정(`--stage full`)은 따로 승인받는다.

## 7. 중단 방법

실행 중인 터미널에서 `Ctrl+C`를 한 번 누른다. 끝난 실행은 파일에 남고 `중단됨`으로 표시된다. 진행 중이던 요청은 연결을 끊지만, 서버가 생성을 바로 멈추는지는 서버에 달려 있다.

터미널을 쓸 수 없으면 다른 터미널에서 번호를 확인하고 그 프로세스만 멈춘다. 번호가 여러 개면 다른 사람의 측정일 수 있으니 멈추기 전에 확인한다.

```bash
pgrep -af '^[^ ]*python[^ ]* -m lacore.taskbench --run'
```

```bash
kill -INT '<위에서_확인한_번호>'
```

## 8. 정리

```bash
unset LACORE_BENCH_URL LACORE_BENCH_TOKEN MODEL WINDOW EXTRA
```
