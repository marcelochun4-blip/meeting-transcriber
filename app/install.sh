#!/bin/bash
# 의존성 설치 + 런타임 폴더 생성 + launchd 등록. 여러 번 실행해도 안전하다.
#   ./install.sh              설치/재등록
#   ./install.sh --uninstall  launchd 등록 해제 (파일과 이력은 남긴다)
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
LABEL="com.user.meetingtranscriber"
PLIST_DST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [ "${1:-}" = "--uninstall" ]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST_DST"
  echo "launchd 등록을 해제했습니다: $PLIST_DST"
  exit 0
fi

[ "$(uname -s)" = "Darwin" ] || { echo "macOS 에서만 설치할 수 있습니다"; exit 1; }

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

PY="$(find_python)" || { echo "Python 3.11 이상이 필요합니다: brew install python@3.12"; exit 1; }
command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || { echo "ffmpeg 가 필요합니다: brew install ffmpeg"; exit 1; }
echo "python3: $PY"

echo "== 파이썬 의존성 설치 (--user)"
if ! "$PY" -m pip install --user -q -r "$DIR/requirements.txt" 2>/tmp/mt_pip_err.$$; then
  if grep -q "externally-managed-environment" /tmp/mt_pip_err.$$; then
    # Homebrew Python 은 PEP 668 로 --user 설치도 막는다. 사용자 site-packages 에만 설치되므로 허용한다.
    "$PY" -m pip install --user -q --break-system-packages -r "$DIR/requirements.txt"
  else
    cat /tmp/mt_pip_err.$$; rm -f /tmp/mt_pip_err.$$; exit 1
  fi
fi
rm -f /tmp/mt_pip_err.$$

if [ ! -f "$DIR/config.yaml" ]; then
  cp "$DIR/config.example.yaml" "$DIR/config.yaml"
  echo "config.yaml 을 만들었습니다. drive.target_dir 등을 채운 뒤 다시 실행하십시오."
  exit 1
fi

cfg() { "$PY" "$DIR/src/config.py" --config "$DIR/config.yaml" "$@"; }
cfg check || { echo "config.yaml 을 수정한 뒤 다시 실행하십시오."; exit 1; }

echo "== 런타임 폴더 생성 (드라이브 폴더는 만들지 않음)"
while IFS= read -r d; do
  [ -n "$d" ] && mkdir -p "$d" && echo "  $d"
done < <(cfg runtime_dirs)

chmod +x "$DIR/run.sh" "$DIR/verify.sh" "$DIR/install.sh"

echo "== launchd plist 생성"
mkdir -p "$HOME/Library/LaunchAgents"
"$PY" - "$DIR" "$PY" "$PLIST_DST" <<'EOF'
import sys
from pathlib import Path
from xml.sax.saxutils import escape
root, py, dst = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
sys.path.insert(0, str(root / "src"))
import config
cfg = config.load(root / "config.yaml")
watch = "\n".join(f"        <string>{escape(str(p))}</string>" for p in cfg["paths"]["watch_dirs"])
tpl = (root / "com.user.meetingtranscriber.plist").read_text(encoding="utf-8")
out = (tpl.replace("__RUN_SH__", escape(str(root / "run.sh")))
          .replace("__PROJECT_DIR__", escape(str(root)))
          .replace("__PYTHON__", escape(py))
          .replace("__LOG_DIR__", escape(str(cfg["paths"]["log_dir"])))
          .replace("__WATCH_PATHS__", watch))
assert "__" not in out.replace("__init__", ""), "치환되지 않은 플레이스홀더가 있습니다"
dst.write_text(out, encoding="utf-8")
print(f"  {dst}")
EOF
plutil -lint "$PLIST_DST" >/dev/null

STATE_DB_EXISTS=0
"$PY" - "$DIR" <<'EOF' && STATE_DB_EXISTS=1 || true
import sys
sys.path.insert(0, sys.argv[1] + "/src")
import config
sys.exit(0 if config.load(sys.argv[1] + "/config.yaml")["paths"]["state_db"].exists() else 1)
EOF
if [ $STATE_DB_EXISTS -eq 0 ]; then
  # RunAtLoad 로 등록 즉시 스캔이 돌기 때문에, 첫 설치에서는 기존 녹음 처리 여부를 먼저 정한다
  echo "== 첫 설치: 감시 폴더의 기존 녹음 처리 방침"
  if [ -t 0 ]; then
    read -r -p "  기존 녹음은 전사하지 않고 이후 새 녹음만 처리할까요? [Y/n] " ans
    case "${ans:-Y}" in
      [Nn]*) echo "  기존 녹음도 전사합니다 (월 비용 상한까지)";;
      *) "$DIR/run.sh" --mark-existing;;
    esac
  else
    echo "  비대화식 실행이라 기존 녹음을 제외합니다 (run.sh --mark-existing)"
    "$DIR/run.sh" --mark-existing
  fi
fi

echo "== launchd 등록"
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST_DST"
launchctl enable "$DOMAIN/$LABEL"
echo "  등록 완료: $LABEL"

REAL_PY="$("$PY" -c 'import os, sys; print(os.path.realpath(sys.executable))')"
cat <<MSG

설치가 끝났습니다. 남은 수동 작업:
  1) 전체 디스크 접근 권한 (음성 메모 폴더 접근용)
     시스템 설정 > 개인정보 보호 및 보안 > 전체 디스크 접근 권한 에 다음을 추가:
       $REAL_PY
       /bin/bash
  2) OpenAI 키를 키체인에 저장 (engine: openai 인 경우)
       security add-generic-password -a "\$USER" -s <secrets.openai.keychain_service> -T /usr/bin/security -w
  3) 점검:   ./verify.sh --online
  로그: $(cfg log_dir)/pipeline.log
MSG
