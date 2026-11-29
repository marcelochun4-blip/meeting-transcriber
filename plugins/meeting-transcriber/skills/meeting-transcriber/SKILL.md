---
name: meeting-transcriber
description: 애플워치·아이폰 음성 메모를 맥에서 자동 전사하고 회의록으로 정리해 구글 드라이브에 올리는 meeting-transcriber 를 설치, 점검, 수리, 설정 변경할 때 사용. "회의록 자동화 설치해줘", "녹음 전사가 안 돼", "회의록이 안 올라와", "용어 추가", "로컬 전사로 바꿔" 같은 요청에 쓴다.
---

# meeting-transcriber 도우미

사용자의 맥에서 애플워치 녹음 → 자동 전사 → 회의록 요약 → 구글 드라이브 적재 시스템을 설치하고 관리한다.
사용자는 대개 개발자가 아니다. 쉬운 말로, 한 번에 한 단계씩 안내한다. 사용자가 직접 해야 하는 일은 무엇을 어디서 누르는지 구체적으로 말한다.

## 구조

- 설치 위치: `~/meeting-transcriber` (설정 `config.yaml`, 교정 사전 `glossary.yaml`, 로그 `logs/pipeline.log`)
- 자동 실행: launchd `com.user.meetingtranscriber` (15분마다 + 음성 메모 폴더 변경 시)
- 감시 폴더: `~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings`
- 전사: whisper.cpp 로컬(`/opt/homebrew/bin/whisper-cli`, 모델 `~/models/ggml-large-v3-turbo.bin`) 또는 OpenAI
- 요약: `~/.local/bin/claude -p` (사용자 Claude 구독 사용량, API 과금 없음)
- 결과: 구글 드라이브 `내 드라이브/회의록` 에 `*.txt`(전사), `*.summary.md`(회의록), `*.meta.json`, `INDEX.txt`(목록)

## 설치

1. 맥인지 확인: `uname -sm` 이 `Darwin arm64` 가 아니면 설치할 수 없다고 알리고 멈춘다.
2. 설치 파일 찾기. 이 플러그인 저장소의 `app/설치하기.command` 를 쓴다:
   ```bash
   S="$(find ~/.claude/plugins -path '*meeting-transcriber*/app/설치하기.command' 2>/dev/null | head -1)"
   [ -n "$S" ] || { rm -rf /tmp/mt-src && git clone --depth 1 https://github.com/marcelochun4-blip/meeting-transcriber /tmp/mt-src && S=/tmp/mt-src/app/설치하기.command; }
   echo "$S"
   ```
3. 실행: `bash "$S" --auto` (오래 걸린다. 처음엔 모델 1.6GB 다운로드 포함 10~20분. 타임아웃을 넉넉히 잡거나 백그라운드로 돌린다)
4. 종료 코드별 대응. 사용자가 해결하면 3번을 다시 실행한다 (이미 된 단계는 건너뛴다):
   - `0` 완료. 아래 "설치 후" 로.
   - `10` 전체 디스크 접근 권한 필요. 출력의 안내를 그대로 쉽게 풀어 전한다. 시스템 설정 화면은 스크립트가 열어 둔다. 추가할 것: (1) 지금 Claude Code 를 실행 중인 앱(터미널, iTerm, Claude 앱 등), (2) 출력에 나온 python 실제 경로(클립보드에 복사됨, `+` → `Cmd+Shift+G` → `Cmd+V`), (3) `/bin/bash`. 추가 후 그 앱을 완전히 종료했다가 다시 열어야 적용된다고 꼭 말한다. 다시 열면 이 대화가 끊길 수 있으니 "다시 열고 '회의록 자동화 설치 이어서 해줘' 라고 하시면 됩니다" 라고 안내한다.
   - `11` Claude 로그인 필요. 사용자가 터미널에서 `~/.local/bin/claude` 를 실행해 로그인하고 `/exit` 한 뒤 알려 달라고 한다.
   - `12` Homebrew 없음. 비밀번호 입력이 필요해서 사용자가 터미널에 직접 붙여넣어야 한다. 출력의 명령을 그대로 준다. 설치 끝에 나오는 "Next steps" 의 `eval ...` 두 줄도 실행하라고 안내한다.
   - `13` 구글 계정이 여러 개. 출력된 목록을 보여 주고 고르게 한 뒤 `MT_DRIVE="<고른 경로>" bash "$S" --auto`.
   - `14` 음성 메모가 맥에 동기화 안 됨. 아이폰과 맥 모두 설정 > [이름] > iCloud > 음성 메모 켜기, 맥 음성 메모 앱에 녹음이 보이면 다시 실행.
   - `1` 오류. 출력 마지막 부분과 `~/meeting-transcriber/logs/` 를 보고 원인을 찾아 고친다. 흔한 경우: brew 패키지 깨짐(`brew reinstall ffmpeg`), 네트워크로 모델 다운로드 실패(다시 실행하면 이어 받음), 구글 드라이브 앱 미로그인.
5. Google Drive for desktop 이 없으면(`~/Library/CloudStorage/GoogleDrive-*` 없음) 설치·로그인을 먼저 안내한다: https://www.google.com/drive/download/

## 설치 후

- 첫 테스트: 워치나 아이폰으로 1분 정도 대화를 녹음하게 하고, 맥 음성 메모 앱에 보이면
  `launchctl kickstart gui/$(id -u)/com.user.meetingtranscriber` 로 바로 돌린 뒤 1~3분 후 `~/meeting-transcriber/run.sh --status` 와 드라이브 `회의록` 폴더를 확인한다.
- 결과 요약을 보여 주고, 잘못 들린 고유명사가 있으면 교정 사전에 넣자고 제안한다.
- 잠자기가 켜져 있으면 `sudo pmset -a sleep 0` 을 사용자가 직접 실행하도록 권한다 (비밀번호 필요).

## 자주 하는 관리

- 상태: `~/meeting-transcriber/run.sh --status` (최근 20건, 비용). 로그: `tail -80 ~/meeting-transcriber/logs/pipeline.log`
- 실패 재처리: `run.sh --retry-failed`. 요약 빠진 것 채우기: `run.sh --summarize-pending`
- 교정 사전(`glossary.yaml`):
  - `replacements:` 에 `"잘못 들린 말": "올바른 말"` (기계 치환, 확실할 때만)
  - `vocabulary:` 의 범주(사람/조직/용어)에 고유명사 추가 (인식 힌트 + 요약 전 교정)
  - `known_errors:` 에 확인된 오인식 예 (교정 참고용)
  - 수정 후 YAML 문법 확인: `/opt/homebrew/opt/python@3.12/bin/python3.12 -c "import yaml;yaml.safe_load(open('$HOME/meeting-transcriber/glossary.yaml'))"`
- 로컬 전사로 전환(무료, 음성이 외부로 안 나감): `config.yaml` 의 `stt.engine` 을 `"local"` 로, `stt.local.binary`·`model_file`·`vad_model` 이 실제 파일을 가리키는지 확인(없으면 설치 3번처럼 모델을 받는다). 그 다음 `cd ~/meeting-transcriber && ./verify.sh`.
- 요약이 안 될 때: `~/.local/bin/claude -p "OK"` 로 로그인 상태 확인. 만료면 사용자가 터미널에서 `~/.local/bin/claude` 로 다시 로그인.
- 업데이트: 설치를 다시 실행하면 프로그램 파일만 새 버전으로 바뀌고 설정·사전·이력은 유지된다.
- 제거: `bash ~/meeting-transcriber/install.sh --uninstall` (자동 실행만 해제, 파일과 회의록은 남음)

## 지켜야 할 것

- 원본 녹음(음성 메모 폴더)은 절대 지우거나 옮기지 않는다.
- `config.yaml` 이나 사전을 고칠 때는 바꾸기 전 내용을 사용자에게 보여 주고, 고친 뒤 `./verify.sh` 로 확인한다.
- API 키를 파일에 쓰지 않는다. OpenAI 엔진을 쓸 때 키는 키체인(`security add-generic-password -a "$USER" -s meeting-transcriber-openai -w`)에 사용자가 직접 넣는다.
- 회의 내용(전사·요약)은 사용자 개인 자료다. 요청 없이 내용을 읽어 다른 곳에 옮기지 않는다.
