# 개발정의서: 애플워치 녹음 자동 전사 및 구글 드라이브 적재

이 문서는 Claude Code에 입력하는 구현 지시서다. 프로젝트 루트에 `SPEC.md`로 두고 작업을 시작한다.

---

## 1. 목표

애플워치로 녹음한 음성 파일이 맥미니에 도달하면, 자동으로 감지해 텍스트로 전사하고, 전사 결과 파일을 구글 드라이브의 지정 폴더에 적재한다. 사용자 조작은 워치의 녹음 버튼 한 번뿐이다.

## 2. 범위

**포함**

- 감시 폴더의 신규 오디오 파일 감지
- 중복 처리 방지, 동기화 미완료 파일 차단
- 오디오 전처리 (포맷 변환, 용량 분할)
- 음성 전사
- 전사 결과 파일 생성
- 구글 드라이브 지정 폴더 적재
- 처리 이력 관리, 로깅, 실패 큐, 재시도
- launchd 자동 기동

**제외 (이번 단계에서 구현하지 않음)**

- LLM 기반 회의록 요약 및 구조화
- 화자 분리
- 실시간 전사
- 캘린더 연동
- 웹 UI 또는 대시보드

제외 항목을 임의로 추가하지 않는다. 다만 전사 모듈과 적재 모듈은 후속 단계에서 요약 모듈이 그 사이에 끼어들 수 있도록 인터페이스를 분리해 둔다.

## 3. 실행 환경 전제

| 항목 | 값 |
| --- | --- |
| 호스트 | 맥미니, 상시 전원, 절전 해제 |
| OS | macOS |
| 런타임 | Python 3.11 이상, 시스템 python3 사용 |
| 외부 도구 | ffmpeg, ffprobe (Homebrew) |
| 파이썬 의존성 | 최소화. requests, PyYAML 외 추가 시 사유를 명시할 것 |
| 실행 주체 | 사용자 계정의 launchd LaunchAgent |

가상환경은 만들지 않는다. launchd 환경에서 경로 문제를 유발한다. 시스템 python3에 `pip3 install --user`로 설치한다.

## 4. 처리 흐름

```
트리거 발화
  -> 감시 폴더 스캔
  -> 해시 대조 (중복 제거)
  -> 파일 크기 안정 판정 (동기화 완료 확인)
  -> ffmpeg 전처리 (16kHz 모노 mp3)
  -> 용량 초과 시 분할
  -> STT 호출 (조각별)
  -> 전사문 결합 및 정제
  -> 전사 파일 생성
  -> 구글 드라이브 폴더로 복사
  -> 이력 기록, 원본 정리, 알림
```

## 5. 구글 드라이브 연동 방식

**채택: Google Drive for desktop의 로컬 동기화 폴더에 파일 복사**

| 방식 | 인증 | 구현 부담 | 판정 |
| --- | --- | --- | --- |
| Drive for desktop 폴더에 복사 | 불필요 (앱이 처리) | 파일 복사 한 줄 | 채택 |
| Google Drive API + OAuth | 토큰 발급, 갱신, 저장 필요 | 높음 | 예비 |
| rclone | 초기 설정 필요 | 중간 | 예비 |

Drive for desktop이 설치되어 있으면 드라이브는 로컬 경로로 마운트된다. 일반적으로 `/Volumes/GoogleDrive/...` 또는 `~/Library/CloudStorage/GoogleDrive-<계정>/...` 아래다. 경로는 환경마다 다르므로 **하드코딩하지 말고 설정 파일의 `drive.target_dir`로 받는다.**

구현 요구사항:

- 복사 후 대상 파일의 존재와 크기를 검증한다. 복사만 하고 성공으로 단정하지 않는다
- `drive.target_dir`이 존재하지 않으면 즉시 실패 처리하고 로그에 경로를 남긴다. 폴더를 새로 만들지 않는다
- Drive for desktop의 업로드 완료 여부는 파일시스템에서 확인할 수 없다. 로컬 복사 성공까지를 이 시스템의 책임 범위로 정의한다
- API 방식으로 교체할 수 있도록 `publish` 모듈을 어댑터로 분리한다

## 6. STT 어댑터

`config.yaml`의 `stt.engine` 값으로 선택한다. 두 구현을 모두 제공한다.

### 6.1 `engine: openai`

- 엔드포인트: `https://api.openai.com/v1/audio/transcriptions`
- 모델: 설정값. `whisper-1`, `gpt-4o-transcribe`, `gpt-4o-mini-transcribe`
- `whisper-1`일 때만 `response_format=verbose_json`과 `timestamp_granularities[]=segment`로 구간 타임스탬프를 받는다. 다른 모델은 `response_format=json`
- 업로드 한도 25MB. 설정의 `max_upload_mb`(기본 24)를 넘으면 분할
- 인증: API 키. **키체인 또는 환경변수에서만 읽는다. 설정 파일과 코드에 평문 금지**

### 6.2 `engine: local`

- whisper.cpp 바이너리를 subprocess로 호출
- 바이너리 경로와 모델 파일 경로는 설정값
- 외부 전송이 없으므로 대외비 회의에 사용
- 분할 불필요

어댑터 인터페이스는 동일하게 둔다.

```python
def transcribe(chunks: list[Path], segment_sec: int, cfg: dict) -> TranscriptResult
```

`TranscriptResult`는 `text`(전체 전사문)와 `segments`(시작초, 텍스트) 두 필드를 갖는다. 엔진이 타임스탬프를 주지 않으면 `segments`는 빈 리스트다.

## 7. 프로젝트 구조

```
meeting-transcriber/
  SPEC.md                     # 이 문서
  README.md                   # 설치 및 운영 매뉴얼
  config.yaml                 # 설정 (키 없음)
  config.example.yaml         # 배포용 예시
  glossary.yaml               # 전사 오인식 교정 사전
  requirements.txt
  verify.sh                   # 사전 환경 검증
  install.sh                  # 의존성 설치 + launchd 등록
  run.sh                      # launchd 진입점
  com.user.meetingtranscriber.plist
  src/
    pipeline.py               # 오케스트레이션, CLI 진입점
    config.py                 # 설정 로드, 경로 전개, 시크릿 조회
    state.py                  # SQLite 이력, 중복 판정, 실패 큐
    watcher.py                # 폴더 스캔, 해시, 안정성 판정
    preprocess.py             # ffmpeg 변환, 분할, 길이 측정
    transcribe.py             # STT 어댑터 (openai / local)
    publish.py                # 출력 파일 생성, 드라이브 적재
    notify.py                 # macOS 알림
  tests/
    test_pipeline.py          # STT를 스텁으로 대체한 종단 테스트
    fixtures/                 # 테스트용 오디오 생성 스크립트
  logs/                       # 런타임 생성
```

## 8. 기능 요구사항

| ID | 요구 내용 | 검증 방법 |
| --- | --- | --- |
| FR-01 | 설정의 `watch_dirs` 하위를 재귀 스캔해 오디오 확장자 파일을 찾는다 (.m4a .mp3 .wav .aac .caf) | 폴더에 파일을 두고 `--scan` |
| FR-02 | 파일 SHA-256이 이력에 `done`으로 있으면 건너뛴다 | 동일 파일 2회 투입 |
| FR-03 | 파일 크기가 10초 간격으로 연속 동일할 때만 처리한다. 최대 6회 확인 후 미안정이면 보류 | 복사 중 파일 투입 |
| FR-04 | `min_duration_sec` 미만이면 `skipped`로 기록하고 처리하지 않는다 | 5초 파일 투입 |
| FR-05 | ffmpeg로 16kHz 모노 mp3 변환. 하이패스 80Hz, 음량 정규화 적용 | 출력 파일 ffprobe |
| FR-06 | `max_upload_mb` 초과 시 시간 기준 분할. 조각별 전사 후 타임스탬프 오프셋을 보정해 결합 | 100분 이상 파일 투입 |
| FR-07 | 설정한 STT 엔진으로 전사한다 | `--file` 단건 실행 |
| FR-08 | `glossary.yaml`의 치환 규칙을 전사문에 적용한다 (대소문자 무시) | 사전 단어 포함 음성 |
| FR-09 | 전사 결과가 공백이면 `skipped`로 기록하고 파일을 만들지 않는다 | 무음 파일 투입 |
| FR-10 | 명명 규칙에 따라 전사 파일 2종을 생성한다 (9절) | 출력 폴더 확인 |
| FR-11 | 생성 파일을 `drive.target_dir`로 복사하고 존재와 크기를 검증한다 | 드라이브 폴더 확인 |
| FR-12 | 처리 이력을 SQLite에 기록한다 (10절 스키마) | `--status` |
| FR-13 | API 오류와 네트워크 오류는 5초, 15초, 45초 백오프로 3회 재시도한다 | 키를 틀리게 주고 실행 |
| FR-14 | 3회 실패 시 원본을 실패 큐로 복사하고 이력에 사유를 남긴다. 원본은 삭제하지 않는다 | 동일 |
| FR-15 | 처리 완료와 실패를 macOS 알림으로 통보한다 | 실행 확인 |
| FR-16 | 동시 실행을 락 파일로 차단한다. 락은 타임아웃 후 무효화된다 | 두 프로세스 동시 실행 |
| FR-17 | 월 누적 비용이 `budget.monthly_cap_usd`를 넘으면 처리를 중단하고 통보한다 | 상한을 0.001로 설정 |

## 9. 출력 파일 규격

### 9.1 명명 규칙

```
{YYYYMMDD}_{HHMM}_{원본파일명슬러그}.txt
{YYYYMMDD}_{HHMM}_{원본파일명슬러그}.meta.json
```

날짜와 시각은 원본 파일의 생성 시각(`st_birthtime`, 없으면 `st_mtime`)을 쓴다. 슬러그는 원본 파일명에서 확장자를 제거하고 공백과 특수문자를 하이픈으로 치환한 것이다. 한글은 유지한다.

요약 단계가 없으므로 회의 제목을 생성하지 않는다. 원본 파일명을 그대로 쓴다.

### 9.2 전사 파일 (.txt)

```
# 녹음: 2026-09-21 14:30
# 길이: 42분 18초
# 엔진: openai / whisper-1
# 원본: 20260921 143012.m4a

[00:00] 첫 발화 내용
[00:14] 다음 발화 내용
...
```

타임스탬프가 없는 엔진이면 헤더 뒤에 본문만 쓴다.

### 9.3 메타 파일 (.meta.json)

```json
{
  "source_name": "20260921 143012.m4a",
  "source_sha256": "...",
  "recorded_at": "2026-09-21T14:30:12",
  "duration_sec": 2538,
  "engine": "openai",
  "model": "whisper-1",
  "chunks": 1,
  "cost_usd": 0.2538,
  "processed_at": "2026-09-21T14:52:03",
  "transcript_file": "20260921_1430_20260921-143012.txt"
}
```

후속 단계의 요약 모듈이 이 메타를 읽어 동작하도록 설계한다.

## 10. 상태 DB 스키마

```sql
CREATE TABLE IF NOT EXISTS runs (
    id             TEXT PRIMARY KEY,   -- 원본 SHA-256
    source_path    TEXT,
    source_name    TEXT,
    recorded_at    TEXT,
    duration_sec   INTEGER,
    engine         TEXT,
    model          TEXT,
    chunks         INTEGER,
    cost_usd       REAL,
    status         TEXT,               -- done | failed | skipped
    error          TEXT,
    transcript_path TEXT,
    drive_path     TEXT,
    updated_at     TEXT
);
```

## 11. 설정 파일 규격

```yaml
paths:
  watch_dirs: []          # 리스트. ~ 와 $ENV 전개 지원
  output_dir: ""          # 로컬 전사 파일 저장 위치
  archive_dir: ""         # 원본 사본. null 이면 보관 안 함
  work_dir: ""
  failed_dir: ""
  log_dir: ""
  state_db: ""
  glossary_file: "glossary.yaml"

drive:
  target_dir: ""          # Drive for desktop 의 로컬 동기화 폴더. 필수
  verify_after_copy: true

secrets:
  openai:
    keychain_service: ""
    env: "OPENAI_API_KEY"

preprocess:
  bitrate_kbps: 32
  max_upload_mb: 24
  min_duration_sec: 15
  stability_wait_sec: 10
  stability_tries: 6
  keep_work_files: false

stt:
  engine: "openai"        # openai | local
  model: "whisper-1"
  language: null
  prompt: ""              # 고유명사 힌트
  cost_per_min_usd: 0.006
  timeout_sec: 600
  local:
    binary: ""            # whisper.cpp 실행 파일 경로
    model_file: ""

retry:
  backoff_sec: [5, 15, 45]

budget:
  monthly_cap_usd: 30

notify:
  enabled: true

lock_timeout_sec: 3600
```

기동 시 필수값 누락을 검사하고, 누락되면 어떤 키가 없는지 명시하며 종료한다.

## 12. CLI 규격

| 명령 | 동작 |
| --- | --- |
| `--scan` | 감시 폴더 전체 스캔. launchd 진입점 |
| `--file <경로>` | 단건 강제 처리. 중복 검사 무시 |
| `--retry-failed` | 실패 큐 전체 재투입 |
| `--status` | 최근 20건 이력과 누적 비용 출력 |
| `--dry-run` | STT와 드라이브 복사를 건너뛰고 전처리까지만 수행. 경로와 설정 검증용 |
| `--config <경로>` | 설정 파일 지정. 기본은 프로젝트 루트의 config.yaml |

## 13. launchd 등록

- Label: `com.user.meetingtranscriber`
- `WatchPaths`에 `watch_dirs`를 등록해 폴더 변경 시 즉시 기동
- `StartInterval` 900초로 놓친 파일을 보완 스캔. WatchPaths 단독으로는 iCloud 동기화 타이밍에 따라 누락이 발생한다
- `RunAtLoad` true
- `EnvironmentVariables`의 PATH에 `/opt/homebrew/bin`과 `/usr/local/bin`을 포함. launchd는 최소 환경으로 실행되어 ffmpeg를 찾지 못한다
- plist는 경로 플레이스홀더를 두고 `install.sh`가 치환해 `~/Library/LaunchAgents/`에 배치한다

## 14. 오류 처리 규칙

| 상황 | 처리 |
| --- | --- |
| 감시 폴더 없음 | 경고 로그 후 다음 폴더로 진행. 전체 중단하지 않음 |
| 파일 접근 권한 거부 | 경고 로그에 전체 디스크 접근 권한 안내 문구 포함 |
| ffprobe 실패 (손상 파일) | 실패 큐, 알림 |
| HTTP 5xx, 429, 타임아웃 | 백오프 재시도 |
| HTTP 4xx (401, 400 등) | 재시도하지 않고 즉시 실패. 키 문제를 재시도로 덮지 않는다 |
| `drive.target_dir` 부재 | 전사 파일은 로컬에 남기고 적재만 실패 처리 |
| 드라이브 복사 후 검증 실패 | 실패 처리. 로컬 파일은 유지 |
| 처리 중 예외 | 작업 디렉터리 정리, 원본 보존, 이력에 예외 타입과 메시지 기록 |

## 15. 구현 순서

Claude Code는 다음 순서로 작업한다. 각 단계가 동작한 뒤 다음으로 넘어간다.

1. `config.py`, `state.py`, `watcher.py` 구현. `--dry-run`이 감시 폴더를 읽고 후보 목록을 출력하는 데까지 도달
2. `preprocess.py` 구현. 샘플 오디오로 변환과 분할 검증
3. `transcribe.py`의 openai 어댑터 구현. `--file` 단건 처리 성공
4. `publish.py` 구현. 전사 파일 생성과 드라이브 복사
5. `pipeline.py` 오케스트레이션 완성. 재시도, 실패 큐, 락, 예산 상한
6. `tests/test_pipeline.py` 작성. STT 호출을 스텁으로 대체해 종단 경로 검증
7. `verify.sh`, `install.sh`, plist, `README.md` 작성
8. `transcribe.py`의 local 어댑터 구현 (후순위)

## 16. 금지사항

- API 키를 설정 파일, 소스, 로그, 커밋에 평문으로 남기지 않는다
- 원본 녹음 파일을 어떤 경우에도 삭제하거나 이동하지 않는다. 복사만 한다
- 경로를 소스에 하드코딩하지 않는다. 전부 설정값
- 요약, 화자 분리 등 범위 밖 기능을 추가하지 않는다
- 가상환경, Docker, 상주 데몬 프로세스를 도입하지 않는다. launchd가 프로세스 수명을 관리한다
- 의존성을 임의로 늘리지 않는다. 추가가 필요하면 사유를 먼저 제시한다
- `drive.target_dir`을 자동 생성하지 않는다. 오타 경로에 파일을 흘리는 사고를 막기 위함이다

## 17. 완료 조건

- [ ] `verify.sh`가 환경 이상을 모두 잡아낸다
- [ ] `--dry-run`이 API 호출 없이 감시 폴더와 설정을 검증한다
- [ ] 5분 한국어 녹음이 전사 파일 2종으로 생성되어 드라이브 폴더에 나타난다
- [ ] 동일 파일 재투입 시 무시된다
- [ ] 100분 이상 파일이 분할 처리되어 단일 전사 파일로 결합된다
- [ ] 무음 파일이 `skipped`로 기록되고 파일이 생성되지 않는다
- [ ] 잘못된 API 키로 실행하면 재시도 없이 즉시 실패하고 원본이 실패 큐에 남는다
- [ ] launchd 등록 후 녹음 파일을 폴더에 넣으면 1분 이내 처리가 시작된다
- [ ] 맥미니 재부팅 후 자동으로 감시가 재개된다
- [ ] `tests/test_pipeline.py`가 통과한다

## 18. 구현 전 확인이 필요한 항목

Claude Code는 착수 전에 다음을 사용자에게 확인한다. 추측해서 진행하지 않는다.

1. 맥미니의 음성 메모 저장 경로 실측 결과. `~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings`가 접근 가능한지, 아니면 다른 폴더를 감시할지
2. Google Drive for desktop 설치 여부와 대상 폴더의 실제 로컬 경로
3. STT 엔진 선택. openai (빠름, 외부 전송) 또는 local (느림, 외부 전송 없음)
4. 맥미니 칩셋. local 엔진을 쓸 경우 Apple Silicon 여부가 성능을 좌우한다
5. 전사 파일을 로컬에도 남길지, 드라이브에만 둘지
