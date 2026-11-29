"""STT 어댑터. engine: openai | local. 인터페이스는 transcribe(chunks, segment_sec, cfg) 하나."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

import config as config_mod

log = logging.getLogger("transcribe")

OPENAI_URL = "https://api.openai.com/v1/audio/transcriptions"


@dataclass
class TranscriptResult:
    text: str
    segments: list[tuple[float, str]] = field(default_factory=list)  # (시작초, 텍스트)


class TranscribeError(Exception):
    """재시도하지 않는 오류 (4xx, 설정 오류 등)."""


class RetryableError(Exception):
    """백오프 재시도 대상 (5xx, 429, 타임아웃, 네트워크)."""


def transcribe(chunks: list[Path], segment_sec: int, cfg: dict) -> TranscriptResult:
    engine = cfg["stt"]["engine"]
    if engine == "openai":
        return _transcribe_openai(chunks, segment_sec, cfg)
    if engine == "local":
        return _transcribe_local(chunks, segment_sec, cfg)
    raise TranscribeError(f"알 수 없는 STT 엔진: {engine}")


def with_retry(fn, backoff: list[float], what: str, sleep=None):
    """RetryableError 는 backoff 간격으로 재시도, 그 외 예외는 즉시 전파."""
    sleep = sleep or time.sleep
    attempts = len(backoff) + 1
    for i in range(attempts):
        try:
            return fn()
        except RetryableError as e:
            if i == attempts - 1:
                raise TranscribeError(f"{what}: {attempts}회 시도 모두 실패 - {e}") from e
            wait = backoff[i]
            log.warning("%s 실패 (%s). %s초 후 재시도 %d/%d", what, e, wait, i + 1, len(backoff))
            sleep(wait)


def _merge(parts: list[TranscriptResult], segment_sec: int) -> TranscriptResult:
    texts, segs = [], []
    for i, part in enumerate(parts):
        offset = i * segment_sec
        if part.text.strip():
            texts.append(part.text.strip())
        segs.extend((start + offset, t) for start, t in part.segments)
    return TranscriptResult(text="\n".join(texts), segments=segs)


# ---------------------------------------------------------------- openai

def _transcribe_openai(chunks: list[Path], segment_sec: int, cfg: dict) -> TranscriptResult:
    key = config_mod.get_openai_key(cfg)
    if not key:
        raise TranscribeError("OpenAI API 키를 찾을 수 없습니다 (키체인 또는 환경변수 확인)")
    backoff = [float(x) for x in cfg["retry"]["backoff_sec"]]
    parts = []
    for idx, chunk in enumerate(chunks, 1):
        what = f"OpenAI 전사 {idx}/{len(chunks)} ({chunk.name})"
        parts.append(with_retry(lambda c=chunk: _openai_call(c, key, cfg["stt"]), backoff, what))
        log.info("%s 완료", what)
    return _merge(parts, segment_sec)


def _openai_call(chunk: Path, key: str, stt: dict) -> TranscriptResult:
    model = stt["model"]
    verbose = model == "whisper-1"
    data: list[tuple[str, str]] = [("model", model)]
    if verbose:
        data += [("response_format", "verbose_json"), ("timestamp_granularities[]", "segment")]
    else:
        data.append(("response_format", "json"))
    if stt.get("language"):
        data.append(("language", str(stt["language"])))
    if stt.get("prompt"):
        data.append(("prompt", str(stt["prompt"])))

    try:
        with open(chunk, "rb") as f:
            resp = requests.post(
                OPENAI_URL,
                headers={"Authorization": f"Bearer {key}"},
                data=data,
                files={"file": (chunk.name, f, "audio/mpeg")},
                timeout=float(stt.get("timeout_sec", 600)),
            )
    except (requests.Timeout, requests.ConnectionError) as e:
        raise RetryableError(f"네트워크/타임아웃: {type(e).__name__}") from e
    except requests.RequestException as e:
        raise RetryableError(f"요청 오류: {type(e).__name__}") from e

    code = resp.status_code
    if code == 429 or code >= 500:
        raise RetryableError(f"HTTP {code}: {_err_msg(resp)}")
    if code >= 400:
        raise TranscribeError(f"HTTP {code}: {_err_msg(resp)}")

    try:
        body = resp.json()
    except ValueError as e:
        raise RetryableError("응답 JSON 파싱 실패") from e

    text = (body.get("text") or "").strip()
    segments = []
    if verbose:
        for s in body.get("segments") or []:
            t = (s.get("text") or "").strip()
            if t:
                segments.append((float(s.get("start", 0.0)), t))
    return TranscriptResult(text=text, segments=segments)


def _err_msg(resp) -> str:
    """오류 본문에서 메시지만 추출. 요청 헤더(키)는 절대 포함하지 않는다."""
    try:
        return str(resp.json().get("error", {}).get("message", ""))[:300]
    except Exception:
        return (resp.text or "")[:300]


# ---------------------------------------------------------------- local (whisper.cpp)

def _transcribe_local(chunks: list[Path], segment_sec: int, cfg: dict) -> TranscriptResult:
    local = cfg["stt"]["local"]
    binary, model_file = local["binary"], local["model_file"]
    if not binary or not Path(binary).exists():
        raise TranscribeError(f"whisper.cpp 실행 파일이 없습니다: {binary}")
    if not model_file or not Path(model_file).exists():
        raise TranscribeError(f"whisper.cpp 모델 파일이 없습니다: {model_file}")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TranscribeError("ffmpeg 를 찾을 수 없습니다")

    parts = []
    for chunk in chunks:
        # whisper.cpp 는 16kHz PCM wav 입력이 가장 확실하다. 전처리가 이미 wav 로 만들었으면 그대로 쓴다
        wav = chunk.with_suffix(".wav")
        if chunk.suffix.lower() != ".wav":
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(chunk),
                 "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if proc.returncode != 0:
                raise TranscribeError(f"wav 변환 실패: {proc.stderr.strip()[-300:]}")

        out_base = chunk.with_suffix("")
        vad_args = _vad_args(local)
        lang = str(cfg["stt"].get("language") or "auto")
        prompt = str(cfg["stt"].get("prompt") or "").strip()
        prompt_langs = [str(x) for x in (local.get("prompt_languages") or ["ko"])]
        if prompt and lang == "auto":
            # 단어장 프롬프트는 한국어 녹음에만 쓴다. 먼저 언어만 감지하고, 감지 결과로 언어를 고정한다.
            detected = _detect_language(binary, model_file, wav, local, vad_args)
            if detected:
                lang = detected
        use_prompt = bool(prompt) and lang in prompt_langs
        # 무음 구간 환각 완화: 비발화 토큰 억제, 앞 구간 문맥(롤링 컨텍스트)을 넘기지 않아 같은 문구 반복을 막음.
        # -mc 0 이면 whisper.cpp 가 --prompt 까지 버린다(v1.9.4 소스 확인). 프롬프트를 쓸 때는
        # --carry-initial-prompt 로 매 구간 프롬프트를 앞에 붙이고, -mc 를 프롬프트 토큰수+1 로 맞춰
        # 롤링 컨텍스트 몫이 0 이 되게 한다.
        mc = 0
        if use_prompt:
            n_tok = _prompt_token_count(binary, model_file, prompt, cfg)
            mc = (n_tok + 1) if n_tok else 224
        cmd = [str(binary), "-m", str(model_file), "-f", str(wav),
               "-l", lang,
               "-t", str(local.get("threads") or 4),
               "-oj", "-of", str(out_base), "-np",
               "-sns", "-mc", str(mc)]
        dcfg = cfg.get("diarization") or {}
        if dcfg.get("enabled") and int(dcfg.get("max_len") or 0) > 0:
            # 화자 배정 단위를 짧게: 구간을 N자 이내로, 단어 경계에서 자른다 (디코딩 결과는 같고 줄만 나뉨)
            cmd += ["-ml", str(int(dcfg["max_len"])), "-sow"]
        # 같은 문구 무한 반복(디코더 루프)을 실패로 보고 온도를 올려 다시 디코딩하게 하는 임계값.
        # 2026-10-08 A/B(10분 발췌): 기본값 대비 반복·환각 비율 39% -> 22%
        if local.get("entropy_thold") is not None:
            cmd += ["-et", str(local["entropy_thold"])]
        if local.get("logprob_thold") is not None:
            cmd += ["-lpt", str(local["logprob_thold"])]
        if use_prompt:
            cmd += ["--prompt", prompt, "--carry-initial-prompt"]
            log.info("단어장 프롬프트 적용 (언어 %s, -mc %d)", lang, mc)
        elif prompt:
            log.info("단어장 프롬프트 미적용 (감지 언어 %s)", lang)
        cmd += vad_args
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=int(cfg["stt"].get("timeout_sec", 600)) * 6)
        except subprocess.TimeoutExpired as e:
            raise TranscribeError("whisper.cpp 시간 초과") from e
        if proc.returncode != 0:
            raise TranscribeError(f"whisper.cpp 실패 (코드 {proc.returncode}): {proc.stderr.strip()[-300:]}")

        json_path = Path(str(out_base) + ".json")
        if not json_path.exists():
            raise TranscribeError(f"whisper.cpp 출력 JSON 이 없습니다: {json_path}")
        body = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
        raw = []
        for s in body.get("transcription") or []:
            t = (s.get("text") or "").strip()
            if t:
                off = s.get("offsets") or {}
                st = float(off.get("from", 0)) / 1000.0
                raw.append((st, max(st, float(off.get("to", off.get("from", 0))) / 1000.0), t))
        names = diarize_labels(wav, raw, cfg)
        segments = [(st, f"[{names[i]}] {t}" if names and names[i] else t) for i, (st, _, t) in enumerate(raw)]
        parts.append(TranscriptResult(text=" ".join(t for _, t in segments), segments=segments))
    return _merge(parts, segment_sec)


def _vad_args(local: dict) -> list[str]:
    vad = local.get("vad_model")
    if vad and Path(vad).exists():
        # 발화 구간만 잘라 전사한다. 한 구간 안에서 한/영이 바뀔 때 한쪽 언어가 통째로 빠지는 것을 막고
        # 무음 구간 환각도 줄인다. 타임스탬프는 원본 기준으로 유지된다.
        return ["--vad", "-vm", str(vad),
                "-vt", str(local.get("vad_threshold", 0.35)),
                "-vp", str(local.get("vad_speech_pad_ms", 300)),
                "-vsd", str(local.get("vad_min_silence_ms", 500))]
    if vad:
        log.warning("VAD 모델 파일이 없어 VAD 없이 전사합니다: %s", vad)
    return []


_LANG_RE = re.compile(r"auto-detected language:\s*([a-z]{2,3})")


def _detect_language(binary, model_file, wav: Path, local: dict, vad_args: list[str]) -> str | None:
    """whisper-cli -dl 로 언어만 감지한다 (앞 30초 발화 기준, 본 전사의 auto 감지와 같은 방식)."""
    cmd = [str(binary), "-m", str(model_file), "-f", str(wav), "-l", "auto", "-dl",
           "-t", str(local.get("threads") or 4)] + vad_args
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    except subprocess.TimeoutExpired:
        log.warning("언어 감지 시간 초과. auto 로 전사합니다")
        return None
    m = _LANG_RE.search((proc.stderr or "") + (proc.stdout or ""))
    if not m:
        log.warning("언어 감지 실패. auto 로 전사합니다")
        return None
    log.info("감지 언어: %s", m.group(1))
    return m.group(1)


_TOO_LONG_RE = re.compile(r"initial prompt is too long \((\d+) tokens\)")


def _prompt_token_count(binary, model_file, prompt: str, cfg: dict) -> int | None:
    """프롬프트 토큰 수. whisper.cpp 에 토크나이저 단독 실행이 없어, 1초 무음에 -mc 2 로 돌려
    '너무 길다' 경고에 찍히는 토큰 수를 읽는다. 프롬프트 내용별로 work 폴더에 캐시한다."""
    work = Path(str(cfg["paths"]["work_dir"]))
    cache = work / "prompt_tokens.json"
    key = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if isinstance(data.get(key), int):
        return data[key]
    ffmpeg = shutil.which("ffmpeg")
    work.mkdir(parents=True, exist_ok=True)
    sil = work / "prompt_probe.wav"
    try:
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "anullsrc=r=16000:cl=mono", "-t", "1", "-c:a", "pcm_s16le", str(sil)],
                       capture_output=True, timeout=60, check=True)
        proc = subprocess.run([str(binary), "-m", str(model_file), "-f", str(sil), "-l", "ko", "-mc", "2",
                               "--carry-initial-prompt", "--prompt", prompt],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    except (subprocess.SubprocessError, OSError, TypeError) as e:
        log.warning("프롬프트 토큰 수 측정 실패 (%s). -mc 224 로 전사합니다", e)
        return None
    finally:
        sil.unlink(missing_ok=True)
    m = _TOO_LONG_RE.search((proc.stderr or "") + (proc.stdout or ""))
    if not m:
        log.warning("프롬프트 토큰 수를 읽지 못했습니다. -mc 224 로 전사합니다")
        return None
    n = int(m.group(1))
    data[key] = n
    try:
        cache.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass
    return n


# ---------------------------------------------------------------- 화자 구분 (pyannote, 별도 venv)

def _hf_token(dcfg: dict) -> str | None:
    svc = dcfg.get("hf_keychain_service")
    if svc:
        try:
            proc = subprocess.run(["security", "find-generic-password", "-s", str(svc), "-w"],
                                  capture_output=True, text=True, timeout=10)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return os.environ.get("HF_TOKEN")


def enrolled_voices(dcfg: dict, base: Path) -> dict[str, Path]:
    """등록 목소리. voices_dir 아래 사람 이름 폴더(안에 *.wav 여러 개)와 config 의 enroll 항목을 합친다."""
    out: dict[str, Path] = {}
    vdir = config_mod.expand_path(dcfg.get("voices_dir") or "voices", base)
    if vdir and vdir.is_dir():
        for d in sorted(vdir.iterdir()):
            if d.is_dir() and any(d.glob("*.wav")):
                out[d.name] = d
    for name, path in (dcfg.get("enroll") or {}).items():
        ep = config_mod.expand_path(path, base)
        if ep and ep.exists() and name not in out:
            out[name] = ep
    return out


def diarize_labels(wav: Path, raw: list[tuple[float, float, str]], cfg: dict) -> list[str] | None:
    """whisper 구간마다 화자 이름(등록된 목소리) 또는 '화자N' 을 돌려준다. 꺼져 있거나 실패하면 None.

    실패해도 전사는 화자 표시 없이 계속한다.
    """
    dcfg = cfg.get("diarization") or {}
    if not dcfg.get("enabled") or not raw:
        return None
    base = (Path(cfg["_config_path"]).parent if cfg.get("_config_path")
            else Path(__file__).resolve().parents[1])
    py = config_mod.expand_path(dcfg.get("python") or ".venv-diar/bin/python", base)
    worker = config_mod.expand_path(dcfg.get("worker") or "diarize_worker.py", base)
    if not py or not py.exists() or not worker or not worker.exists():
        log.warning("화자 구분 환경이 없습니다: %s / %s", py, worker)
        return None
    out = wav.with_suffix(".diar.json")
    cmd = [str(py), str(worker), str(wav), str(out)]
    if dcfg.get("min_speakers"):
        cmd += ["--min", str(int(dcfg["min_speakers"]))]
    if dcfg.get("max_speakers"):
        cmd += ["--max", str(int(dcfg["max_speakers"]))]
    for name, ep in enrolled_voices(dcfg, base).items():
        cmd += ["--enroll", f"{name}={ep}"]
    env = dict(os.environ)
    tok = _hf_token(dcfg)
    if tok:
        env["HF_TOKEN"] = tok
    env.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
                              timeout=int(dcfg.get("timeout_sec") or 1800))
    except subprocess.TimeoutExpired:
        log.warning("화자 구분 시간 초과. 화자 표시 없이 진행")
        return None
    if proc.returncode != 0 or not out.exists():
        log.warning("화자 구분 실패 (코드 %s): %s", proc.returncode, (proc.stderr or "").strip()[-400:])
        return None
    data = json.loads(out.read_text(encoding="utf-8"))
    turns = data.get("turns") or []
    if not turns:
        return None

    # 구간별 최대 겹침 화자. 겹침이 없으면 1초 이내 가장 가까운 발화 턴
    labels = []
    for st, en, _ in raw:
        best, best_ov = None, 0.0
        for tr in turns:
            ov = min(en, tr["end"]) - max(st, tr["start"])
            if ov > best_ov:
                best, best_ov = tr["speaker"], ov
        if best is None:
            mid = (st + en) / 2
            near = min(turns, key=lambda tr: min(abs(mid - tr["start"]), abs(mid - tr["end"])))
            if min(abs(mid - near["start"]), abs(mid - near["end"])) <= 1.0:
                best = near["speaker"]
        labels.append(best)

    # 등록 목소리와 유사도가 임계값 이상인 화자에 이름. pyannote 가 같은 사람을 거리·환경에 따라
    # 두 화자로 나누는 경우가 있어(실측 2026-11-16) 임계값을 넘으면 여러 라벨에 같은 이름을 준다.
    # 1·2위 이름의 유사도 차이가 margin 미만이면 누구인지 단정하지 않고 화자N 으로 둔다.
    thr = float(dcfg.get("match_threshold") or 0.5)
    margin = float(dcfg.get("match_margin") if dcfg.get("match_margin") is not None else 0.05)
    spk = data.get("speakers") or {}
    named: dict[str, str] = {}
    for lab, v in spk.items():
        ranked = sorted((v.get("match") or {}).items(), key=lambda kv: -kv[1])
        if ranked and ranked[0][1] >= thr and (len(ranked) == 1 or ranked[0][1] - ranked[1][1] >= margin):
            named[lab] = ranked[0][0]
    order: dict[str, str] = {}
    n = 0
    for lab in labels:
        if lab and lab not in named and lab not in order:
            n += 1
            order[lab] = f"화자{n}"
    log.info("화자 구분 %.0f초 (%s): %d명, 이름 매칭 %s", time.time() - t0, data.get("device"),
             len({l for l in labels if l}), {named[k]: spk.get(k, {}).get("match") for k in named} or "없음")
    return [(named.get(l) or order.get(l)) if l else None for l in labels]
