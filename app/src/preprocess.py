"""ffmpeg 전처리: 길이 측정, 16kHz 모노 mp3 변환, 용량 기준 시간 분할."""
from __future__ import annotations

import json
import logging
import math
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger("preprocess")


class PreprocessError(Exception):
    pass


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise PreprocessError(f"{name} 를 찾을 수 없습니다. PATH 에 /opt/homebrew/bin 또는 /usr/local/bin 이 있는지 확인하십시오.")
    return path


def _run(cmd: list[str], timeout: int = 3600) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-5:]
        raise PreprocessError(f"{Path(cmd[0]).name} 실패 (코드 {proc.returncode}): " + " | ".join(tail))
    return proc


def probe_duration(path: Path) -> float:
    """오디오 길이(초). 손상 파일이면 PreprocessError."""
    proc = _run([
        _tool("ffprobe"), "-v", "error", "-show_entries", "format=duration",
        "-of", "json", str(path),
    ], timeout=120)
    try:
        dur = float(json.loads(proc.stdout)["format"]["duration"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
        raise PreprocessError(f"ffprobe 가 길이를 읽지 못했습니다: {path.name}") from e
    if not math.isfinite(dur) or dur <= 0:
        raise PreprocessError(f"ffprobe 길이 값 이상: {dur}")
    return dur


def convert(src: Path, dst: Path, bitrate_kbps: int) -> Path:
    """16kHz 모노. 하이패스 80Hz + 음량 정규화(loudnorm). dst 확장자가 .wav 면 무손실 PCM, 아니면 mp3."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    codec = (["-c:a", "pcm_s16le"] if dst.suffix.lower() == ".wav"
             else ["-c:a", "libmp3lame", "-b:a", f"{bitrate_kbps}k"])
    _run([
        _tool("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-i", str(src),
        "-vn", "-map", "0:a:0",
        "-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
        "-ac", "1", "-ar", "16000",
        *codec,
        str(dst),
    ])
    if not dst.exists() or dst.stat().st_size == 0:
        raise PreprocessError(f"변환 결과가 비어 있습니다: {dst}")
    return dst


def segment_seconds(duration: float, file_bytes: int, max_bytes: int) -> int:
    """용량 상한을 넘지 않는 조각 길이(초). 실측 바이트/초에 10% 여유를 둔다."""
    bytes_per_sec = file_bytes / duration
    sec = int((max_bytes * 0.9) / bytes_per_sec)
    return max(60, sec)


def split(src: Path, out_dir: Path, segment_sec: int) -> list[Path]:
    """시간 기준 분할. 재인코딩 없이 스트림 복사."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pattern = out_dir / "chunk_%03d.mp3"
    _run([
        _tool("ffmpeg"), "-hide_banner", "-nostdin", "-y", "-i", str(src),
        "-f", "segment", "-segment_time", str(segment_sec), "-reset_timestamps", "1",
        "-c", "copy", str(pattern),
    ])
    chunks = sorted(out_dir.glob("chunk_*.mp3"))
    if not chunks:
        raise PreprocessError("분할 결과가 없습니다")
    return chunks


def prepare(src: Path, work: Path, pcfg: dict, allow_split: bool = True,
            lossless: bool = False) -> tuple[list[Path], int, float]:
    """변환 후 필요 시 분할. (조각 목록, 조각 길이초, 전체 길이초) 반환.

    분할하지 않으면 조각 길이는 전체 길이(올림)다. 조각 i 의 시작 오프셋은 i * segment_sec.
    lossless 는 업로드 용량 제한이 없는 local 엔진용. 저비트레이트 mp3 는 whisper.cpp 의 VAD 가
    발화를 놓치게 만든다(아이폰 녹음 5분 중 한 문장만 남은 사례).
    """
    converted = convert(src, work / ("converted.wav" if lossless else "converted.mp3"), int(pcfg["bitrate_kbps"]))
    duration = probe_duration(converted)
    size = converted.stat().st_size
    max_bytes = int(float(pcfg["max_upload_mb"]) * 1024 * 1024)

    if not allow_split or size <= max_bytes:
        return [converted], int(math.ceil(duration)), duration

    seg = segment_seconds(duration, size, max_bytes)
    chunks = split(converted, work / "chunks", seg)
    for c in chunks:
        if c.stat().st_size > max_bytes:
            raise PreprocessError(f"분할 조각이 상한을 넘습니다: {c.name} {c.stat().st_size} bytes")
    log.info("분할: %d개 조각, 조각당 %d초 (변환본 %.1fMB)", len(chunks), seg, size / 1048576)
    return chunks, seg, duration
