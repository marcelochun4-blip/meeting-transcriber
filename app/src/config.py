"""설정 로드, 경로 전개, 필수값 검사, 시크릿 조회."""
from __future__ import annotations

import copy
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config.yaml"

# .qta: 최신 macOS 음성 메모 저장 형식 (QuickTime 컨테이너, ffmpeg mov 디먹서로 읽힘)
AUDIO_EXTS = (".m4a", ".mp3", ".wav", ".aac", ".caf", ".qta")

DEFAULTS: dict = {
    "paths": {
        "watch_dirs": [],
        "output_dir": "",
        "archive_dir": None,
        "work_dir": "",
        "failed_dir": "",
        "log_dir": "",
        "state_db": "",
        "glossary_file": "glossary.yaml",
    },
    "drive": {"target_dir": "", "verify_after_copy": True, "keep_local": True},
    "secrets": {"openai": {"keychain_service": "", "env": "OPENAI_API_KEY"}},
    "preprocess": {
        "bitrate_kbps": 32,
        "max_upload_mb": 24,
        "min_duration_sec": 15,
        "stability_wait_sec": 10,
        "stability_tries": 6,
        "keep_work_files": False,
    },
    "stt": {
        "engine": "openai",
        "model": "whisper-1",
        "language": None,
        "prompt": "",
        "cost_per_min_usd": 0.006,
        "timeout_sec": 600,
        "local": {"binary": "", "model_file": "", "threads": 4, "vad_model": ""},
    },
    "retry": {"backoff_sec": [5, 15, 45]},
    "budget": {"monthly_cap_usd": 30},
    "notify": {"enabled": True},
    # 전사 후 Claude Code(claude -p, 구독 계정)로 회의록 요약. API 키를 쓰지 않는다.
    "summary": {
        "enabled": False,
        "claude_binary": "~/.local/bin/claude",
        "model": "sonnet",
        "min_duration_sec": 60,
        "timeout_sec": 600,
        "index_file": "INDEX.txt",
    },
    "lock_timeout_sec": 3600,
}

# 단일 경로 키. 상대경로는 설정 파일 위치 기준으로 해석한다.
PATH_KEYS = ("output_dir", "archive_dir", "work_dir", "failed_dir", "log_dir", "state_db", "glossary_file")
REQUIRED_PATHS = ("output_dir", "work_dir", "failed_dir", "log_dir", "state_db")


class ConfigError(Exception):
    pass


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def expand_path(value, base: Path) -> Path | None:
    """~ 와 $ENV 전개. 빈 값이면 None."""
    if value is None or str(value).strip() == "":
        return None
    p = Path(os.path.expandvars(os.path.expanduser(str(value))))
    if not p.is_absolute():
        p = base / p
    return p


def load(path: str | Path | None = None) -> dict:
    cfg_path = Path(path) if path else DEFAULT_CONFIG
    if not cfg_path.exists():
        raise ConfigError(f"설정 파일이 없습니다: {cfg_path}")
    with open(cfg_path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"설정 파일 형식 오류: {cfg_path}")

    cfg = _merge(DEFAULTS, raw)
    base = cfg_path.resolve().parent
    cfg["_config_path"] = str(cfg_path.resolve())

    paths = cfg["paths"]
    watch = paths.get("watch_dirs") or []
    if isinstance(watch, str):
        watch = [watch]
    paths["watch_dirs"] = [p for p in (expand_path(w, base) for w in watch) if p]
    for key in PATH_KEYS:
        paths[key] = expand_path(paths.get(key), base)
    cfg["drive"]["target_dir"] = expand_path(cfg["drive"].get("target_dir"), base)
    local = cfg["stt"]["local"]
    local["binary"] = expand_path(local.get("binary"), base)
    local["model_file"] = expand_path(local.get("model_file"), base)
    local["vad_model"] = expand_path(local.get("vad_model"), base)
    cfg["summary"]["claude_binary"] = expand_path(cfg["summary"].get("claude_binary"), base)

    validate(cfg)
    return cfg


def validate(cfg: dict) -> None:
    missing: list[str] = []
    paths = cfg["paths"]
    if not paths["watch_dirs"]:
        missing.append("paths.watch_dirs")
    for key in REQUIRED_PATHS:
        if not paths.get(key):
            missing.append(f"paths.{key}")
    if not cfg["drive"].get("target_dir"):
        missing.append("drive.target_dir")

    engine = cfg["stt"].get("engine")
    if engine not in ("openai", "local"):
        missing.append("stt.engine (openai | local)")
    elif engine == "openai":
        if not cfg["stt"].get("model"):
            missing.append("stt.model")
        sec = cfg["secrets"]["openai"]
        if not sec.get("keychain_service") and not sec.get("env"):
            missing.append("secrets.openai.keychain_service 또는 secrets.openai.env")
    else:
        if not cfg["stt"]["local"].get("binary"):
            missing.append("stt.local.binary")
        if not cfg["stt"]["local"].get("model_file"):
            missing.append("stt.local.model_file")

    if cfg["summary"].get("enabled") and not cfg["summary"].get("claude_binary"):
        missing.append("summary.claude_binary")

    backoff = cfg["retry"].get("backoff_sec")
    if not isinstance(backoff, list) or not backoff:
        missing.append("retry.backoff_sec (리스트)")

    if missing:
        raise ConfigError("필수 설정값 누락: " + ", ".join(missing) + f"  (설정 파일: {cfg.get('_config_path')})")


def get_openai_key(cfg: dict) -> str | None:
    """키체인 -> 환경변수 순으로 조회. 설정 파일에서는 절대 읽지 않는다."""
    sec = cfg["secrets"]["openai"]
    service = sec.get("keychain_service")
    if service and sys.platform == "darwin" and shutil.which("security"):
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-s", service, "-w"],
                capture_output=True, text=True, timeout=10,
            )
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    env_name = sec.get("env")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name].strip()
    return None


def _cli(argv: list[str]) -> int:
    """셸 스크립트(verify.sh, install.sh)용 조회 도구. 값을 한 줄에 하나씩 출력한다.

    python3 src/config.py [--config 경로] <항목>
    항목: check | watch_dirs | target_dir | log_dir | engine | local_binary | local_model
          | summary_binary | key_present | runtime_dirs
    """
    cfg_path = None
    if len(argv) >= 2 and argv[0] == "--config":
        cfg_path, argv = argv[1], argv[2:]
    if not argv:
        print(_cli.__doc__, file=sys.stderr)
        return 2
    try:
        cfg = load(cfg_path)
    except ConfigError as e:
        print(f"[설정 오류] {e}", file=sys.stderr)
        return 1
    item = argv[0]
    p = cfg["paths"]
    values: list = {
        "check": [],
        "watch_dirs": p["watch_dirs"],
        "target_dir": [cfg["drive"]["target_dir"]],
        "log_dir": [p["log_dir"]],
        "engine": [cfg["stt"]["engine"]],
        "local_binary": [cfg["stt"]["local"]["binary"] or ""],
        "local_model": [cfg["stt"]["local"]["model_file"] or ""],
        "summary_binary": [cfg["summary"]["claude_binary"] or "" if cfg["summary"].get("enabled") else ""],
        "key_present": ["yes" if get_openai_key(cfg) else "no"],
        "runtime_dirs": [p["output_dir"], p["work_dir"], p["failed_dir"], p["log_dir"],
                         p["state_db"].parent] + ([p["archive_dir"]] if p["archive_dir"] else []),
    }.get(item)
    if values is None:
        print(f"알 수 없는 항목: {item}", file=sys.stderr)
        return 2
    for v in values:
        print(v)
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
