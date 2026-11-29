# 녹음 자동 전사 (meeting-transcriber)

애플워치 음성 메모가 맥미니에 동기화되면 자동으로 감지해 텍스트로 전사하고, 전사 파일 2종(`.txt`, `.meta.json`)을 구글 드라이브 동기화 폴더에 적재한다. 요구사항은 [SPEC.md](SPEC.md)에 있다.

```
워치 녹음 → iCloud 동기화 → 맥미니 음성 메모 폴더
  → launchd(WatchPaths + 15분 주기) → run.sh --scan
  → 해시 중복 제거 → 크기 안정 판정 → ffmpeg 16kHz 모노 mp3 → (24MB 초과 시 분할)
  → STT(openai | local) → 사전 치환 → 전사 파일 생성
  → (선택) Claude Code 로 회의록 요약 → .summary.md, INDEX.md
  → Drive for desktop 폴더 복사/검증 → SQLite 이력, 알림
```

## 1. 준비물

| 항목 | 설치 |
| --- | --- |
| Homebrew | https://brew.sh |
| Python 3.11+ | `brew install python@3.12` |
| ffmpeg, ffprobe | `brew install ffmpeg` |
| Google Drive for desktop | 설치 후 로그인, 대상 폴더 생성 |
| (local 엔진) whisper.cpp | `brew install whisper-cpp`, 모델 파일 별도 다운로드 |

맥미니 설정:

- 절전 해제: `sudo pmset -a sleep 0`
- 자동 로그인: 시스템 설정 > 사용자 및 그룹 > 자동 로그인. LaunchAgent는 로그인한 사용자 세션에서만 돈다. FileVault가 켜져 있으면 자동 로그인이 불가하니 재부팅 후 한 번 로그인해야 감시가 재개된다.

## 2. 설치

```bash
cd <프로젝트 폴더>
cp config.example.yaml config.yaml     # 이미 있으면 생략
open -e config.yaml                     # 아래 3절의 필수값 채우기
```

**전체 디스크 접근 권한**을 먼저 준다. 음성 메모 폴더(`~/Library/Group Containers/group.com.apple.VoiceMemos.shared`)는 macOS 보호 영역이다.

시스템 설정 > 개인정보 보호 및 보안 > 전체 디스크 접근 권한 에 추가:

1. 터미널 앱 (설치와 수동 실행용)
2. python3 실제 실행 파일: `python3 -c 'import os,sys;print(os.path.realpath(sys.executable))'` 결과 경로. Finder에서 `Cmd+Shift+G`로 이동해 추가
3. `/bin/bash`

OpenAI 키를 키체인에 저장한다 (engine: openai). 키는 프롬프트로 입력되며 셸 기록에 남지 않는다.

```bash
security add-generic-password -a "$USER" -s meeting-transcriber-openai -T /usr/bin/security -w
```

`-s` 값은 `config.yaml`의 `secrets.openai.keychain_service`와 같아야 한다. 환경변수 `OPENAI_API_KEY`도 읽지만 launchd에는 셸 환경변수가 전달되지 않으므로 운영에서는 키체인을 쓴다.

```bash
bash install.sh          # 의존성(--user) 설치, 폴더 생성, 첫 설치 시 기존 녹음 제외 여부 질문, launchd 등록
./verify.sh --online     # 환경 점검. 실패 0 이어야 한다
./run.sh --dry-run       # API 호출 없이 감시 폴더/설정/전처리 확인
```

첫 설치에서 "기존 녹음은 전사하지 않을까요?"에 Y(기본)를 고르면 현재 폴더의 녹음이 모두 `skipped(baseline)`로 기록되고 이후 새 녹음만 처리된다. N을 고르면 백로그 전체를 `budget.monthly_cap_usd`까지 전사한다.

Homebrew Python은 PEP 668 때문에 `pip install --user`를 거부한다. 이때 install.sh는 `--break-system-packages`를 붙여 사용자 site-packages(`~/Library/Python/3.x`)에만 설치한다. Homebrew 쪽 패키지는 건드리지 않는다.

## 3. 설정 (config.yaml)

필수값이 비어 있으면 어느 키가 없는지 출력하고 종료한다.

| 키 | 설명 |
| --- | --- |
| `paths.watch_dirs` | 감시 폴더 목록. 하위 폴더까지 재귀 스캔. 확장자 .m4a .mp3 .wav .aac .caf .qta (최신 음성 메모는 .qta) |
| `paths.output_dir` | 로컬 전사 파일 위치 |
| `paths.archive_dir` | 원본 사본 보관 위치. `null`이면 보관 안 함 |
| `paths.work_dir` / `failed_dir` / `log_dir` / `state_db` | 임시 파일·락 / 실패 큐 / 로그 / 이력 DB |
| `drive.target_dir` | Drive for desktop 로컬 폴더. 예: `~/Library/CloudStorage/GoogleDrive-me@gmail.com/내 드라이브/회의록`. **자동 생성하지 않는다** |
| `drive.keep_local` | `false`면 드라이브 복사 검증 후 로컬 전사 파일 삭제 |
| `stt.engine` | `openai`(빠름, 외부 전송) / `local`(whisper.cpp, 외부 전송 없음. 대외비 회의용) |
| `stt.model` | `whisper-1`(구간 타임스탬프 있음), `gpt-4o-transcribe`, `gpt-4o-mini-transcribe`(타임스탬프 없음) |
| `stt.language` | `ko` 권장. `null`이면 자동 감지 |
| `stt.prompt` | 고유명사 힌트 |
| `budget.monthly_cap_usd` | 월 누적 비용 상한. 다음 파일의 예상 비용을 더해 넘으면 중단하고 알림 |
| `summary.enabled` | `true`면 전사 후 회의록 요약 (10절) |
| `summary.claude_binary` | Claude Code 실행 파일. launchd 용이라 절대경로. 기본 `~/.local/bin/claude` |
| `summary.model` / `min_duration_sec` | 요약 모델(기본 `sonnet`) / 이보다 짧은 녹음은 요약 안 함(기본 60초) |

`glossary.yaml`: 잘못 인식되는 표현을 교정한다. 대소문자 무시.

```yaml
replacements:
  "엘에스 일렉트릭": "LS ELECTRIC"
hallucinations:          # whisper 가 무음 구간에 지어내는 문구. 지우고, 전부 지워지면 skipped
  - "한글자막 by 한효정"
```

## 4. 명령

```bash
./run.sh                          # = --scan. launchd 진입점
./run.sh --file ~/Desktop/a.m4a   # 단건 강제 처리 (중복 검사 무시)
./run.sh --retry-failed           # 실패 큐 재투입
./run.sh --status                 # 최근 20건, 이번 달/누적 비용
./run.sh --dry-run                # STT·드라이브 복사 없이 전처리까지
./run.sh --mark-existing          # 현재 폴더의 녹음을 모두 skipped 처리 (백로그 방지)
./run.sh --summarize-pending      # 요약이 빠진 전사를 모두 요약 (로그인 복구 후 한꺼번에 채울 때)
./run.sh --config /path/other.yaml --status
```

## 5. 출력

```
{YYYYMMDD}_{HHMM}_{원본파일명슬러그}.txt
{YYYYMMDD}_{HHMM}_{원본파일명슬러그}.meta.json
```

날짜·시각은 녹음 시각. 음성 메모 파일명(`20260921 095356-…`)에서 읽고, 형식이 다르면 원본의 생성 시각을 쓴다(iCloud 로 받은 파일은 생성 시각이 동기화 시각이라 부정확). 슬러그는 확장자를 뗀 원본 파일명에서 공백·특수문자를 하이픈으로 바꾼 것(한글 유지). 같은 이름의 다른 녹음이 이미 있으면 뒤에 해시 6자리를 붙인다. 1시간이 넘는 구간 타임스탬프는 `[1:02:03]` 형식이다.

요약을 켜면 `{같은 이름}.summary.md`와 폴더 전체 목록 `INDEX.md`가 함께 생기고, `.meta.json`에 `title`, `one_line`, `action_items`, `summary_file`이 추가된다 (10절).

`.meta.json`은 후속 모듈의 입력이다. 전사(`transcribe.py`)와 적재(`publish.py`)는 분리되어 있어 요약 단계를 `pipeline.process_file`의 두 호출 사이에 끼울 수 있다. 적재 방식을 Drive API로 바꾸려면 `publish.Publisher`를 구현하고 `make_publisher`만 교체한다.

## 6. 동작 규칙

| 상황 | 처리 |
| --- | --- |
| 이미 `done`/`skipped`/`failed` 인 해시 | 건너뜀. 실패 건은 `--retry-failed`로만 재처리 (15분마다 재과금되는 것을 막기 위함) |
| 크기가 변하는 중 | 10초 간격 최대 6회 확인 후에도 변하면 이번 회차 보류. 다음 기동에서 다시 확인 |
| `min_duration_sec` 미만, 전사 결과 공백 | `skipped`. 파일 생성 안 함 |
| HTTP 5xx, 429, 타임아웃, 네트워크 | 5·15·45초 백오프로 3회 재시도 |
| HTTP 4xx (잘못된 키 등) | 재시도 없이 즉시 실패 |
| 전사/전처리 실패 | 원본을 `failed_dir/<해시12자>/원본명`으로 **복사**, 이력에 사유, 알림 |
| 드라이브 폴더 없음, 복사 검증 실패 | 로컬 전사 파일 유지, 실패 처리. `--retry-failed`는 STT를 다시 하지 않고 재적재만 한다 |
| 동시 실행 | `work_dir/pipeline.lock`. `lock_timeout_sec`가 지난 락은 무효 |
| 원본 녹음 | 어떤 경우에도 삭제·이동하지 않는다 |

Drive for desktop이 클라우드로 올렸는지는 파일시스템에서 알 수 없다. 이 시스템은 로컬 동기화 폴더 복사와 크기 검증까지 책임진다.

## 7. 운영

- 로그: `logs/pipeline.log` (5MB × 5 회전). launchd 자체 출력은 `logs/launchd.*.log`
- 이력 DB: `sqlite3 state/state.db 'select status,count(*) from runs group by 1'`
- launchd 상태: `launchctl print gui/$(id -u)/com.user.meetingtranscriber`
- 즉시 한 번 실행: `launchctl kickstart gui/$(id -u)/com.user.meetingtranscriber`
- 설정 변경 후(특히 `watch_dirs`): `bash install.sh` 재실행으로 plist 재생성
- 등록 해제: `bash install.sh --uninstall`

문제 해결:

| 증상 | 원인/조치 |
| --- | --- |
| 로그에 "접근 권한 거부" | 전체 디스크 접근 권한에 python3 실제 경로와 `/bin/bash` 추가. Python을 업그레이드하면 경로가 바뀌므로 다시 추가 |
| "ffmpeg 를 찾을 수 없습니다" | plist의 PATH 확인. `bash install.sh` 재실행 |
| "OpenAI API 키를 찾을 수 없습니다" | 키체인 서비스명 확인: `security find-generic-password -s meeting-transcriber-openai` |
| 새 녹음이 처리되지 않음 | 음성 메모 앱의 iCloud 동기화 확인. 최신 macOS에서 녹음이 다른 확장자로 저장되는지 `ls` 로 확인 |
| 비용 상한으로 중단 | `--status`로 확인 후 `budget.monthly_cap_usd` 조정. 다음 달에 자동 재개 |
| "회의록 요약 중단: 로그인 필요" 알림 | 터미널에서 `~/.local/bin/claude` 실행 후 로그인. 다음 스캔(15분 이내)에 빠진 요약을 자동으로 채운다 |

## 8. 테스트

STT를 스텁으로 바꾼 종단 테스트. ffmpeg가 필요하며 API를 호출하지 않는다.

```bash
python3 -m unittest discover -s tests -v
```

테스트용 오디오만 만들려면 `python3 tests/fixtures/make_fixtures.py /tmp/fixtures`.

## 9. local 엔진 (whisper.cpp)

```bash
brew install whisper-cpp
mkdir -p ~/models && curl -L -o ~/models/ggml-large-v3-turbo.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
```

```yaml
stt:
  engine: "local"
  language: "ko"
  local:
    binary: "/opt/homebrew/bin/whisper-cli"
    model_file: "~/models/ggml-large-v3-turbo.bin"
    threads: 8
```

**VAD (기본 끔)**: 발화 구간만 잘라 전사한다. 합성 음성 테스트에서는 한/영이 한 30초 창 안에서 바뀔 때 한쪽 언어가 빠지는 것을 막았지만, 실제 아이폰 녹음에서는 발화 앞부분을 잘라먹어 내용이 줄었다. 그래서 기본은 끈다. 켤 때는 아래처럼 모델을 받아 지정한다.

local 엔진은 전처리 결과를 mp3 가 아닌 무손실 wav 로 만든다. 32kbps mp3 는 인식 품질을 떨어뜨리고, VAD 를 켰을 때 5분 녹음에서 한 문장만 남는 원인이 되었다.

```bash
curl -L -o ~/models/ggml-silero-v5.1.2.bin \
  https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin
```

```yaml
stt:
  local:
    vad_model: "~/models/ggml-silero-v5.1.2.bin"
```

`language: "ko"`로 두어도 영어 발화는 영어로 전사된다. 요약은 원문 언어와 관계없이 한국어로 작성된다.

local 엔진은 분할하지 않고 비용을 0으로 기록한다. Apple Silicon에서는 Metal 가속으로 실시간보다 빠르지만 Intel 맥에서는 매우 느리다.

## 10. 회의록 요약 (Claude Code)

전사가 끝나면 `claude -p`(Claude Code 헤드리스 실행)로 요약한다. **API 키가 아니라 claude 에 로그인된 구독 계정(Pro/Max)을 쓰므로 별도 과금이 없고 구독 사용량에서 차감된다.** 환경변수 `ANTHROPIC_API_KEY`가 있어도 요약 실행 시에는 제거해 API 과금으로 넘어가지 않게 한다.

준비:

```bash
curl -fsSL https://claude.ai/install.sh | bash   # 네이티브 설치 (~/.local/bin/claude, Node 불필요)
~/.local/bin/claude                               # 구독 계정으로 로그인. /status 로 확인
```

npm 으로 설치한 `claude`(`/usr/local/bin/claude`)는 nvm 의 Node 에 의존해 launchd 에서 실행되지 않는다. 설정에는 네이티브 경로를 쓴다.

출력:

| 파일 | 내용 |
| --- | --- |
| `*.summary.md` | 제목, 한 줄 요약, 핵심 요약, 주요 내용, 결정 사항, 할 일 |
| `INDEX.md` | 요약된 회의 전체 목록 (최신순, 날짜별). 회의가 추가될 때마다 다시 생성 |

동작 규칙:

| 상황 | 처리 |
| --- | --- |
| `min_duration_sec` 미만 | 요약하지 않음 |
| 로그인 만료 | 전사 파일은 정상 적재. 요약만 빠지고 하루 한 번 알림. 로그인 후 다음 스캔에서 자동 보충 |
| 그 외 요약 실패 | meta 에 `summary_attempts`, `summary_error` 기록. 매 스캔마다 최대 3회까지 재시도 |
| 요약 보충 | 매 스캔 끝에 드라이브 폴더의 meta 중 요약이 없는 것을 최대 5건 처리 |

claude.ai 의 Google Drive 커넥터로 이 폴더를 연결하면, 대화에서 `INDEX.md`와 요약 파일을 읽어 회의 내용을 파악할 수 있다.
