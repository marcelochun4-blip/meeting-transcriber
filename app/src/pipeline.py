"""오케스트레이션과 CLI 진입점.

흐름: 스캔 -> 해시 중복 제거 -> 크기 안정 판정 -> ffmpeg 전처리/분할 -> STT -> 정제
      -> 전사 파일 생성 -> 드라이브 적재 -> 이력/보관/알림
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

import config as config_mod
import notify
import preprocess
import publish
import summarize as summarize_mod
import transcribe as transcribe_mod
import watcher
from state import State

log = logging.getLogger("pipeline")

# process_file 결과 코드
DONE, SKIPPED, FAILED, DEFERRED, DUPLICATE, BUDGET, DRY = (
    "done", "skipped", "failed", "deferred", "duplicate", "budget", "dry")


class BudgetExceeded(Exception):
    pass


# ---------------------------------------------------------------- 락

class Lock:
    """O_EXCL 락 파일. lock_timeout_sec 이 지난 락은 무효로 보고 회수한다."""

    def __init__(self, path: Path, timeout_sec: int):
        self.path = path
        self.timeout = timeout_sec
        self.held = False

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w") as f:
                    f.write(f"{os.getpid()} {datetime.now().isoformat()}\n")
                self.held = True
                return True
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except FileNotFoundError:
                    continue
                if age > self.timeout:
                    log.warning("오래된 락 파일(%.0f초)을 무효화합니다: %s", age, self.path)
                    self.path.unlink(missing_ok=True)
                    continue
                return False
        return False

    def release(self) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)
            self.held = False


# ---------------------------------------------------------------- 정제

def load_glossary(path: Path | None) -> list[tuple[re.Pattern, str]]:
    if not path or not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    rules = data.get("replacements") or {}
    out = []
    for wrong, right in rules.items():
        if wrong is None or str(wrong).strip() == "":
            continue
        out.append((re.compile(re.escape(str(wrong)), re.IGNORECASE), str(right if right is not None else "")))
    # whisper 가 무음 구간에 지어내는 문구. 지운 뒤 빈 구간은 버려지고, 전부 비면 무음으로 skipped 된다.
    for phrase in data.get("hallucinations") or []:
        if phrase is not None and str(phrase).strip():
            out.append((re.compile(re.escape(str(phrase).strip()) + r"[.!。\s]*", re.IGNORECASE), ""))
    return out


def load_vocab(path: Path | None) -> dict:
    """glossary.yaml 의 고유명사 단어장(vocabulary), 동음이의어(homonyms), 확인된 오인식(known_errors)."""
    if not path or not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    out = {k: data.get(k) for k in ("vocabulary", "homonyms", "known_errors", "roles", "prompt_exclude",
                                         "personal_categories") if data.get(k)}
    return out


def build_prompt(vocab: dict) -> str:
    """whisper 초기 프롬프트. 범주별로 한 문장씩, 쉼표로 이어 실제 문장처럼 만든다.

    prompt_exclude 범주(기본: 사람·임원)는 넣지 않는다. 이름을 프롬프트에 넣으면 whisper 가 비슷한 소리에
    이름을 끼워 넣는 것이 확인됨.
    이름 표기는 교정·요약 단계에서 맞춘다.
    """
    skip = set(vocab.get("prompt_exclude") or ["사람", "임원"])
    if vocab.get("prompt_terms"):
        skip |= set(vocab.get("material_prompt_exclude") or ["용어"])
    groups = [", ".join(str(w) for w in words) for cat, words in (vocab.get("vocabulary") or {}).items()
              if words and cat not in skip]
    # 회의자료 핵심 용어. whisper 프롬프트 한도(약 220토큰) 안에 들도록 글자 수로 자른다
    extra, budget = [], int(vocab.get("prompt_char_budget") or (300 if vocab.get("prompt_terms") else 190)) \
        - sum(len(g) + 2 for g in groups)
    for t in vocab.get("prompt_terms") or []:
        if budget - (len(t) + 2) < 0:
            break
        extra.append(t)
        budget -= len(t) + 2
    if extra:
        groups.append(", ".join(extra))
    return ". ".join(groups) + ("." if groups else "")


# ---------------------------------------------------------------- 회의자료

MATERIAL_EXT = {".pdf", ".pptx", ".docx", ".txt", ".md"}


def find_material(rec: datetime, cfg: dict) -> Path | None:
    """회의자료 폴더에서 녹음 시각과 가장 가까운(수정 시각 기준, window_hours 이내) 자료 하나."""
    mcfg = cfg.get("materials") or {}
    d = mcfg.get("dir")
    if not mcfg.get("enabled", True) or not d:
        return None
    base = Path(cfg["_config_path"]).parent if cfg.get("_config_path") else Path(__file__).resolve().parents[1]
    d = config_mod.expand_path(d, base)
    if not d or not d.is_dir():
        return None
    win = float(mcfg.get("window_hours") or 12) * 3600
    best, best_gap = None, None
    for f in d.iterdir():
        if f.is_file() and f.suffix.lower() in MATERIAL_EXT and not f.name.startswith("."):
            gap = abs(f.stat().st_mtime - rec.timestamp())
            if gap <= win and (best_gap is None or gap < best_gap):
                best, best_gap = f, gap
    return best


def material_text(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".pdf":
        exe = shutil.which("pdftotext") or "/opt/homebrew/bin/pdftotext"
        proc = subprocess.run([exe, "-layout", str(path), "-"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=300)
        return proc.stdout
    if suf in (".pptx", ".docx"):
        import zipfile
        tag = "a:t" if suf == ".pptx" else "w:t"
        out = []
        with zipfile.ZipFile(path) as z:
            names = sorted(n for n in z.namelist() if n.endswith(".xml") and
                           (n.startswith("ppt/slides/slide") if suf == ".pptx" else n == "word/document.xml"))
            for n in names:
                xml = z.read(n).decode("utf-8", errors="replace")
                out.append(" ".join(re.findall(rf"<{tag}[^>]*>([^<]*)</{tag}>", xml)))
        return "\n".join(out)
    return path.read_text(encoding="utf-8", errors="replace")


def material_vocab(path: Path, vocab: dict, cfg: dict) -> dict:
    """기본 단어장 + 회의자료 용어. 자료가 있는 회의는 업무 회의로 보고 개인 범주(가족·개인 시스템)는 뺀다."""
    import hashlib
    v = dict(vocab)
    personal = set(vocab.get("personal_categories") or [])
    if personal:
        v["vocabulary"] = {k: w for k, w in (vocab.get("vocabulary") or {}).items() if k not in personal}
        pw = [str(w) for k, ws in (vocab.get("vocabulary") or {}).items() if k in personal for w in ws]
        v["known_errors"] = {a: b for a, b in (vocab.get("known_errors") or {}).items()
                             if not any(w in str(b) or w in str(a) for w in pw)}
    cache = path.parent / ".cache"
    key = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    cf = cache / f"{key}.json"
    data = None
    if cf.exists():
        try:
            data = json.loads(cf.read_text(encoding="utf-8"))
        except ValueError:
            data = None
    if not data:
        text = material_text(path)
        terms = summarize_mod.extract_terms(text, cfg)
        top = summarize_mod.rank_terms(terms, cfg, material=text) if terms else []
        data = {"file": path.name, "terms": terms, "prompt_terms": top, "agenda": text[:2500]}
        cache.mkdir(parents=True, exist_ok=True)
        cf.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    v["material_terms"] = data.get("terms") or []
    v["prompt_terms"] = data.get("prompt_terms") or []
    v["material_agenda"] = data.get("agenda") or ""
    return v


# 같은 구절(2~60자)이 3번 이상 연달아 반복되면 whisper 디코더 루프로 보고 한 번만 남긴다
_LOOP = re.compile(r"(.{2,60}?)(?:[\s,.·]*\1){2,}", re.S)


def collapse_loops(s: str) -> str:
    prev = None
    while prev != s:
        prev = s
        s = _LOOP.sub(lambda m: m.group(1), s)
    return s


def _norm(t: str) -> str:
    return re.sub(r"[\s.,!?~·]", "", t)


def refine(result: transcribe_mod.TranscriptResult, glossary) -> transcribe_mod.TranscriptResult:
    def fix(s: str) -> str:
        for pat, rep in glossary:
            s = pat.sub(rep, s)
        s = collapse_loops(s)
        return re.sub(r"[ \t]+", " ", s).strip(" ,\t")

    segs, last = [], None
    for start, t in result.segments:
        t = fix(t)
        if not t:
            continue
        key = _norm(t)
        if key == last:  # 바로 앞 구간과 같은 문장이 반복되면 버린다 (무음·잡음 구간 환각의 전형)
            continue
        last = key
        segs.append((start, t))
    if result.segments:
        text = "\n".join(t for _, t in segs)
    else:
        text = "\n".join(line for line in (fix(l) for l in result.text.splitlines()) if line)
    return transcribe_mod.TranscriptResult(text=text, segments=segs)


# ---------------------------------------------------------------- 파이프라인

class Pipeline:
    def __init__(self, cfg: dict, *, dry_run: bool = False, stt=None, publisher=None, summarizer=None,
                 sleep=time.sleep):
        self.cfg = cfg
        self.dry_run = dry_run
        self.stt = stt  # None 이면 transcribe.transcribe (테스트에서 스텁 주입)
        self.summarizer = summarizer  # None 이면 summarize.summarize (테스트에서 스텁 주입)
        self.summary_auth_failed = False  # 로그인 만료가 확인되면 이번 실행에서는 요약을 더 시도하지 않는다
        self.publisher = publisher or publish.make_publisher(cfg)
        self.sleep = sleep
        self.paths = cfg["paths"]
        self.state = State(self.paths["state_db"])
        self.glossary = load_glossary(self.paths.get("glossary_file"))
        self.vocab = load_vocab(self.paths.get("glossary_file"))
        # config 의 stt.prompt 가 비어 있으면 단어장으로 whisper 초기 프롬프트를 만든다
        self.auto_prompt = not str(cfg["stt"].get("prompt") or "").strip()
        if self.auto_prompt and self.vocab.get("vocabulary"):
            cfg["stt"]["prompt"] = build_prompt(self.vocab)
        self.budget_notified = False

    def close(self) -> None:
        self.state.close()

    # ---- 진입점들 ----
    def scan(self) -> dict[str, int]:
        files = watcher.scan(self.paths["watch_dirs"])
        log.info("스캔: 오디오 파일 %d개", len(files))
        summary: dict[str, int] = {}
        for f in files:
            try:
                code = self.process_file(f)
            except BudgetExceeded as e:
                self._budget_stop(str(e))
                summary[BUDGET] = summary.get(BUDGET, 0) + 1
                break
            summary[code] = summary.get(code, 0) + 1
        log.info("스캔 결과: %s", summary or "처리 대상 없음")
        if not self.dry_run:
            try:
                self.summarize_pending()
            except Exception:  # noqa: BLE001 - 요약 보충 실패가 스캔 결과를 바꾸지 않게 한다
                log.exception("요약 보충 중 예외")
        return summary

    def retry_failed(self) -> dict[str, int]:
        root = self.paths["failed_dir"]
        summary: dict[str, int] = {}
        if not root.exists():
            log.info("실패 큐가 비어 있습니다")
            return summary
        for f in sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in config_mod.AUDIO_EXTS):
            sha = watcher.sha256_file(f)
            row = self.state.get(sha)
            if row and row["status"] == DONE:
                self._drop_failed_copy(f)
                continue
            try:
                if row and row["transcript_path"] and Path(row["transcript_path"]).exists() \
                        and (row["error"] or "").startswith("적재 실패"):
                    code = self._republish(sha, row)
                else:
                    code = self.process_file(
                        f, force=True,
                        rec=_parse_dt(row["recorded_at"]) if row else None,
                        source_name=row["source_name"] if row else None,
                        source_path=row["source_path"] if row else None,
                        from_queue=True,
                    )
            except BudgetExceeded as e:
                self._budget_stop(str(e))
                summary[BUDGET] = summary.get(BUDGET, 0) + 1
                break
            if code in (DONE, SKIPPED):
                self._drop_failed_copy(f)
            summary[code] = summary.get(code, 0) + 1
        log.info("실패 큐 재처리 결과: %s", summary or "대상 없음")
        return summary

    def mark_existing(self) -> int:
        """도입 시점의 기존 녹음을 skipped 로 기록해 백로그 전체가 전사되는 것을 막는다."""
        for d in self.paths["watch_dirs"]:
            if d.is_dir():
                os.listdir(d)  # 권한이 없으면 PermissionError. 0건 기록 후 백로그가 전사되는 사고를 막는다
        n = 0
        for f in watcher.scan(self.paths["watch_dirs"]):
            sha = watcher.file_hash(f, self.state)
            if self.state.status_of(sha) is None:
                self.state.record(sha, source_path=f, source_name=f.name, status=SKIPPED,
                                  error="baseline: 도입 이전 녹음")
                n += 1
        log.info("기존 녹음 %d건을 skipped 로 기록했습니다", n)
        return n

    # ---- 단건 처리 ----
    def process_file(self, path: Path, *, force: bool = False, rec: datetime | None = None,
                     source_name: str | None = None, source_path: str | None = None,
                     from_queue: bool = False) -> str:
        source_name = source_name or path.name
        source_path = source_path or str(path)
        try:
            sha = watcher.file_hash(path, self.state)
        except PermissionError:
            log.warning("파일 접근 권한 거부: %s. %s", path, watcher.FDA_HINT)
            return FAILED
        except OSError as e:
            log.warning("파일 읽기 실패: %s (%s)", path, e)
            return DEFERRED

        if not force:
            if self.state.status_of(sha) in (DONE, SKIPPED, FAILED):
                return DUPLICATE
            pcfg = self.cfg["preprocess"]
            if not watcher.wait_stable(path, float(pcfg["stability_wait_sec"]),
                                       int(pcfg["stability_tries"]), sleep=self.sleep):
                log.info("동기화 미완료로 보류: %s", path.name)
                return DEFERRED
            sha = watcher.file_hash(path, self.state)  # 안정화 뒤 확정 해시
            if self.state.status_of(sha) in (DONE, SKIPPED, FAILED):
                return DUPLICATE
            # 음성 메모 앱은 이미 있는 녹음 파일을 다시 쓰기도 한다(제목 변경, 앱 자체 전사 추가 등).
            # 내용 해시만 보면 새 녹음으로 오인해 같은 회의가 두 번 전사되므로 경로로도 막는다.
            prev = self.state.done_for_path(source_path)
            if prev:
                log.info("이미 전사한 녹음이 앱에서 다시 저장됨. 건너뜀: %s", source_name)
                self.state.record(sha, source_path=source_path, source_name=source_name, status=SKIPPED,
                                  error=f"같은 녹음 재저장 (이전 처리 {prev['id'][:12]})")
                return DUPLICATE

        log.info("처리 시작: %s (%s)", source_name, sha[:12])
        work = self.paths["work_dir"] / sha[:12]
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        stt_cfg = self.cfg["stt"]
        engine, model = stt_cfg["engine"], (stt_cfg["model"] if stt_cfg["engine"] == "openai"
                                             else Path(str(stt_cfg["local"]["model_file"])).name)
        rec = rec or publish.recorded_at(path)
        base_fields = dict(source_path=source_path, source_name=source_name,
                           recorded_at=rec.isoformat(), engine=engine, model=model)
        try:
            try:
                duration = preprocess.probe_duration(path)
            except preprocess.PreprocessError as e:
                return self._fail(path, sha, base_fields, f"손상 파일 또는 ffprobe 실패: {e}", from_queue)

            if duration < float(self.cfg["preprocess"]["min_duration_sec"]):
                log.info("최소 길이 미만 %.1f초: %s", duration, source_name)
                if not self.dry_run:
                    self.state.record(sha, **base_fields, duration_sec=int(duration), status=SKIPPED,
                                      error=f"길이 {duration:.1f}초 < min_duration_sec")
                return SKIPPED

            est_cost = self._cost(duration)
            if not self.dry_run:
                self._check_budget(est_cost)

            chunks, seg, _ = preprocess.prepare(path, work, self.cfg["preprocess"],
                                                allow_split=(engine == "openai"), lossless=(engine == "local"))
            if self.dry_run:
                print(f"  [dry-run] {source_name}: {duration:.0f}초, 조각 {len(chunks)}개"
                      f" (조각당 {seg}초), 예상 비용 ${est_cost:.4f}")
                return DRY

            stt = self.stt or transcribe_mod.transcribe
            stt_cfg_run = self.cfg
            material = None if self.stt else find_material(rec, self.cfg)
            if material:
                try:
                    mv = material_vocab(material, self.vocab, self.cfg)
                    stt_cfg_run = dict(self.cfg)
                    stt_cfg_run["stt"] = dict(self.cfg["stt"])
                    if self.auto_prompt:
                        stt_cfg_run["stt"]["prompt"] = build_prompt(mv)
                    log.info("회의자료 연결: %s (용어 %d개)", material.name, len(mv.get("material_terms") or []))
                except Exception as e:  # noqa: BLE001 - 자료 문제로 전사를 막지 않는다
                    log.warning("회의자료 처리 실패, 자료 없이 진행: %s (%s)", material.name, e)
                    material = None
            result = refine(stt(chunks, seg, stt_cfg_run), self.glossary)
            if not result.text.strip():
                log.info("전사 결과 없음(무음): %s", source_name)
                self.state.record(sha, **base_fields, duration_sec=int(duration), chunks=len(chunks),
                                  cost_usd=est_cost, status=SKIPPED, error="전사 결과가 비어 있음")
                return SKIPPED

            txt, meta = publish.write_outputs(
                result, src=path, sha=sha, duration_sec=duration, engine=engine, model=model,
                chunks=len(chunks), cost_usd=est_cost, output_dir=self.paths["output_dir"],
                rec=rec, source_name=source_name)
            fields = dict(base_fields, duration_sec=int(round(duration)), chunks=len(chunks),
                          cost_usd=est_cost, transcript_path=txt)
            if material:
                mm = _read_json(meta)
                mm["material_file"] = str(material)
                _write_json(meta, mm)
            # 화자 구분 결과는 나중에 화자 지정(label_speakers.py)에 쓰도록 로컬에만 보관한다 (드라이브 미적재)
            for dj in work.rglob("*.diar.json"):
                keep = self.paths["output_dir"] / "diar" / (txt.name[:-4] + ".diar.json")
                keep.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(dj, keep)
                break

            # 요약은 전사와 적재 사이의 선택 단계. 실패해도 적재는 계속하고 다음 스캔에서 보충한다.
            files = [txt, meta]
            if self._summary_wanted(duration):
                md = self._summarize_into(txt, meta)
                corrected = corrected_path(txt)
                if corrected.exists():
                    files.append(corrected)
                if md:
                    files.append(md)

            try:
                published = self.publisher.publish(files)
            except publish.PublishError as e:
                # 전사 파일은 로컬에 남기고 적재만 실패 처리. 재처리 시 STT 를 다시 하지 않는다.
                return self._fail(path, sha, fields, f"적재 실패: {e}", from_queue)

            self._archive(path, source_name, sha)
            self.state.record(sha, **fields, status=DONE, error=None, drive_path=published[0])
            if len(files) > 2:
                self._publish_index()
            if not self.cfg["drive"].get("keep_local", True):
                for f in files:
                    f.unlink(missing_ok=True)
            log.info("완료: %s -> %s (%.0f초, $%.4f)", source_name, published[0], duration, est_cost)
            notify.send("전사 완료", f"{source_name} ({publish.fmt_duration(duration)})")
            return DONE

        except BudgetExceeded:
            raise
        except transcribe_mod.TranscribeError as e:
            return self._fail(path, sha, base_fields, f"전사 실패: {e}", from_queue)
        except Exception as e:  # noqa: BLE001 - 예외 타입과 메시지를 이력에 남긴다
            log.exception("처리 중 예외: %s", source_name)
            return self._fail(path, sha, base_fields, f"{type(e).__name__}: {e}", from_queue)
        finally:
            if not self.cfg["preprocess"].get("keep_work_files"):
                shutil.rmtree(work, ignore_errors=True)

    # ---- 보조 ----
    def _cost(self, duration: float) -> float:
        if self.cfg["stt"]["engine"] != "openai":
            return 0.0
        return round(duration / 60.0 * float(self.cfg["stt"]["cost_per_min_usd"]), 6)

    def _check_budget(self, est_cost: float) -> None:
        cap = float(self.cfg["budget"]["monthly_cap_usd"])
        used = self.state.month_cost()
        if used + est_cost > cap:
            raise BudgetExceeded(f"월 비용 상한 초과: 누적 ${used:.4f} + 예상 ${est_cost:.4f} > 상한 ${cap}")

    def _budget_stop(self, msg: str) -> None:
        log.error("%s. 처리를 중단합니다.", msg)
        if not self.budget_notified:
            notify.send("전사 중단: 비용 상한", msg)
            self.budget_notified = True

    def _fail(self, path: Path, sha: str, fields: dict, reason: str, from_queue: bool) -> str:
        log.error("실패: %s - %s", fields.get("source_name"), reason)
        if self.dry_run:
            return FAILED
        if not from_queue:
            self._enqueue_failed(path, fields.get("source_name") or path.name, sha)
        self.state.record(sha, **fields, status=FAILED, error=reason[:1000])
        notify.send("전사 실패", f"{fields.get('source_name')}: {reason[:150]}")
        return FAILED

    def _enqueue_failed(self, path: Path, source_name: str, sha: str) -> None:
        """원본을 실패 큐로 '복사'한다. 원본은 절대 삭제/이동하지 않는다."""
        dst_dir = self.paths["failed_dir"] / sha[:12]
        dst = dst_dir / source_name
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                shutil.copy2(path, dst)
        except OSError as e:
            log.error("실패 큐 복사 실패: %s (%s)", dst, e)

    def _drop_failed_copy(self, f: Path) -> None:
        # 실패 큐의 사본만 지운다 (원본 아님)
        f.unlink(missing_ok=True)
        try:
            f.parent.rmdir()
        except OSError:
            pass

    def _archive(self, path: Path, source_name: str, sha: str) -> None:
        archive = self.paths.get("archive_dir")
        if not archive:
            return
        dst = archive / f"{sha[:8]}_{source_name}"
        try:
            archive.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                shutil.copy2(path, dst)
        except OSError as e:
            log.warning("원본 보관 복사 실패: %s (%s)", dst, e)

    def _republish(self, sha: str, row) -> str:
        txt = Path(row["transcript_path"])
        meta = txt.with_name(txt.name[:-4] + ".meta.json")
        md = txt.with_name(txt.name[:-4] + ".summary.txt")
        cor = corrected_path(txt)
        files = [txt, meta] + ([cor] if cor.exists() else []) + ([md] if md.exists() else [])
        try:
            published = self.publisher.publish(files)
        except publish.PublishError as e:
            self.state.record(sha, status=FAILED, error=f"적재 실패: {e}")
            log.error("재적재 실패: %s - %s", row["source_name"], e)
            return FAILED
        self.state.record(sha, status=DONE, error=None, drive_path=published[0])
        if md.exists():
            self._publish_index()
        if not self.cfg["drive"].get("keep_local", True):
            for f in files:
                f.unlink(missing_ok=True)
        log.info("재적재 완료: %s", published[0])
        notify.send("전사 완료(재적재)", row["source_name"] or txt.name)
        return DONE

    # ---- 요약 ----
    SUMMARY_MAX_ATTEMPTS = 3

    def _summary_wanted(self, duration: float) -> bool:
        s = self.cfg["summary"]
        return bool(s.get("enabled")) and duration >= float(s.get("min_duration_sec") or 0)

    def _summarize_into(self, txt: Path, meta: Path) -> Path | None:
        """전사 파일로 요약을 만들어 .summary.txt 를 쓰고 meta 에 요약 필드를 기록한다.

        실패하면 None. 로그인 문제가 아니면 meta 에 시도 횟수와 사유를 남긴다.
        """
        if self.summary_auth_failed:
            return None
        m = _read_json(meta)
        rec = datetime.fromisoformat(m["recorded_at"])
        fn = self.summarizer or summarize_mod.summarize
        text = txt.read_text(encoding="utf-8")
        try:
            vocab = self._vocab_for(m)
            text = self._correct_into(txt, text, m, vocab)
            kw = {"vocab": vocab} if self.summarizer is None else {}
            s = fn(text, recorded_at=rec, duration_sec=float(m.get("duration_sec") or 0),
                   source_name=m.get("source_name") or txt.name, cfg=self.cfg, **kw)
        except summarize_mod.SummaryAuthError as e:
            self.summary_auth_failed = True
            log.error("요약 중단: %s", e)
            self._notify_summary_auth()
            return None
        except summarize_mod.SummaryError as e:
            m["summary_attempts"] = int(m.get("summary_attempts") or 0) + 1
            m["summary_error"] = str(e)[:300]
            _write_json(meta, m)
            log.warning("요약 실패 (%d/%d회): %s - %s", m["summary_attempts"], self.SUMMARY_MAX_ATTEMPTS,
                        m.get("source_name"), e)
            return None

        md = meta.with_name(meta.name[:-len(".meta.json")] + ".summary.txt")
        md.write_text(summarize_mod.render_md(s, recorded_at=rec, duration_sec=float(m.get("duration_sec") or 0),
                                              source_name=m.get("source_name") or "", transcript_file=txt.name),
                      encoding="utf-8")
        m.pop("summary_attempts", None)
        m.pop("summary_error", None)
        if s.get("speakers"):
            m["speakers"] = s["speakers"]
        m.update(title=s["title"], one_line=s["one_line"], action_items=s["action_items"],
                 summary_file=md.name, summary_model=str(self.cfg["summary"].get("model") or ""),
                 summarized_at=datetime.now().replace(microsecond=0).isoformat())
        _write_json(meta, m)
        log.info("요약 완료: %s -> %s", m.get("source_name"), s["title"])
        return md

    def _vocab_for(self, m: dict) -> dict:
        """meta 에 연결된 회의자료가 있으면 자료 용어를 더한 단어장 (캐시 사용)."""
        mf = m.get("material_file")
        if mf and Path(mf).exists() and self.summarizer is None:
            try:
                return material_vocab(Path(mf), self.vocab, self.cfg)
            except Exception as e:  # noqa: BLE001
                log.warning("회의자료 단어장 실패: %s (%s)", mf, e)
        return self.vocab

    def _correct_into(self, txt: Path, text: str, m: dict, vocab: dict | None = None) -> str:
        """요약 전 교정. 원본 .txt 는 그대로 두고 .corrected.txt 를 따로 쓴다. 교정된 본문을 돌려준다.

        교정이 실패해도(로그인 문제 제외) 요약은 원본으로 계속한다.
        """
        if not self.cfg["summary"].get("correct", True) or self.summarizer is not None:
            return text
        out = corrected_path(txt)
        try:
            fixed, changes = summarize_mod.correct(text, vocab=vocab or self.vocab, cfg=self.cfg)
        except summarize_mod.SummaryAuthError:
            raise
        except summarize_mod.SummaryError as e:
            log.warning("교정 실패, 원본으로 요약: %s - %s", m.get("source_name"), e)
            return text
        out.write_text(fixed, encoding="utf-8")
        m.update(corrected_file=out.name, corrections=len(changes))
        log.info("교정 %d줄: %s", len(changes), m.get("source_name"))
        return fixed

    def summarize_pending(self, limit: int = 5) -> int:
        """드라이브 폴더에서 요약이 빠진 전사(로그인 만료, 일시 오류, 기능 도입 전 파일)를 찾아 보충한다.

        한 번에 limit 건까지만 처리해 구독 사용량이 한꺼번에 몰리지 않게 한다.
        """
        scfg = self.cfg["summary"]
        target = self.cfg["drive"]["target_dir"]
        if not scfg.get("enabled") or not target or not target.is_dir():
            return 0
        out_dir = self.paths["output_dir"]
        keep_local = self.cfg["drive"].get("keep_local", True)
        done = 0
        for meta_d in sorted(target.glob("*.meta.json")):
            if self.summary_auth_failed or done >= limit:
                break
            m = _read_json(meta_d)
            if (not m or m.get("summary_file") or not m.get("transcript_file") or not m.get("recorded_at")
                    or int(m.get("summary_attempts") or 0) >= self.SUMMARY_MAX_ATTEMPTS
                    or not self._summary_wanted(float(m.get("duration_sec") or 0))):
                continue
            txt_d = target / m["transcript_file"]
            if not txt_d.exists():
                continue
            # 드라이브 사본을 로컬로 가져와 작업한 뒤 publisher 로 다시 적재한다
            out_dir.mkdir(parents=True, exist_ok=True)
            meta_l, txt_l = out_dir / meta_d.name, out_dir / txt_d.name
            shutil.copyfile(meta_d, meta_l)
            if not txt_l.exists():
                shutil.copyfile(txt_d, txt_l)
            before = meta_l.read_bytes()
            md = self._summarize_into(txt_l, meta_l)
            cor = corrected_path(txt_l)
            files = ([md] if md else []) + ([cor] if md and cor.exists() else []) \
                + ([meta_l] if meta_l.read_bytes() != before else [])
            try:
                if files:
                    self.publisher.publish(files)
            except publish.PublishError as e:
                log.warning("요약 적재 실패: %s (%s)", meta_d.name, e)
                continue
            if not keep_local:
                for f in (meta_l, txt_l, md, cor):
                    if f:
                        f.unlink(missing_ok=True)
            if md:
                done += 1
        if done:
            log.info("요약 보충 %d건", done)
            self._publish_index()
        return done

    def _publish_index(self) -> None:
        """드라이브 폴더의 meta 전체로 회의 목록(INDEX.txt)을 다시 만들어 적재한다."""
        target = self.cfg["drive"]["target_dir"]
        name = str(self.cfg["summary"].get("index_file") or "INDEX.txt")
        try:
            metas = [m for m in (_read_json(p) for p in target.glob("*.meta.json")) if m]
            local = self.paths["output_dir"] / name
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_text(summarize_mod.render_index(metas), encoding="utf-8")
            self.publisher.publish([local])
            if not self.cfg["drive"].get("keep_local", True):
                local.unlink(missing_ok=True)
        except (OSError, publish.PublishError) as e:
            log.warning("회의 목록(%s) 갱신 실패: %s", name, e)

    def _notify_summary_auth(self) -> None:
        # 15분마다 스캔하므로 알림은 하루 한 번만
        marker = self.paths["work_dir"] / "summary_auth_notified"
        today = datetime.now().strftime("%Y-%m-%d")
        try:
            if marker.exists() and marker.read_text().strip() == today:
                return
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(today)
        except OSError:
            pass
        notify.send("회의록 요약 중단: 로그인 필요",
                    "터미널에서 ~/.local/bin/claude 를 실행해 다시 로그인하세요. 전사는 계속됩니다.")


def corrected_path(txt: Path) -> Path:
    """전사 원문 x.txt 의 교정본 경로 x.corrected.txt"""
    return txt.with_name(txt.name[:-4] + ".corrected.txt")


def _read_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _parse_dt(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


# ---------------------------------------------------------------- CLI

def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(log_dir / "pipeline.log", maxBytes=5 * 1024 * 1024,
                                              backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    handlers: list[logging.Handler] = [fh]
    if sys.stderr.isatty():  # launchd 실행 시에는 파일 로그만 (launchd.err.log 중복 방지)
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        handlers.append(sh)
    root = logging.getLogger()
    for h in root.handlers:
        h.close()
    root.handlers[:] = handlers
    root.setLevel(logging.INFO)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def print_status(state: State) -> None:
    rows = state.recent(20)
    print(f"{'갱신시각':19}  {'상태':7}  {'길이':>6}  {'비용$':>7}  원본 / 오류")
    for r in rows:
        dur = f"{(r['duration_sec'] or 0) // 60}m" if r["duration_sec"] is not None else "-"
        cost = f"{r['cost_usd']:.4f}" if r["cost_usd"] is not None else "-"
        line = f"{r['updated_at'] or '':19}  {r['status'] or '':7}  {dur:>6}  {cost:>7}  {r['source_name'] or ''}"
        if r["error"]:
            line += f"  ! {r['error'][:80]}"
        print(line)
    print()
    print(f"이번 달 비용: ${state.month_cost():.4f}   누적 비용: ${state.total_cost():.4f}")
    print("상태별 건수: " + ", ".join(f"{k}={v}" for k, v in sorted(state.counts().items())))


def dry_run_checks(cfg: dict) -> None:
    """API 호출 없이 경로와 설정을 점검해 출력한다."""
    p = cfg["paths"]
    print(f"설정 파일: {cfg['_config_path']}")
    for d in p["watch_dirs"]:
        ok = d.is_dir() and os.access(d, os.R_OK)
        print(f"  감시 폴더 {'OK ' if ok else 'NG '} {d}")
    t = cfg["drive"]["target_dir"]
    print(f"  드라이브   {'OK ' if t.is_dir() else 'NG '} {t}")
    for tool in ("ffmpeg", "ffprobe"):
        print(f"  {tool:9} {'OK ' if shutil.which(tool) else 'NG '} {shutil.which(tool) or '(PATH 에 없음)'}")
    if cfg["stt"]["engine"] == "openai":
        has = config_mod.get_openai_key(cfg) is not None
        print(f"  API 키     {'OK ' if has else 'NG '} (값은 출력하지 않음)")
    else:
        for k in ("binary", "model_file"):
            v = cfg["stt"]["local"][k]
            print(f"  local.{k:10} {'OK ' if v and Path(v).exists() else 'NG '} {v}")
    print()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pipeline.py", description="녹음 자동 전사 및 드라이브 적재")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--scan", action="store_true", help="감시 폴더 전체 스캔 (launchd 진입점)")
    g.add_argument("--file", type=Path, help="단건 강제 처리. 중복 검사 무시")
    g.add_argument("--retry-failed", action="store_true", help="실패 큐 전체 재투입")
    g.add_argument("--status", action="store_true", help="최근 20건 이력과 누적 비용")
    g.add_argument("--summarize-pending", action="store_true",
                   help="드라이브 폴더에서 요약이 빠진 전사를 찾아 요약 (로그인 만료 후 복구용)")
    g.add_argument("--mark-existing", action="store_true",
                   help="현재 감시 폴더의 기존 녹음을 skipped 로 기록 (최초 도입 시 백로그 전사 방지)")
    ap.add_argument("--dry-run", action="store_true", help="STT 와 드라이브 복사 없이 전처리까지만 수행")
    ap.add_argument("--config", type=Path, default=None, help="설정 파일 (기본: 프로젝트 루트 config.yaml)")
    args = ap.parse_args(argv)

    try:
        cfg = config_mod.load(args.config)
    except config_mod.ConfigError as e:
        print(f"[설정 오류] {e}", file=sys.stderr)
        return 2

    setup_logging(cfg["paths"]["log_dir"])
    notify.configure(cfg)

    if args.status:
        st = State(cfg["paths"]["state_db"])
        print_status(st)
        st.close()
        return 0

    if args.dry_run:
        dry_run_checks(cfg)

    lock = Lock(cfg["paths"]["work_dir"] / "pipeline.lock", int(cfg["lock_timeout_sec"]))
    if not lock.acquire():
        log.info("다른 인스턴스가 실행 중입니다. 종료합니다.")
        return 0
    pipe = None
    try:
        pipe = Pipeline(cfg, dry_run=args.dry_run)
        if args.file:
            if not args.file.exists():
                log.error("파일이 없습니다: %s", args.file)
                return 1
            try:
                code = pipe.process_file(args.file.resolve(), force=True)
            except BudgetExceeded as e:
                pipe._budget_stop(str(e))
                return 1
            return 0 if code in (DONE, SKIPPED, DRY) else 1
        if args.retry_failed:
            s = pipe.retry_failed()
            return 1 if s.get(FAILED) else 0
        if args.summarize_pending:
            n = pipe.summarize_pending(limit=100)
            print(f"요약 보충 {n}건")
            return 1 if pipe.summary_auth_failed else 0
        if args.mark_existing:
            try:
                pipe.mark_existing()
            except PermissionError as e:
                log.error("감시 폴더 접근 거부: %s. %s (터미널 앱에도 권한 필요)", e.filename, watcher.FDA_HINT)
                return 1
            return 0
        if args.dry_run:
            files = watcher.scan(cfg["paths"]["watch_dirs"])
            print(f"후보 파일 {len(files)}개")
            for f in files:
                sha = watcher.file_hash(f, pipe.state)
                print(f"  [{pipe.state.status_of(sha) or 'new'}] {f}")
        s = pipe.scan()
        return 0
    finally:
        if pipe:
            pipe.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
