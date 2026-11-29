#!/bin/bash
# 애플워치 녹음 → 자동 회의록 원클릭 설치
# 더블클릭으로 실행한다. 여러 번 실행해도 안전하다 (이미 된 단계는 건너뛴다).
# 1회차: 프로그램 설치 → 권한 설정 화면 안내 → 터미널 종료 후 다시 실행
# 2회차: 권한 확인 → 자동 실행 등록 → 점검 → 완료
#
# Claude Code 플러그인에서 부를 때는 --auto (대화형 입력 없이 진행).
# --auto 종료 코드: 0 완료 / 1 오류 / 10 권한 필요 / 11 Claude 로그인 필요
#                   12 Homebrew 설치 필요 / 13 구글 계정 선택 필요(MT_DRIVE) / 14 음성 메모 동기화 필요

set -u
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

AUTO=0
[ "${1:-}" = "--auto" ] && AUTO=1
[ -t 0 ] || AUTO=1

B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; N=$'\033[0m'
[ "$AUTO" = 1 ] && { B=""; G=""; Y=""; R=""; N=""; }
step() { echo; echo "${B}━━ $* ${N}"; }
ok()   { echo "  ${G}✓${N} $*"; }
warn() { echo "  ${Y}!${N} $*"; }
bye()  { local code="$1"; [ "$AUTO" = 1 ] || { echo; read -r -p "엔터를 누르면 창을 닫습니다..." _; }; exit "$code"; }
die()  { echo; echo "  ${R}✗ $*${N}"; bye 1; }
pause(){ [ "$AUTO" = 1 ] && return 0; echo; read -r -p "  ${B}$* (준비되면 엔터)${N} " _; }

SRC="$(cd "$(dirname "$0")" && pwd)"
HOME_DIR="$HOME/meeting-transcriber"
MODELS="$HOME/models"
VM_DIR="$HOME/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"
CLAUDE="$HOME/.local/bin/claude"

[ "$AUTO" = 1 ] || clear
echo "${B}애플워치 녹음 → 자동 회의록 설치${N}"
[ "$AUTO" = 1 ] || echo "중간에 맥 비밀번호를 물으면 입력하세요 (입력해도 화면에 안 보이는 게 정상입니다)."

# ── 0. 기본 확인 ─────────────────────────────────────────────
step "0/8 기본 확인"
[ "$(uname -s)" = "Darwin" ] || die "맥에서만 실행할 수 있습니다."
[ "$(uname -m)" = "arm64" ] || die "Apple Silicon(M1 이상) 맥이 필요합니다."
ok "Apple Silicon 맥"

# ── 1. 프로그램 폴더를 홈으로 ────────────────────────────────
# 처음이면 통째로 복사. 이미 있으면 프로그램 파일만 새 버전으로 바꾸고 설정·사전·이력은 그대로 둔다.
step "1/8 프로그램 폴더 준비"
if [ "$SRC" != "$HOME_DIR" ]; then
  if [ -d "$HOME_DIR" ]; then
    rsync -a --exclude config.yaml --exclude glossary.yaml --exclude output --exclude state \
      --exclude logs --exclude work --exclude failed --exclude .venv "$SRC/" "$HOME_DIR/" \
      || die "프로그램 업데이트 실패: $HOME_DIR"
    ok "기존 설치를 새 버전으로 업데이트 (설정·사전·이력 유지): $HOME_DIR"
  else
    cp -R "$SRC" "$HOME_DIR" || die "폴더 복사 실패: $HOME_DIR"
    ok "홈 폴더로 복사: $HOME_DIR"
  fi
fi
xattr -dr com.apple.quarantine "$HOME_DIR" 2>/dev/null || true
chmod +x "$HOME_DIR"/*.sh "$HOME_DIR"/*.command 2>/dev/null || true
cd "$HOME_DIR" || die "폴더로 이동 실패"

# ── 2. Homebrew 와 도구 ──────────────────────────────────────
step "2/8 필수 프로그램 설치 (처음이면 10분 내외)"
if ! command -v brew >/dev/null 2>&1; then
  if [ "$AUTO" = 1 ]; then
    echo "  Homebrew 가 없습니다. 맥 비밀번호가 필요해서 터미널에서 직접 설치해야 합니다:"
    echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
    bye 12
  fi
  warn "Homebrew 를 설치합니다. 맥 비밀번호를 물으면 입력하세요."
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" || die "Homebrew 설치 실패"
  eval "$(/opt/homebrew/bin/brew shellenv)"
fi
ok "Homebrew: $(command -v brew)"
for f in python@3.12 ffmpeg whisper-cpp; do
  if brew list --formula "$f" >/dev/null 2>&1; then ok "$f 이미 있음"
  else echo "  설치 중: $f"; brew install "$f" >/dev/null || die "$f 설치 실패"; ok "$f 설치"; fi
done
PY="$(brew --prefix python@3.12)/bin/python3.12"
[ -x "$PY" ] || die "python3.12 를 찾을 수 없습니다"
export MT_PYTHON="$PY"
command -v whisper-cli >/dev/null || die "whisper-cli 를 찾을 수 없습니다 (brew reinstall whisper-cpp)"
ok "python: $PY"

# ── 3. 음성 인식 모델 ────────────────────────────────────────
step "3/8 음성 인식 모델 (약 1.6GB, 처음 한 번만)"
mkdir -p "$MODELS"
get() {  # 이어받기 지원. 크기가 작으면(실패한 다운로드) 다시 받는다
  local out="$MODELS/$1" url="$2" min="$3"
  if [ -f "$out" ] && [ "$(stat -f%z "$out")" -ge "$min" ]; then ok "$1 이미 있음"; return; fi
  echo "  받는 중: $1"
  if [ "$AUTO" = 1 ]; then curl -sSL -C - -o "$out" "$url"; else curl -L -C - --progress-bar -o "$out" "$url"; fi \
    || die "$1 다운로드 실패. 다시 실행하면 이어서 받습니다."
  [ "$(stat -f%z "$out")" -ge "$min" ] || die "$1 파일이 불완전합니다. 다시 실행하세요."
  ok "$1"
}
get ggml-large-v3-turbo.bin "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin" 1000000000
get ggml-silero-v5.1.2.bin  "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin" 500000

# ── 4. Claude Code (요약용) ──────────────────────────────────
# 자동 실행(launchd)은 ~/.local/bin/claude 네이티브 설치본만 안정적으로 부를 수 있다.
step "4/8 Claude Code (회의록 요약용)"
if [ ! -x "$CLAUDE" ]; then
  curl -fsSL https://claude.ai/install.sh | bash || die "Claude Code 설치 실패"
fi
[ -x "$CLAUDE" ] || die "Claude Code 실행 파일이 없습니다: $CLAUDE"
ok "Claude Code: $CLAUDE"
claude_ok() { env -u ANTHROPIC_API_KEY perl -e 'alarm 90; exec @ARGV' "$CLAUDE" -p "OK 라고만 답하세요" 2>/dev/null | grep -qi ok; }
if claude_ok; then
  ok "Claude 로그인 확인"
elif [ "$AUTO" = 1 ]; then
  echo "  Claude 로그인이 필요합니다. 터미널에서 아래를 실행해 로그인한 뒤 /exit 하고 다시 설치하세요:"
  echo "  ~/.local/bin/claude"
  bye 11
else
  warn "Claude 로그인이 필요합니다."
  echo "  곧 Claude 화면이 뜹니다. 안내에 따라 로그인(브라우저 창에서 허용)한 뒤,"
  echo "  Claude 입력창에 ${B}/exit${N} 를 입력하면 설치가 이어집니다."
  pause "시작하려면"
  "$CLAUDE"
  claude_ok && ok "Claude 로그인 확인" || warn "로그인 확인 실패. 요약만 빠지고 전사는 됩니다. 나중에 터미널에서 ~/.local/bin/claude 로 로그인하세요."
fi

# ── 5. 구글 드라이브 '회의록' 폴더 ───────────────────────────
step "5/8 구글 드라이브 연결"
DRIVES=()
while IFS= read -r d; do DRIVES+=("$d"); done < <(ls -d "$HOME"/Library/CloudStorage/GoogleDrive-* 2>/dev/null | grep -v '(' )
[ ${#DRIVES[@]} -gt 0 ] || die "구글 드라이브 폴더가 없습니다. Google Drive for desktop 을 설치·로그인한 뒤 다시 실행하세요."
if [ -n "${MT_DRIVE:-}" ]; then GD="$MT_DRIVE"
elif [ ${#DRIVES[@]} -eq 1 ]; then GD="${DRIVES[0]}"
elif [ "$AUTO" = 1 ]; then
  echo "  구글 계정이 여러 개입니다. 하나를 골라 MT_DRIVE 로 지정해 다시 실행하세요:"
  printf '  %s\n' "${DRIVES[@]}"
  bye 13
else
  echo "  구글 계정이 여러 개입니다. 회의록을 올릴 계정 번호를 고르세요:"
  select GD in "${DRIVES[@]}"; do [ -n "${GD:-}" ] && break; done
fi
MY=""
for n in "내 드라이브" "My Drive"; do [ -d "$GD/$n" ] && MY="$GD/$n" && break; done
[ -n "$MY" ] || die "'내 드라이브' 폴더를 찾지 못했습니다: $GD"
TARGET="$MY/회의록"
mkdir -p "$TARGET" || die "회의록 폴더 생성 실패: $TARGET"
ok "올릴 곳: $TARGET"
CORES="$(sysctl -n hw.perflevel0.physicalcpu 2>/dev/null || echo 8)"
"$PY" - "$HOME_DIR/config.yaml" "$TARGET" "$CORES" <<'EOF' || die "config.yaml 수정 실패"
import re, sys
p, target, cores = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(p, encoding="utf-8").read()
s = re.sub(r'^(\s*target_dir:\s*).*$', lambda m: m.group(1) + '"' + target + '"', s, count=1, flags=re.M)
s = re.sub(r'^(\s*threads:\s*)\d+.*$', lambda m: m.group(1) + cores, s, count=1, flags=re.M)
open(p, "w", encoding="utf-8").write(s)
EOF
ok "설정 완료 (전사 스레드 $CORES)"

# ── 6. 전체 디스크 접근 권한 ─────────────────────────────────
step "6/8 음성 메모 접근 권한"
PYREAL="$("$PY" -c 'import os,sys;print(os.path.realpath(sys.executable))')"
VM_ERR="$(ls "$VM_DIR" 2>&1 >/dev/null)"
if [ -z "$VM_ERR" ]; then
  ok "음성 메모 폴더 접근 가능"
elif echo "$VM_ERR" | grep -qi "no such file"; then
  echo
  echo "  ${Y}이 맥에 음성 메모가 아직 동기화되지 않았습니다.${N}"
  echo "  1) 시스템 설정 > [내 이름] > iCloud > '음성 메모' 켜기 (아이폰도 같은 설정)"
  echo "  2) 맥의 '음성 메모' 앱을 한 번 열고, 워치나 아이폰 녹음이 보일 때까지 기다리기"
  echo "  그 다음 설치를 다시 실행하세요."
  open -a "VoiceMemos" 2>/dev/null || true
  bye 14
else
  echo
  echo "  ${B}여기만 직접 해 주세요 (보안상 자동으로 못 하는 단계입니다).${N}"
  echo "  '전체 디스크 접근 권한' 설정 화면에서 + 버튼으로 아래를 추가합니다."
  echo
  echo "  1) 지금 이 설치를 실행 중인 앱 (보통 응용 프로그램 > 유틸리티 > 터미널)"
  echo "  2) python: + 버튼 → Cmd+Shift+G → 붙여넣기(Cmd+V) → 엔터 → 열기"
  echo "       (경로가 클립보드에 복사되어 있습니다: $PYREAL)"
  echo "  3) /bin/bash: + 버튼 → Cmd+Shift+G → /bin/bash 입력 → 엔터 → 열기"
  echo "  4) 모든 항목의 스위치가 켜져 있는지 확인"
  echo
  printf '%s' "$PYREAL" | pbcopy
  pause "설정 화면을 열려면"
  open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
  echo
  echo "  ${Y}다 추가했으면: 실행 중인 앱(터미널 등)을 완전히 종료(Cmd+Q)했다가 다시 열고, 설치를 다시 실행하세요.${N}"
  echo "  (앱을 다시 켜야 권한이 적용됩니다. 이미 끝난 단계는 자동으로 건너뜁니다.)"
  bye 10
fi

# ── 7. 자동 실행 등록 ────────────────────────────────────────
step "7/8 자동 실행 등록 (15분마다 새 녹음 확인)"
# 대화형이 아니면 install.sh 는 기존 녹음을 자동으로 제외하고 새 녹음만 처리한다
if [ "$AUTO" = 1 ]; then bash "$HOME_DIR/install.sh" </dev/null; else bash "$HOME_DIR/install.sh"; fi \
  || die "install.sh 실패. 위 메시지를 확인하세요."
ok "등록 완료"
if [ "$(pmset -g | awk '/^ *sleep /{print $2}')" != "0" ]; then
  if [ "$AUTO" = 1 ]; then
    warn "맥 잠자기가 켜져 있습니다. 녹음을 놓치지 않으려면 터미널에서: sudo pmset -a sleep 0"
  else
    read -r -p "  맥이 잠자기에 들어가면 녹음을 처리하지 못합니다. 잠자기를 끌까요? [Y/n] " a
    case "$a" in [Nn]*) warn "잠자기 유지. 맥이 깨어 있을 때만 처리됩니다.";;
      *) sudo pmset -a sleep 0 && ok "잠자기 끔";; esac
  fi
fi

# ── 8. 점검 ─────────────────────────────────────────────────
step "8/8 점검"
bash "$HOME_DIR/verify.sh" || warn "점검에 실패 항목이 있습니다. 위 결과를 확인하세요."

echo
echo "${G}${B}설치 완료!${N}"
echo "  • 워치로 녹음하면 15분 안에 아래 폴더에 전사문·회의록이 생깁니다."
echo "    $TARGET"
echo "  • 맥은 켜 두고 로그인 상태로 두세요."
echo "  • 상태 보기: 터미널에서  ~/meeting-transcriber/run.sh --status"
[ "$AUTO" = 1 ] || open "$TARGET" 2>/dev/null || true
bye 0
