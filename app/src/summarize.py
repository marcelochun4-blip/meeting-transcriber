"""회의록 요약. Claude Code 를 헤드리스(claude -p)로 실행해 구조화된 요약을 받는다.

API 키가 아니라 claude 에 로그인된 구독 계정으로 실행하므로 별도 API 과금이 없다.
전사와 적재 사이에 끼는 선택 단계다. 실패해도 전사 파일 적재는 막지 않는다.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

log = logging.getLogger("summarize")

WEEKDAYS = "월화수목금토일"

SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "회의 제목. 40자 이내"},
        "one_line": {"type": "string", "description": "회의 전체를 한 문장으로"},
        "summary": {"type": "array", "items": {"type": "string"}, "description": "핵심 요약 3~5개"},
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "points": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["topic", "points"],
            },
        },
        "decisions": {"type": "array", "items": {"type": "string"}},
        "speakers": {
            "type": "array",
            "description": "전사문의 화자 표시별 실제 인물. 화자 표시가 없으면 빈 배열",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "전사문의 화자 표시 그대로 (예: 화자1, 홍길동)"},
                    "name": {"type": "string", "description": "확인된 이름. 모르면 빈 문자열"},
                    "basis": {"type": "string", "description": "판단 근거 한 줄 (호칭, 자기소개, 목소리 등록 등)"},
                },
                "required": ["label", "name", "basis"],
            },
        },
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "owner": {"type": "string", "description": "담당자 이름. 이름을 모르면 화자 표시(예: 화자2), 그것도 모르면 빈 문자열"},
                    "due": {"type": "string", "description": "YYYY-MM-DD. 모르면 빈 문자열"},
                },
                "required": ["task", "owner", "due"],
            },
        },
    },
    "required": ["title", "one_line", "summary", "topics", "decisions", "action_items"],
}

SYSTEM_PROMPT = """너는 한국어 회의록 정리 담당이다. 음성 전사문을 읽고 회의 내용을 정리한다.
- 전사문에 있는 내용만 쓴다. 추측하거나 지어내지 않는다. 해당 내용이 없으면 빈 배열로 둔다.
- 전사문은 음성 인식 결과라 오인식이 섞여 있다. 문맥상 명백한 오인식은 바로잡아 쓴다.
- 화자 표시가 없으면 담당자는 이름이 명시된 경우에만 적는다.
- '다음 주 화요일' 같은 상대 날짜는 녹음 일시를 기준으로 YYYY-MM-DD 로 바꾼다.
  녹음 시각이 00~04시면 말하는 사람의 '오늘·내일'은 아직 전날 기준이다 (예: 11/13 00:19 녹음의 '내일 아침' = 11/13).
- 할 일(action_items)은 빠짐없이 뽑는다. 대상:
  1) 누군가에게 요청·지시된 업무. 기한이나 전달 대상(누구에게)이 언급되면 반드시 넣고, 전달 대상은 task 에 적는다
  2) '하겠다/해봐야겠다/검토해야겠다/보여줘야겠다' 처럼 본인이나 상대가 하기로 한 일
  3) 가동·시작 일정이 정해진 일
- 회의가 아닌 짧은 메모나 혼잣말이면 그에 맞게 간단히 정리한다.
- 문장은 간결한 개조식으로 쓴다."""


SPEAKER_RULES = """화자 표시 규칙.
- 각 줄의 [화자N] 또는 [이름] 은 음성으로 자동 추정한 화자다. 이름 표시는 등록된 목소리와 일치한 경우다.
- 자동 추정이라 짧은 맞장구나 말이 겹치는 구간은 틀릴 수 있다. 내용 흐름과 어긋나면 흐름을 따른다.
- 녹음자는 대개 녹음한 본인이다. [화자N] 의 실제 이름은 호칭(예: '민수야' 라고 부르면 듣는 쪽이 민수),
  자기소개, 직함, 대화 맥락으로 확인될 때만 speakers 에 적는다. 확인이 안 되면 name 은 빈 문자열.
- 할 일 owner: '제가 하겠다/해볼게' 류 발화의 화자, 또는 지시를 받은 사람. 이름을 모르면 화자 표시를 그대로 쓴다.
- 요약 본문에서는 화자 표시 대신 확인된 이름을 쓴다."""


class SummaryError(Exception):
    """요약 실패. 다음 스캔에서 다시 시도한다."""


class SummaryAuthError(SummaryError):
    """claude 로그인 만료 등 인증 문제. 사용자가 다시 로그인해야 한다."""


_AUTH_HINTS = ("authenticate", "login", "oauth", "log in", "credentials", "unauthorized")


CORRECT_SCHEMA = {
    "type": "object",
    "properties": {
        "fixes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer", "description": "입력의 줄 번호"},
                    "text": {"type": "string", "description": "그 줄 전체를 교정한 문장 (줄 번호·타임스탬프 제외)"},
                },
                "required": ["line", "text"],
            },
        },
    },
    "required": ["fixes"],
}

CORRECT_PROMPT = """너는 한국어 음성 전사문의 오인식 교정 담당이다. 입력은 '줄번호<TAB>문장' 형식이다.
- 아래 단어장과 문맥에 비추어 명백한 음성 인식 오류만 고친다. 고유명사 표기는 단어장을 따른다.
- 동음이의어는 문맥으로 판단한다. 확신이 없으면 고치지 않는다.
- 말투, 어순, 구어체, 반복, 군더더기, 맞춤법 스타일은 손대지 않는다. 요약하거나 문장을 다듬지 않는다.
- 줄을 합치거나 나누지 않는다. 고친 줄만 fixes 에 넣고, text 에는 그 줄 전체를 넣는다.
- 숫자·금액은 말한 그대로 둔다. 회의자료의 수치와 소리가 비슷하고 명백히 잘못 들린 경우만 고친다.
- 회의자료가 주어지면 자료의 표기를 기준으로 삼되, 자료에만 있고 말하지 않은 내용은 넣지 않는다.
- 고칠 것이 없으면 빈 배열을 돌려준다."""


TERMS_SCHEMA = {
    "type": "object",
    "properties": {"terms": {"type": "array", "items": {"type": "string"}}},
    "required": ["terms"],
}

TERMS_PROMPT = """너는 회의자료에서 음성 인식이 틀리기 쉬운 고유명사·전문용어를 뽑는 담당이다.
- 뽑을 것: 프로젝트명(예: 154kV 화원-안좌 PJT), 발주처·고객사·경쟁사·협력사, 국가·지명, 제품·규격(전압, 도체, 단면적),
  사내 조직·직책명, 영문 약어(PQ, EPCI, TSO 등), 법·제도명.
- 뽑지 말 것: 일반 단어, 문장, 단순 숫자.
- 자료에 적힌 표기 그대로 쓴다. 중복 없이, 많아도 150개 이내."""


def extract_terms(material: str, cfg: dict, run=subprocess.run, chunk_chars: int = 60000) -> list[str]:
    """회의자료 본문에서 용어 목록을 뽑는다 (긴 자료는 나눠서). 실패한 조각은 건너뛴다."""
    seen: dict[str, None] = {}
    text = re.sub(r"[ \t]{2,}", " ", material)
    for i in range(0, len(text), chunk_chars):
        try:
            data = _run_claude("다음 회의자료에서 용어를 뽑아라.\n\n" + text[i:i + chunk_chars],
                               TERMS_SCHEMA, TERMS_PROMPT, cfg, run)
        except SummaryAuthError:
            raise
        except SummaryError as e:
            log.warning("자료 용어 추출 실패 (%d~): %s", i, e)
            continue
        for t in data.get("terms") or []:
            t = str(t).strip()
            if 1 < len(t) <= 40:
                seen.setdefault(t, None)
    return list(seen)


RANK_SCHEMA = {
    "type": "object",
    "properties": {"terms": {"type": "array", "items": {"type": "string"}}},
    "required": ["terms"],
}


def rank_terms(terms: list[str], cfg: dict, n: int = 40, material: str = "", run=subprocess.run) -> list[str]:
    """음성 인식 프롬프트용 핵심 용어 n개. 회의에서 말로 나올 가능성이 높고 잘못 들리기 쉬운 순서.

    자료 안에서 많이 나온 용어일수록, 안건표(첫 장)에 있는 프로젝트·고객일수록 실제로 말할 가능성이 높아
    등장 횟수와 안건표를 함께 준다. 실패하면 등장 횟수 순.
    """
    counted = sorted(((material.count(t) if material else 0, t) for t in terms), key=lambda x: -x[0])
    by_count = [t for _, t in counted]
    try:
        listing = "\n".join(f"{t} ({c}회)" for c, t in counted)
        data = _run_claude(
            f"회의자료 안건표:\n{material[:2500]}\n\n자료 용어와 자료 내 등장 횟수:\n{listing}\n\n"
            f"이 회의에서 실제로 소리 내어 말할 가능성이 높고 음성 인식이 틀리기 쉬운 고유명사 {n}개를 골라라.\n"
            "- 우선: 안건표의 보고 대상 프로젝트명·현장명·발주처(예: 화원-안좌, Terafab), 자료에서 여러 번 나오는 고객·국가·지명\n"
            "- 그 다음: 자주 나오는 경쟁사·협력사\n"
            "- 빼기: 한 번만 나오는 참고 회사명, 직책명, 일반 단어, 회사명·CEO 같이 이미 잘 인식되는 말\n"
            "목록의 표기 그대로, 중요한 순서로.",
            RANK_SCHEMA, "너는 음성 인식 사전 구성 담당이다.", cfg, run)
        out = [t for t in (str(x).strip() for x in data.get("terms") or []) if t in set(terms)]
        if out:
            return out[:n]
    except SummaryAuthError:
        raise
    except SummaryError as e:
        log.warning("용어 우선순위 실패: %s", e)
    return by_count[:n]


def vocab_text(vocab: dict | None) -> str:
    """glossary.yaml 의 vocabulary / homonyms / known_errors 를 프롬프트용 문단으로."""
    if not vocab:
        return ""
    out = []
    for cat, words in (vocab.get("vocabulary") or {}).items():
        if words:
            out.append(f"- {cat}: {', '.join(str(w) for w in words)}")
    if vocab.get("homonyms"):
        out.append("동음이의어:")
        out += [f"- {h}" for h in vocab["homonyms"]]
    if vocab.get("roles"):
        out.append("인물 직책:")
        out += [f"- {n}: {r}" for n, r in vocab["roles"].items()]
    if vocab.get("material_terms"):
        out.append("이번 회의자료의 용어 (표기 기준. 발음이 비슷한 오인식만 이 표기로 고치고, 말하지 않은 내용은 넣지 않는다):")
        out.append("- " + ", ".join(vocab["material_terms"]))
    if vocab.get("material_agenda"):
        out.append("이번 회의 안건과 보고자 (회의자료 발췌):")
        out.append(vocab["material_agenda"])
    if vocab.get("known_errors"):
        out.append("자주 나오는 오인식 (예시, 문맥이 맞을 때만 적용):")
        out += [f"- {w} -> {r}" for w, r in vocab["known_errors"].items()]
    return ("단어장:\n" + "\n".join(out)) if out else ""


def _run_claude(prompt: str, schema: dict, system: str, cfg: dict, run) -> dict:
    scfg = cfg["summary"]
    binary = scfg.get("claude_binary")
    if not binary or not Path(binary).exists():
        raise SummaryError(f"claude 실행 파일이 없습니다: {binary}")
    cmd = [str(binary), "-p", "--model", str(scfg.get("model") or "sonnet"),
           "--output-format", "json", "--json-schema", json.dumps(schema, ensure_ascii=False),
           "--system-prompt", system,
           # 도구, MCP, 사용자 설정, 세션 기록을 모두 끈다. 요약만 한다.
           "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"]
    env = dict(os.environ)
    # 환경변수에 API 키가 있으면 claude 가 구독 대신 API 과금으로 동작한다. 반드시 구독 계정을 쓴다.
    env.pop("ANTHROPIC_API_KEY", None)
    env.setdefault("HOME", str(Path.home()))
    cwd = Path(cfg["paths"]["work_dir"])
    cwd.mkdir(parents=True, exist_ok=True)  # 프로젝트 CLAUDE.md 등을 읽지 않도록 작업 폴더에서 실행

    try:
        proc = run(cmd, input=prompt, capture_output=True, text=True, env=env, cwd=str(cwd),
                   timeout=int(scfg.get("timeout_sec") or 600))
    except subprocess.TimeoutExpired as e:
        raise SummaryError("claude 실행 시간 초과") from e
    except OSError as e:
        raise SummaryError(f"claude 실행 실패: {e}") from e

    try:
        body = json.loads(proc.stdout or "")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        _raise(f"claude 응답 해석 실패 (코드 {proc.returncode})", (proc.stderr or proc.stdout or "").strip()[-300:])
    if body.get("is_error"):
        _raise("claude 오류", str(body.get("result") or body.get("terminal_reason") or "")[:300])

    data = body.get("structured_output")
    if not isinstance(data, dict):
        try:
            data = json.loads(body.get("result") or "")
        except ValueError:
            data = None
    if not isinstance(data, dict):
        raise SummaryError("claude 결과 형식이 올바르지 않습니다")
    return data


# "[00:07] [화자1] 문장" 에서 타임스탬프와 화자 표시는 교정 대상에서 뺀다
_TS_LINE = re.compile(r"^(\[[0-9:]+\] (?:\[[^\]]{1,20}\] )?)(.*)$")
_SPEAKER_TAG = re.compile(r"^\[[0-9:]+\] \[[^\]]{1,20}\] ", re.M)


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, re.sub(r"\s", "", a), re.sub(r"\s", "", b)).ratio()


def correct(transcript: str, *, vocab: dict | None, cfg: dict, run=subprocess.run,
            chunk_lines: int = 120, min_similarity: float = 0.6) -> tuple[str, list[dict]]:
    """전사문 오인식 교정. 원문 줄 구조(헤더, 타임스탬프, 화자 표시)는 그대로 두고 본문 문장만 바꾼다.

    긴 전사문은 chunk_lines 줄씩 나눠 교정한다 (한 번에 넘기면 대부분 건너뜀, 2026-11-16 실측).
    고친 줄이 원문과 글자 기준 유사도 min_similarity 미만이면 '다시 쓰기'로 보고 버린다
    (회의자료 내용을 통째로 끼워 넣는 것을 막음).
    돌려주는 값: (교정된 전사문, 바뀐 줄 목록 [{line, before, after}]). 전부 실패하면 SummaryError.
    """
    lines = transcript.splitlines()
    body = []
    for i, ln in enumerate(lines):
        m = _TS_LINE.match(ln)
        if m and m.group(2).strip():
            body.append((i, m.group(1), m.group(2)))
    if not body:
        return transcript, []
    system = CORRECT_PROMPT + ("\n\n" + vocab_text(vocab) if vocab else "")
    by_idx = {i: (ts, t) for i, ts, t in body}
    changes, ok_chunks, last_err = [], 0, None
    for c0 in range(0, len(body), chunk_lines):
        part = body[c0:c0 + chunk_lines]
        numbered = "\n".join(f"{i}\t{t}" for i, _, t in part)
        try:
            data = _run_claude(f"다음 전사문의 오인식을 교정하라.\n\n{numbered}", CORRECT_SCHEMA, system, cfg, run)
        except SummaryAuthError:
            raise
        except SummaryError as e:
            last_err = e
            log.warning("교정 조각 실패 (%d~): %s", c0, e)
            continue
        ok_chunks += 1
        allowed = {i for i, _, _ in part}
        for f in data.get("fixes") or []:
            try:
                i = int(f.get("line"))
            except (TypeError, ValueError):
                continue
            new = str(f.get("text") or "").strip()
            if i not in allowed or not new:
                continue
            ts, old = by_idx[i]
            if new == old or _similar(old, new) < min_similarity:
                continue
            lines[i] = ts + new
            changes.append({"line": i, "before": old, "after": new})
    if not ok_chunks and last_err:
        raise last_err
    return "\n".join(lines) + ("\n" if transcript.endswith("\n") else ""), changes


def summarize(transcript: str, *, recorded_at: datetime, duration_sec: float, source_name: str,
              cfg: dict, vocab: dict | None = None, run=subprocess.run) -> dict:
    """전사문을 요약해 SCHEMA 형태의 dict 를 돌려준다. 실패 시 SummaryError."""
    prompt = (
        f"녹음 일시: {recorded_at:%Y-%m-%d %H:%M} ({WEEKDAYS[recorded_at.weekday()]})\n"
        f"길이: {int(duration_sec) // 60}분 {int(duration_sec) % 60}초\n"
        f"원본: {source_name}\n\n"
        f"다음 전사문을 정리하라.\n\n{transcript}"
    )
    system = SYSTEM_PROMPT + ("\n\n고유명사 표기 기준.\n" + vocab_text(vocab) if vocab else "")
    if _SPEAKER_TAG.search(transcript):
        system += "\n\n" + SPEAKER_RULES
    data = _run_claude(prompt, SCHEMA, system, cfg, run)
    if not str(data.get("title") or "").strip():
        raise SummaryError("요약 결과 형식이 올바르지 않습니다")
    return _normalize(data)


def _raise(what: str, msg: str) -> None:
    if any(h in msg.lower() for h in _AUTH_HINTS):
        raise SummaryAuthError(f"claude 로그인 필요: {msg}")
    raise SummaryError(f"{what}: {msg}")


def _normalize(d: dict) -> dict:
    def strs(v) -> list[str]:
        return [str(x).strip() for x in (v or []) if str(x).strip()]

    return {
        "title": str(d.get("title") or "").strip(),
        "one_line": str(d.get("one_line") or "").strip(),
        "summary": strs(d.get("summary")),
        "topics": [{"topic": str(t.get("topic") or "").strip(), "points": strs(t.get("points"))}
                   for t in (d.get("topics") or [])
                   if isinstance(t, dict) and str(t.get("topic") or "").strip()],
        "decisions": strs(d.get("decisions")),
        "speakers": [{"label": str(x.get("label") or "").strip(), "name": str(x.get("name") or "").strip(),
                      "basis": str(x.get("basis") or "").strip()}
                     for x in (d.get("speakers") or []) if isinstance(x, dict) and str(x.get("label") or "").strip()],
        "action_items": [{"task": str(a.get("task") or "").strip(), "owner": str(a.get("owner") or "").strip(),
                          "due": str(a.get("due") or "").strip()}
                         for a in (d.get("action_items") or [])
                         if isinstance(a, dict) and str(a.get("task") or "").strip()],
    }


def fmt_action(a: dict) -> str:
    extra = " / ".join(x for x in (a.get("owner"), f"~{a['due']}" if a.get("due") else "") if x)
    return a["task"] + (f" ({extra})" if extra else "")


def render_md(s: dict, *, recorded_at: datetime, duration_sec: float, source_name: str,
              transcript_file: str) -> str:
    lines = [
        f"# {s['title']}",
        "",
        f"- 일시: {recorded_at:%Y-%m-%d} ({WEEKDAYS[recorded_at.weekday()]}) {recorded_at:%H:%M}",
        f"- 길이: {int(duration_sec) // 60}분 {int(duration_sec) % 60}초",
        f"- 전사 원문: {transcript_file}",
        f"- 원본 녹음: {source_name}",
        "",
        "## 한 줄 요약",
        "",
        s["one_line"] or "-",
        "",
    ]
    if s.get("speakers"):
        lines += ["## 화자 (자동 추정)", ""]
        for x in s["speakers"]:
            who = x["name"] or "미확인"
            lines.append(f"- {x['label']}: {who}" + (f" ({x['basis']})" if x["basis"] else ""))
        lines.append("")
    if s["summary"]:
        lines += ["## 핵심 요약", ""] + [f"- {x}" for x in s["summary"]] + [""]
    if s["topics"]:
        lines += ["## 주요 내용", ""]
        for t in s["topics"]:
            lines += [f"### {t['topic']}", ""] + [f"- {p}" for p in t["points"]] + [""]
    lines += ["## 결정 사항", ""] + ([f"- {x}" for x in s["decisions"]] or ["- 없음"]) + [""]
    lines += ["## 할 일", ""] + ([f"- [ ] {fmt_action(a)}" for a in s["action_items"]] or ["- 없음"]) + [""]
    lines += ["---", "", "_음성 전사를 AI 로 요약한 문서입니다. 중요한 내용은 전사 원문으로 확인하세요._", ""]
    return "\n".join(lines)


def render_index(metas: list[dict]) -> str:
    """요약이 있는 meta 들로 회의 목록 문서를 만든다. 최신 회의가 위."""
    rows = [m for m in metas if m.get("summary_file") and m.get("recorded_at")]
    rows.sort(key=lambda m: m["recorded_at"], reverse=True)
    lines = ["# 회의록 목록", "",
             "_자동 생성 문서입니다. 회의가 추가될 때마다 다시 만들어지므로 직접 수정하지 마세요._", "",
             f"총 {len(rows)}건. 상세 내용은 각 회의의 요약 파일(.summary.txt), 원문은 전사 파일(.txt)에 있습니다.", ""]
    day = None
    for m in rows:
        rec = datetime.fromisoformat(m["recorded_at"])
        if rec.date() != day:
            day = rec.date()
            lines += [f"## {rec:%Y-%m-%d} ({WEEKDAYS[rec.weekday()]})", ""]
        dur = int(m.get("duration_sec") or 0)
        lines.append(f"- **{rec:%H:%M} {m.get('title') or m.get('source_name')}** ({dur // 60}분)"
                     f" — {m.get('one_line') or ''}")
        for a in m.get("action_items") or []:
            lines.append(f"  - 할 일: {fmt_action(a)}")
        lines.append(f"  - 파일: {m['summary_file']} · {m.get('transcript_file') or ''}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
