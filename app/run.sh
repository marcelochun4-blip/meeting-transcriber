#!/bin/bash
# launchd 진입점. 인자가 없으면 --scan 으로 실행한다.
# 수동 실행 예: ./run.sh --status   /   ./run.sh --file ~/Desktop/test.m4a
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"

# launchd 는 최소 환경으로 실행되므로 Homebrew 경로를 직접 넣는다
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONIOENCODING=utf-8
export LANG="${LANG:-ko_KR.UTF-8}"

# install.sh 가 plist 의 MT_PYTHON 에 3.11 이상 python3 경로를 기록한다
# 전용 가상환경(.venv)을 우선 사용한다. brew 의 python 버전이 올라가도 패키지가 사라지지 않게 하기 위함.
if [ -x "$DIR/.venv/bin/python" ]; then
  PY="$DIR/.venv/bin/python"
else
  PY="${MT_PYTHON:-$(command -v python3)}"
fi

cd "$DIR" || exit 1
if [ $# -eq 0 ]; then
  set -- --scan
fi
exec "$PY" "$DIR/src/pipeline.py" "$@"
