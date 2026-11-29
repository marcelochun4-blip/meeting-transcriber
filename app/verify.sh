#!/bin/bash
# 사전 환경 검증. 문제를 모두 나열하고, 하나라도 있으면 종료 코드 1.
#   ./verify.sh            오프라인 점검
#   ./verify.sh --online   OpenAI 키 유효성까지 확인 (/v1/models 조회, 전사 비용 없음)
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
ONLINE=0
[ "${1:-}" = "--online" ] && ONLINE=1

FAIL=0
WARN=0
ok()   { printf '  [OK]   %s\n' "$1"; }
ng()   { printf '  [NG]   %s\n' "$1"; FAIL=$((FAIL+1)); }
warn() { printf '  [WARN] %s\n' "$1"; WARN=$((WARN+1)); }

find_python() {
  local c
  for c in "${MT_PYTHON:-}" /opt/homebrew/bin/python3 /usr/local/bin/python3 \
           python3.13 python3.12 python3.11 python3; do
    [ -z "$c" ] && continue
    c="$(command -v "$c" 2>/dev/null)" || continue
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      echo "$c"; return 0
    fi
  done
  return 1
}

echo "== 시스템"
if [ "$(uname -s)" = "Darwin" ]; then ok "macOS $(sw_vers -productVersion 2>/dev/null) / $(uname -m)"; else ng "macOS 가 아닙니다 ($(uname -s))"; fi

PY="$(find_python)"
if [ -n "$PY" ]; then
  ok "python3 $("$PY" -c 'import platform; print(platform.python_version())') ($PY)"
else
  ng "Python 3.11 이상을 찾지 못했습니다 (brew install python@3.12)"
fi

for tool in ffmpeg ffprobe; do
  if command -v "$tool" >/dev/null 2>&1; then ok "$tool ($(command -v "$tool"))"; else ng "$tool 없음 (brew install ffmpeg)"; fi
done
if command -v ffmpeg >/dev/null 2>&1; then
  if ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libmp3lame; then ok "ffmpeg libmp3lame 인코더"; else ng "ffmpeg 에 libmp3lame 인코더가 없습니다"; fi
fi

if [ -z "$PY" ]; then
  echo; echo "Python 이 없어 이후 점검을 건너뜁니다."; exit 1
fi

echo "== 파이썬 의존성"
for mod in requests yaml; do
  if "$PY" -c "import $mod" 2>/dev/null; then ok "$mod"; else ng "$mod 미설치 (./install.sh 또는 pip3 install --user -r requirements.txt)"; fi
done

echo "== 설정"
CFG=(--config "$DIR/config.yaml")
cfg() { "$PY" "$DIR/src/config.py" "${CFG[@]}" "$@"; }
if [ ! -f "$DIR/config.yaml" ]; then
  ng "config.yaml 없음 (cp config.example.yaml config.yaml 후 편집)"
  echo; echo "결과: 실패 $FAIL, 경고 $WARN"; exit 1
fi
if ERR="$(cfg check 2>&1)"; then
  ok "config.yaml 필수값"
else
  ng "$ERR"
  echo; echo "결과: 실패 $FAIL, 경고 $WARN"; exit 1
fi
if grep -Eq 'sk-[A-Za-z0-9_-]{16,}' "$DIR/config.yaml" "$DIR/config.example.yaml" 2>/dev/null; then
  ng "설정 파일에 API 키로 보이는 문자열이 있습니다. 즉시 제거하고 키를 폐기/재발급하십시오"
fi

echo "== 감시 폴더"
while IFS= read -r d; do
  [ -z "$d" ] && continue
  if [ ! -e "$d" ]; then
    ng "없음: $d"
  elif ! ls "$d" >/dev/null 2>&1; then
    ng "읽기 거부: $d  -> 전체 디스크 접근 권한에 $PY 와 /bin/bash 추가 필요"
  else
    n="$(find "$d" -type f \( -iname '*.m4a' -o -iname '*.mp3' -o -iname '*.wav' -o -iname '*.aac' -o -iname '*.caf' -o -iname '*.qta' \) -not -path '*/ApplicationAssets/*' -not -path '*/CaptureRecovery/*' -not -path '*/CloudRecordings_ckAssets/*' 2>/dev/null | wc -l | tr -d ' ')"
    ok "$d (오디오 ${n}개)"
  fi
done < <(cfg watch_dirs)

echo "== 구글 드라이브"
T="$(cfg target_dir)"
if [ ! -d "$T" ]; then
  ng "drive.target_dir 없음: $T  (자동 생성하지 않습니다. Drive for desktop 설치 및 경로 확인)"
else
  probe="$T/.mt_verify_$$"
  if echo test > "$probe" 2>/dev/null && [ -s "$probe" ]; then ok "쓰기 가능: $T"; else ng "쓰기 불가: $T"; fi
  rm -f "$probe"
  case "$T" in
    *CloudStorage/GoogleDrive-*|*/Volumes/GoogleDrive*|*"Google Drive"*) ;;
    *) warn "target_dir 이 Drive for desktop 경로처럼 보이지 않습니다: $T" ;;
  esac
fi
if pgrep -xq "Google Drive"; then ok "Google Drive for desktop 실행 중"; else warn "Google Drive for desktop 이 실행 중이 아닙니다 (업로드되지 않음)"; fi

echo "== STT"
ENGINE="$(cfg engine)"
if [ "$ENGINE" = "openai" ]; then
  if [ "$(cfg key_present)" = "yes" ]; then
    ok "OpenAI API 키 조회 가능 (키체인/환경변수)"
    if [ $ONLINE -eq 1 ]; then
      code="$("$PY" - "$DIR" <<'EOF'
import sys; sys.path.insert(0, sys.argv[1] + "/src")
import requests, config
cfg = config.load(sys.argv[1] + "/config.yaml")
try:
    r = requests.get("https://api.openai.com/v1/models", headers={"Authorization": "Bearer " + config.get_openai_key(cfg)}, timeout=15)
    print(r.status_code)
except Exception as e:
    print("ERR " + type(e).__name__)
EOF
)"
      case "$code" in
        200) ok "OpenAI 키 유효 (HTTP 200)";;
        401) ng "OpenAI 키가 거부되었습니다 (HTTP 401)";;
        *)   ng "OpenAI 연결 확인 실패 ($code)";;
      esac
    fi
  else
    ng "OpenAI API 키 없음. security add-generic-password -a \"\$USER\" -s <keychain_service> -T /usr/bin/security -w"
  fi
  if [ -n "${OPENAI_API_KEY:-}" ]; then
    warn "현재 셸에 OPENAI_API_KEY 가 있지만 launchd 에는 전달되지 않습니다. 키체인을 사용하십시오"
  fi
else
  B="$(cfg local_binary)"; M="$(cfg local_model)"
  if [ -x "$B" ]; then ok "whisper.cpp: $B"; else ng "whisper.cpp 실행 파일 없음: $B"; fi
  if [ -f "$M" ]; then ok "모델: $M"; else ng "모델 파일 없음: $M"; fi
  if [ "$(uname -m)" != "arm64" ]; then warn "Intel 맥에서는 local 엔진이 매우 느립니다"; fi
fi

echo "== 상시 가동"
sleep_val="$(pmset -g 2>/dev/null | awk '$1=="sleep"{print $2}')"
if [ "$sleep_val" = "0" ]; then ok "시스템 절전 해제"; else warn "시스템 절전이 켜져 있습니다 (sleep=$sleep_val). sudo pmset -a sleep 0"; fi
if defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser >/dev/null 2>&1; then
  ok "자동 로그인 설정됨"
else
  warn "자동 로그인이 꺼져 있습니다. 재부팅 후 로그인 전까지 LaunchAgent 가 동작하지 않습니다"
fi
PLIST="$HOME/Library/LaunchAgents/com.user.meetingtranscriber.plist"
if launchctl print "gui/$(id -u)/com.user.meetingtranscriber" >/dev/null 2>&1; then
  ok "launchd 등록됨"
elif [ -f "$PLIST" ]; then
  warn "plist 는 있으나 로드되지 않았습니다 (./install.sh 재실행)"
else
  warn "launchd 미등록 (./install.sh)"
fi

echo
echo "결과: 실패 $FAIL, 경고 $WARN"
[ $FAIL -eq 0 ]
