"""감시 폴더 스캔, SHA-256, 파일 크기 안정 판정."""
from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path

from config import AUDIO_EXTS

log = logging.getLogger("watcher")

# 음성 메모 앱의 내부 폴더. 원본 녹음의 사본(ApplicationAssets/<UUID>/composedAsset.m4a 등)이 생기는데
# 컨테이너가 달라 해시 중복 검사를 통과하므로, 같은 녹음이 두 번 전사된다.
SKIP_DIRS = {"ApplicationAssets", "CaptureRecovery", "CloudRecordings_ckAssets"}

FDA_HINT = (
    "macOS 전체 디스크 접근 권한이 필요할 수 있습니다. "
    "시스템 설정 > 개인정보 보호 및 보안 > 전체 디스크 접근 권한에 python3 실행 파일과 /bin/bash 를 추가하십시오."
)


def scan(watch_dirs: list[Path]) -> list[Path]:
    """watch_dirs 하위를 재귀 스캔해 오디오 파일 목록을 돌려준다. 폴더 오류는 경고 후 다음 폴더로 진행."""
    found: list[Path] = []
    for root in watch_dirs:
        if not root.exists():
            log.warning("감시 폴더 없음: %s", root)
            continue
        if not root.is_dir():
            log.warning("감시 경로가 폴더가 아님: %s", root)
            continue

        def on_error(err: OSError) -> None:
            if isinstance(err, PermissionError):
                log.warning("접근 권한 거부: %s. %s", err.filename, FDA_HINT)
            else:
                log.warning("폴더 읽기 실패: %s (%s)", err.filename, err)

        for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS]
            for name in filenames:
                if name.startswith("."):
                    continue  # iCloud 미다운로드 자리표시자(.xxx.icloud) 등
                if Path(name).suffix.lower() in AUDIO_EXTS:
                    found.append(Path(dirpath) / name)
    found.sort(key=lambda p: _mtime(p))
    return found


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def sha256_file(path: Path, bufsize: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(bufsize):
            h.update(chunk)
    return h.hexdigest()


def file_hash(path: Path, state=None) -> str:
    """해시 캐시(state)가 있으면 경로/크기/mtime 이 같을 때 재사용한다."""
    st = path.stat()
    if state is not None:
        cached = state.cached_hash(path, st.st_size, st.st_mtime_ns)
        if cached:
            return cached
    sha = sha256_file(path)
    if state is not None:
        state.store_hash(path, st.st_size, st.st_mtime_ns, sha)
    return sha


def wait_stable(path: Path, wait_sec: float, tries: int, sleep=time.sleep) -> bool:
    """wait_sec 간격으로 크기를 재서 연속 두 번 같으면 안정. tries 회 확인 후에도 변하면 False(보류)."""
    try:
        prev = path.stat().st_size
    except OSError:
        return False
    for _ in range(max(1, tries)):
        sleep(wait_sec)
        try:
            cur = path.stat().st_size
        except OSError:
            return False
        if cur == prev and cur > 0:
            return True
        prev = cur
    return False
