"""전사 파일(.txt, .meta.json) 생성과 드라이브 적재.

적재는 Publisher 어댑터로 분리한다. 지금은 Drive for desktop 로컬 동기화 폴더 복사(LocalFolderPublisher)만
구현하며, 후속 단계에서 Drive API 어댑터로 교체할 수 있다.
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

from transcribe import TranscriptResult


class PublishError(Exception):
    pass


# ---------------------------------------------------------------- 파일 생성

# 음성 메모 파일명 "20260921 095356-6A91FC40.m4a" 의 앞부분이 실제 녹음 시각이다.
# 파일 생성 시각은 iCloud 로 내려받은 시각이라 쓰지 않는다.
_VOICE_MEMO_NAME = re.compile(r"^(\d{8}) (\d{6})\b")


def recorded_at(src: Path) -> datetime:
    m = _VOICE_MEMO_NAME.match(src.name)
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    st = src.stat()
    ts = getattr(st, "st_birthtime", None) or st.st_mtime
    return datetime.fromtimestamp(ts).replace(microsecond=0)


def slugify(name: str) -> str:
    """확장자 제거, 공백/특수문자 -> 하이픈. 한글과 영숫자는 유지."""
    stem = Path(name).stem
    slug = re.sub(r"[^0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ]+", "-", stem)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug or "recording"


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_duration(sec: float) -> str:
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}시간 {m}분 {s}초" if h else f"{m}분 {s}초"


def render_txt(result: TranscriptResult, *, source_name: str, rec: datetime,
               duration_sec: float, engine: str, model: str) -> str:
    lines = [
        f"# 녹음: {rec:%Y-%m-%d %H:%M}",
        f"# 길이: {fmt_duration(duration_sec)}",
        f"# 엔진: {engine} / {model}",
        f"# 원본: {source_name}",
        "",
    ]
    if result.segments:
        lines += [f"[{fmt_ts(start)}] {text}" for start, text in result.segments]
    else:
        lines.append(result.text)
    return "\n".join(lines).rstrip() + "\n"


def write_outputs(result: TranscriptResult, *, src: Path, sha: str, duration_sec: float,
                  engine: str, model: str, chunks: int, cost_usd: float,
                  output_dir: Path, rec: datetime | None = None,
                  source_name: str | None = None) -> tuple[Path, Path]:
    """output_dir 에 .txt 와 .meta.json 을 쓰고 두 경로를 돌려준다.

    rec, source_name 은 실패 큐 사본을 재처리할 때 원본의 녹음 시각과 파일명을 유지하기 위한 것이다.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    rec = rec or recorded_at(src)
    source_name = source_name or src.name
    base = f"{rec:%Y%m%d}_{rec:%H%M}_{slugify(source_name)}"
    txt_path = output_dir / f"{base}.txt"
    # 같은 이름의 다른 녹음이 있으면 해시 앞자리를 붙여 덮어쓰기를 피한다
    if txt_path.exists() and _meta_sha(output_dir / f"{base}.meta.json") not in (None, sha):
        base = f"{base}-{sha[:6]}"
        txt_path = output_dir / f"{base}.txt"
    meta_path = output_dir / f"{base}.meta.json"

    txt_path.write_text(
        render_txt(result, source_name=source_name, rec=rec, duration_sec=duration_sec,
                   engine=engine, model=model),
        encoding="utf-8",
    )
    meta = {
        "source_name": source_name,
        "source_sha256": sha,
        "recorded_at": rec.isoformat(),
        "duration_sec": int(round(duration_sec)),
        "engine": engine,
        "model": model,
        "chunks": chunks,
        "cost_usd": round(cost_usd, 4),
        "processed_at": datetime.now().replace(microsecond=0).isoformat(),
        "transcript_file": txt_path.name,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return txt_path, meta_path


def _meta_sha(meta_path: Path) -> str | None:
    try:
        return json.loads(meta_path.read_text(encoding="utf-8")).get("source_sha256")
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- 적재 어댑터

class Publisher:
    def publish(self, files: list[Path]) -> list[Path]:
        raise NotImplementedError


class LocalFolderPublisher(Publisher):
    """Drive for desktop 동기화 폴더로 복사. 업로드 완료는 앱 책임이며 여기서는 로컬 복사 성공까지 보장한다."""

    def __init__(self, target_dir: Path, verify: bool = True):
        self.target_dir = target_dir
        self.verify = verify

    def publish(self, files: list[Path]) -> list[Path]:
        if not self.target_dir or not self.target_dir.is_dir():
            # 오타 경로에 파일을 흘리지 않도록 절대 새로 만들지 않는다
            raise PublishError(f"drive.target_dir 이 존재하지 않습니다: {self.target_dir}")
        out = []
        for f in files:
            dst = self.target_dir / f.name
            tmp = self.target_dir / f".{f.name}.partial"
            try:
                shutil.copyfile(f, tmp)
                tmp.replace(dst)
            except OSError as e:
                tmp.unlink(missing_ok=True)
                raise PublishError(f"드라이브 복사 실패: {dst} ({e})") from e
            if self.verify:
                if not dst.exists():
                    raise PublishError(f"복사 후 대상 파일이 없습니다: {dst}")
                if dst.stat().st_size != f.stat().st_size:
                    raise PublishError(
                        f"복사 후 크기 불일치: {dst} ({dst.stat().st_size} != {f.stat().st_size})")
            out.append(dst)
        return out


def make_publisher(cfg: dict) -> Publisher:
    drive = cfg["drive"]
    return LocalFolderPublisher(drive["target_dir"], bool(drive.get("verify_after_copy", True)))
