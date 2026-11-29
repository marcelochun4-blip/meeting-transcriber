"""테스트용 오디오 생성. ffmpeg 필요.

사용: python3 tests/fixtures/make_fixtures.py <출력폴더>
생성물:
  tone_30s.m4a     30초 사인파 (정상 처리)
  tone_180s.m4a    3분 사인파 (분할 검증용, 작은 max_upload_mb 와 함께 사용)
  short_5s.m4a     5초 (min_duration_sec 미만)
  silence_30s.m4a  30초 무음
  corrupt.m4a      손상 파일
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def _ffmpeg(args: list[str]) -> None:
    subprocess.run([shutil.which("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *args],
                   check=True)


def tone(dst: Path, seconds: int, freq: int = 440) -> Path:
    _ffmpeg(["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
             "-ac", "1", "-c:a", "aac", "-b:a", "64k", str(dst)])
    return dst


def silence(dst: Path, seconds: int) -> Path:
    _ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono", "-t", str(seconds),
             "-c:a", "aac", "-b:a", "64k", str(dst)])
    return dst


def corrupt(dst: Path) -> Path:
    dst.write_bytes(b"not really audio " + os.urandom(4096))
    return dst


def make_all(out: Path) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    return {
        "tone_30s": tone(out / "tone_30s.m4a", 30),
        "tone_180s": tone(out / "tone_180s.m4a", 180, 523),
        "short_5s": tone(out / "short_5s.m4a", 5, 660),
        "silence_30s": silence(out / "silence_30s.m4a", 30),
        "corrupt": corrupt(out / "corrupt.m4a"),
    }


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "out"
    for name, p in make_all(target).items():
        print(f"{name}: {p}")
