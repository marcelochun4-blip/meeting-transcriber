# 애플워치 녹음 → 자동 회의록 (meeting-transcriber)

애플워치나 아이폰 **음성 메모**로 녹음만 하면, 맥이 알아서 글로 옮기고(전사) Claude가 회의록으로 정리해 **구글 드라이브 `회의록` 폴더**에 올려 줍니다.

```
워치 녹음 → iCloud → 맥 음성 메모 폴더
  → 15분마다 자동 확인 → whisper 로 맥 안에서 전사 (무료, 외부 전송 없음)
  → Claude Code 가 회의록 요약 (Claude 구독 사용량, 별도 과금 없음)
  → 구글 드라이브 '회의록' 폴더: 전사문 .txt / 회의록 .summary.md / 목록 INDEX.txt
```

회의록에는 제목, 한 줄 요약, 핵심 요약, 주요 내용, 결정 사항, 할 일(담당·기한)이 들어갑니다. 한국어·영어 섞인 회의도 됩니다.

## 필요한 것

- Apple Silicon 맥 (M1 이상). 켜 두고 로그인 상태로 두는 맥이 좋습니다 (맥미니, 맥 스튜디오 등)
- 애플워치 또는 아이폰, 그리고 아이폰·맥 모두 iCloud **음성 메모** 동기화 켜기
- [Google Drive for desktop](https://www.google.com/drive/download/) 설치·로그인
- Claude **Pro 이상** 구독

## 설치 방법 1: Claude Code 플러그인 (추천)

Claude Code 에서 두 줄 입력:

```
/plugin marketplace add marcelochun4-blip/meeting-transcriber
/plugin install meeting-transcriber@marcelochun-tools
```

그 다음 `/meeting-setup` 을 입력하거나 "회의록 자동화 설치해줘" 라고 하면 Claude 가 설치를 진행하고, 막히는 부분은 같이 해결합니다.

설치 후 쓸 수 있는 명령:

| 명령 | 하는 일 |
|---|---|
| `/meeting-setup` | 설치 또는 최신 버전으로 업데이트 (설정·사전·이력 유지) |
| `/meeting-status` | 최근 처리 내역과 문제 여부 확인 |
| `/meeting-glossary` | 자주 틀리는 이름·용어를 교정 사전에 추가 |
| `/meeting-local` | OpenAI 전사를 무료 로컬 전사로 전환 |

## 설치 방법 2: 더블클릭

1. 이 페이지 위쪽 초록색 **Code > Download ZIP** 으로 받아 압축 풀기
2. `app` 폴더의 **설치하기.command** 더블클릭 (경고가 뜨면 우클릭 > 열기)
3. 화면 안내대로 진행. 자세한 설명은 [app/설치안내_먼저읽기.md](app/설치안내_먼저읽기.md)

## 직접 해야 하는 단계 (어느 방법이든)

- 맥 비밀번호 입력 (Homebrew 설치 시)
- Claude 로그인
- **전체 디스크 접근 권한** 추가: 음성 메모 폴더는 macOS 보호 영역이라 사람이 직접 허용해야 합니다. 설치 중에 어디에 무엇을 추가할지 안내가 나옵니다.

## 알아 둘 것

- 원본 녹음은 절대 지우거나 옮기지 않습니다.
- 전사는 맥 안에서만 합니다. 회의록 요약 단계에서만 전사문이 Claude 로 전달됩니다.
- 맥이 잠자기에 들어가면 그동안은 처리되지 않습니다 (`sudo pmset -a sleep 0` 으로 끌 수 있음).
- 동작 방식·설정 상세: [app/README.md](app/README.md)

## 라이선스

MIT
