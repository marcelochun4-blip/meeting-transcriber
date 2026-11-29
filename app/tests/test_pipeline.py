"""STT 호출을 스텁으로 대체한 종단 테스트. ffmpeg/ffprobe 가 필요하다.

실행: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import yaml  # noqa: E402

import config as config_mod  # noqa: E402
import pipeline  # noqa: E402
import summarize  # noqa: E402
import transcribe  # noqa: E402
import watcher  # noqa: E402
from transcribe import TranscriptResult  # noqa: E402

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

_FIXTURES: dict[str, Path] = {}
_FIXTURE_DIR: Path | None = None


def setUpModule():
    global _FIXTURE_DIR
    if not HAS_FFMPEG:
        return
    import make_fixtures
    _FIXTURE_DIR = Path(tempfile.mkdtemp(prefix="mt-fixtures-"))
    _FIXTURES.update(make_fixtures.make_all(_FIXTURE_DIR))


def tearDownModule():
    if _FIXTURE_DIR:
        shutil.rmtree(_FIXTURE_DIR, ignore_errors=True)


class StubSTT:
    """조각마다 (1초, 'chunkN ...') 세그먼트 하나를 돌려준다."""

    def __init__(self, text: str = "엘에스 일렉트릭 회의 내용"):
        self.calls = 0
        self.text = text

    def __call__(self, chunks, segment_sec, cfg):
        self.calls += 1
        if not self.text:
            return TranscriptResult(text="", segments=[])
        parts = [transcribe.TranscriptResult(text=f"chunk{i} {self.text}", segments=[(1.0, f"chunk{i} {self.text}")])
                 for i in range(len(chunks))]
        return transcribe._merge(parts, segment_sec)


class StubSummarizer:
    """고정 요약을 돌려주거나 지정한 예외를 던진다."""

    def __init__(self, exc: Exception | None = None):
        self.calls = 0
        self.exc = exc

    def __call__(self, transcript, *, recorded_at, duration_sec, source_name, cfg):
        self.calls += 1
        if self.exc:
            raise self.exc
        return {"title": "LS 회의", "one_line": "출시일을 확정했다.", "summary": ["출시일 확정"],
                "topics": [{"topic": "출시", "points": ["10월 15일"]}], "decisions": ["출시일 10월 15일"],
                "action_items": [{"task": "견적서 송부", "owner": "김대리", "due": "2026-10-06"}]}


class FakeResp:
    def __init__(self, status: int, body: dict):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe 필요")
class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mt-test-"))
        self.watch = self.tmp / "watch"
        self.drive = self.tmp / "drive"
        self.watch.mkdir()
        self.drive.mkdir()
        (self.tmp / "glossary.yaml").write_text(
            'replacements:\n  "엘에스 일렉트릭": "LS ELECTRIC"\n', encoding="utf-8")
        self.overrides: dict = {}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- helpers ----
    def make_cfg(self, **over) -> dict:
        raw = {
            "paths": {
                "watch_dirs": [str(self.watch)],
                "output_dir": "output", "archive_dir": None, "work_dir": "work",
                "failed_dir": "failed", "log_dir": "logs", "state_db": "state.db",
                "glossary_file": "glossary.yaml",
            },
            "drive": {"target_dir": str(self.drive), "verify_after_copy": True},
            "secrets": {"openai": {"keychain_service": "", "env": "MT_TEST_OPENAI_KEY"}},
            "preprocess": {"stability_wait_sec": 0, "stability_tries": 2, "min_duration_sec": 15},
            "stt": {"engine": "openai", "model": "whisper-1", "language": "ko"},
            "retry": {"backoff_sec": [0, 0, 0]},
            "notify": {"enabled": False},
        }
        for dotted, value in over.items():
            node = raw
            keys = dotted.split("__")
            for k in keys[:-1]:
                node = node.setdefault(k, {})
            node[keys[-1]] = value
        path = self.tmp / "config.yaml"
        path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
        cfg = config_mod.load(path)
        pipeline.notify.configure(cfg)
        pipeline.setup_logging(cfg["paths"]["log_dir"])
        return cfg

    def put(self, name: str, as_name: str | None = None) -> Path:
        dst = self.watch / (as_name or _FIXTURES[name].name)
        shutil.copy2(_FIXTURES[name], dst)
        return dst

    def run_scan(self, cfg, stt=None, summarizer=None):
        pipe = pipeline.Pipeline(cfg, stt=stt, summarizer=summarizer, sleep=lambda s: None)
        try:
            return pipe.scan(), pipe
        finally:
            pipe.close()

    def row(self, cfg, path: Path):
        st = pipeline.State(cfg["paths"]["state_db"])
        try:
            return st.get(watcher.sha256_file(path))
        finally:
            st.close()

    # ---- tests ----
    def summary_cfg(self, **over):
        return self.make_cfg(**{"summary__enabled": True, "summary__min_duration_sec": 10, **over})

    def test_summary_published_with_index(self):
        cfg = self.summary_cfg()
        self.put("tone_30s")
        summary, _ = self.run_scan(cfg, stt=StubSTT(), summarizer=StubSummarizer())
        self.assertEqual(summary, {"done": 1})
        md = list(self.drive.glob("*.summary.txt"))
        self.assertEqual(len(md), 1)
        text = md[0].read_text(encoding="utf-8")
        self.assertIn("# LS 회의", text)
        self.assertIn("- [ ] 견적서 송부 (김대리 / ~2026-10-06)", text)
        meta = json.loads(next(self.drive.glob("*.meta.json")).read_text(encoding="utf-8"))
        self.assertEqual(meta["title"], "LS 회의")
        self.assertEqual(meta["summary_file"], md[0].name)
        index = (self.drive / "INDEX.txt").read_text(encoding="utf-8")
        self.assertIn("LS 회의", index)
        self.assertIn("할 일: 견적서 송부", index)

    def test_summary_skipped_for_short_recording(self):
        cfg = self.summary_cfg(summary__min_duration_sec=60)
        self.put("tone_30s")
        stub = StubSummarizer()
        summary, _ = self.run_scan(cfg, stt=StubSTT(), summarizer=stub)
        self.assertEqual(summary, {"done": 1})
        self.assertEqual(stub.calls, 0)
        self.assertEqual(list(self.drive.glob("*.summary.txt")), [])
        self.assertFalse((self.drive / "INDEX.txt").exists())

    def test_summary_auth_failure_keeps_transcript_then_backfills(self):
        cfg = self.summary_cfg()
        self.put("tone_30s")
        down = StubSummarizer(summarize.SummaryAuthError("claude 로그인 필요"))
        summary, _ = self.run_scan(cfg, stt=StubSTT(), summarizer=down)
        self.assertEqual(summary, {"done": 1})  # 요약 실패가 전사/적재를 막지 않는다
        self.assertEqual(down.calls, 1)  # 로그인 만료 후 보충 단계에서 재시도하지 않는다
        self.assertEqual(len(list(self.drive.glob("*.txt"))), 1)
        self.assertEqual(list(self.drive.glob("*.summary.txt")), [])
        meta = json.loads(next(self.drive.glob("*.meta.json")).read_text(encoding="utf-8"))
        self.assertNotIn("summary_attempts", meta)  # 로그인 문제는 파일 탓이 아니므로 횟수를 세지 않는다

        # 다시 로그인한 뒤의 스캔: 새 녹음이 없어도 빠진 요약을 채운다
        up = StubSummarizer()
        summary, _ = self.run_scan(cfg, stt=StubSTT(), summarizer=up)
        self.assertEqual(summary, {"duplicate": 1})
        self.assertEqual(up.calls, 1)
        self.assertEqual(len(list(self.drive.glob("*.summary.txt"))), 1)
        meta = json.loads(next(self.drive.glob("*.meta.json")).read_text(encoding="utf-8"))
        self.assertEqual(meta["title"], "LS 회의")
        self.assertIn("LS 회의", (self.drive / "INDEX.txt").read_text(encoding="utf-8"))

    def test_summary_error_gives_up_after_max_attempts(self):
        cfg = self.summary_cfg()
        self.put("tone_30s")
        bad = StubSummarizer(summarize.SummaryError("형식 오류"))
        self.run_scan(cfg, stt=StubSTT(), summarizer=bad)  # 처리 중 1회
        for _ in range(4):
            self.run_scan(cfg, stt=StubSTT(), summarizer=bad)  # 보충 단계 재시도
        self.assertEqual(bad.calls, pipeline.Pipeline.SUMMARY_MAX_ATTEMPTS)
        meta = json.loads(next(self.drive.glob("*.meta.json")).read_text(encoding="utf-8"))
        self.assertEqual(meta["summary_attempts"], pipeline.Pipeline.SUMMARY_MAX_ATTEMPTS)
        self.assertIn("형식 오류", meta["summary_error"])

    def test_rewritten_recording_not_transcribed_twice(self):
        cfg = self.make_cfg()
        src = self.put("tone_30s")
        stt = StubSTT()
        self.run_scan(cfg, stt=stt)
        with open(src, "ab") as f:  # 앱이 같은 파일에 메타데이터를 덧붙여 다시 저장한 상황
            f.write(b"\0" * 16)
        summary, _ = self.run_scan(cfg, stt=stt)
        self.assertEqual(summary, {"duplicate": 1})
        self.assertEqual(stt.calls, 1)
        self.assertEqual(len(list(self.drive.glob("*.txt"))), 1)

    def test_end_to_end_done(self):
        cfg = self.make_cfg()
        src = self.put("tone_30s", "회의 녹음 #1.m4a")
        stt = StubSTT()
        summary, _ = self.run_scan(cfg, stt)
        self.assertEqual(summary.get("done"), 1)
        self.assertEqual(stt.calls, 1)

        txts = list(self.drive.glob("*.txt"))
        metas = list(self.drive.glob("*.meta.json"))
        self.assertEqual(len(txts), 1)
        self.assertEqual(len(metas), 1)
        self.assertRegex(txts[0].name, r"^\d{8}_\d{4}_회의-녹음-1\.txt$")

        body = txts[0].read_text(encoding="utf-8")
        self.assertIn("# 엔진: openai / whisper-1", body)
        self.assertIn("# 원본: 회의 녹음 #1.m4a", body)
        self.assertIn("[00:01] chunk0 LS ELECTRIC 회의 내용", body)  # 사전 치환

        meta = json.loads(metas[0].read_text(encoding="utf-8"))
        self.assertEqual(meta["source_name"], "회의 녹음 #1.m4a")
        self.assertEqual(meta["transcript_file"], txts[0].name)
        self.assertEqual(meta["chunks"], 1)
        self.assertAlmostEqual(meta["duration_sec"], 30, delta=1)
        self.assertAlmostEqual(meta["cost_usd"], 0.003, places=3)

        r = self.row(cfg, src)
        self.assertEqual(r["status"], "done")
        self.assertTrue(src.exists(), "원본은 그대로 있어야 한다")
        self.assertTrue((cfg["paths"]["output_dir"] / txts[0].name).exists(), "로컬 사본 유지")

    def test_duplicate_ignored(self):
        cfg = self.make_cfg()
        self.put("tone_30s")
        stt = StubSTT()
        self.run_scan(cfg, stt)
        self.put("tone_30s", "copy_of_same.m4a")  # 같은 내용, 다른 이름
        summary, _ = self.run_scan(cfg, stt)
        self.assertEqual(stt.calls, 1)
        self.assertEqual(summary.get("duplicate"), 2)

    def test_short_file_skipped(self):
        cfg = self.make_cfg()
        src = self.put("short_5s")
        stt = StubSTT()
        summary, _ = self.run_scan(cfg, stt)
        self.assertEqual(summary.get("skipped"), 1)
        self.assertEqual(stt.calls, 0)
        self.assertEqual(self.row(cfg, src)["status"], "skipped")

    def test_silent_transcript_skipped(self):
        cfg = self.make_cfg()
        src = self.put("silence_30s")
        summary, _ = self.run_scan(cfg, StubSTT(text=""))
        self.assertEqual(summary.get("skipped"), 1)
        self.assertEqual(list(self.drive.iterdir()), [])
        self.assertFalse(any(cfg["paths"]["output_dir"].glob("*.txt")))
        self.assertEqual(self.row(cfg, src)["status"], "skipped")

    def test_split_and_offset_merge(self):
        # 32kbps -> 약 4KB/s. 0.3MB 상한이면 조각당 약 70초 -> 3분 파일은 3조각
        cfg = self.make_cfg(preprocess__max_upload_mb=0.3)
        self.put("tone_180s")
        seen = {}

        def stt(chunks, seg, c):
            seen["n"], seen["seg"] = len(chunks), seg
            for ch in chunks:
                self.assertLessEqual(ch.stat().st_size, 0.3 * 1024 * 1024)
            return StubSTT()(chunks, seg, c)

        summary, _ = self.run_scan(cfg, stt)
        self.assertEqual(summary.get("done"), 1)
        self.assertGreaterEqual(seen["n"], 2)
        body = next(self.drive.glob("*.txt")).read_text(encoding="utf-8")
        for i in range(seen["n"]):
            self.assertIn(f"[{pipeline.publish.fmt_ts(i * seen['seg'] + 1)}] chunk{i}", body)
        meta = json.loads(next(self.drive.glob("*.meta.json")).read_text(encoding="utf-8"))
        self.assertEqual(meta["chunks"], seen["n"])

    def test_http_401_fails_without_retry(self):
        cfg = self.make_cfg()
        src = self.put("tone_30s")
        calls = []

        def fake_post(*a, **kw):
            calls.append(1)
            return FakeResp(401, {"error": {"message": "Incorrect API key"}})

        with mock.patch.dict(os.environ, {"MT_TEST_OPENAI_KEY": "sk-wrong"}), \
                mock.patch.object(transcribe.requests, "post", fake_post), \
                mock.patch.object(transcribe.time, "sleep", lambda s: None):
            summary, _ = self.run_scan(cfg)
        self.assertEqual(summary.get("failed"), 1)
        self.assertEqual(len(calls), 1, "4xx 는 재시도하지 않는다")
        r = self.row(cfg, src)
        self.assertEqual(r["status"], "failed")
        self.assertIn("401", r["error"])
        self.assertNotIn("sk-wrong", r["error"])
        queued = list(cfg["paths"]["failed_dir"].rglob("*.m4a"))
        self.assertEqual(len(queued), 1)
        self.assertTrue(src.exists(), "원본은 삭제/이동하지 않는다")
        log_text = (cfg["paths"]["log_dir"] / "pipeline.log").read_text(encoding="utf-8")
        self.assertNotIn("sk-wrong", log_text)

    def test_http_5xx_retries_then_succeeds(self):
        cfg = self.make_cfg()
        self.put("tone_30s")
        responses = [FakeResp(500, {"error": {"message": "boom"}}),
                     FakeResp(429, {"error": {"message": "slow down"}}),
                     FakeResp(200, {"text": "안녕하세요", "segments": [{"start": 0.0, "text": "안녕하세요"}]})]
        sleeps = []
        with mock.patch.dict(os.environ, {"MT_TEST_OPENAI_KEY": "sk-test"}), \
                mock.patch.object(transcribe.requests, "post", lambda *a, **kw: responses.pop(0)), \
                mock.patch.object(transcribe.time, "sleep", sleeps.append):
            summary, _ = self.run_scan(cfg)
        self.assertEqual(summary.get("done"), 1)
        self.assertEqual(len(sleeps), 2)
        self.assertIn("[00:00] 안녕하세요", next(self.drive.glob("*.txt")).read_text(encoding="utf-8"))

    def test_http_5xx_exhausted_goes_to_failed_queue(self):
        cfg = self.make_cfg()
        self.put("tone_30s")
        calls = []

        def fake_post(*a, **kw):
            calls.append(1)
            return FakeResp(503, {"error": {"message": "unavailable"}})

        with mock.patch.dict(os.environ, {"MT_TEST_OPENAI_KEY": "sk-test"}), \
                mock.patch.object(transcribe.requests, "post", fake_post), \
                mock.patch.object(transcribe.time, "sleep", lambda s: None):
            summary, _ = self.run_scan(cfg)
        self.assertEqual(summary.get("failed"), 1)
        self.assertEqual(len(calls), 4)  # 최초 1회 + 재시도 3회
        self.assertEqual(len(list(cfg["paths"]["failed_dir"].rglob("*.m4a"))), 1)

    def test_drive_missing_then_retry_republishes(self):
        missing = self.tmp / "drive_typo"
        cfg = self.make_cfg(drive__target_dir=str(missing))
        src = self.put("tone_30s")
        stt = StubSTT()
        summary, _ = self.run_scan(cfg, stt)
        self.assertEqual(summary.get("failed"), 1)
        self.assertFalse(missing.exists(), "target_dir 을 자동 생성하지 않는다")
        self.assertEqual(len(list(cfg["paths"]["output_dir"].glob("*.txt"))), 1, "로컬 전사 파일 유지")
        self.assertTrue(self.row(cfg, src)["error"].startswith("적재 실패"))

        missing.mkdir()
        pipe = pipeline.Pipeline(cfg, stt=stt, sleep=lambda s: None)
        try:
            summary = pipe.retry_failed()
        finally:
            pipe.close()
        self.assertEqual(summary.get("done"), 1)
        self.assertEqual(stt.calls, 1, "재적재는 STT 를 다시 호출하지 않는다")
        self.assertEqual(len(list(missing.glob("*.txt"))), 1)
        self.assertEqual(list(cfg["paths"]["failed_dir"].rglob("*.m4a")), [])
        self.assertEqual(self.row(cfg, src)["status"], "done")

    def test_retry_failed_reprocesses_transcription_failure(self):
        cfg = self.make_cfg()
        src = self.put("tone_30s")

        def broken(*a):
            raise transcribe.TranscribeError("HTTP 401: bad key")

        self.run_scan(cfg, broken)
        self.assertEqual(self.row(cfg, src)["status"], "failed")
        pipe = pipeline.Pipeline(cfg, stt=StubSTT(), sleep=lambda s: None)
        try:
            summary = pipe.retry_failed()
        finally:
            pipe.close()
        self.assertEqual(summary.get("done"), 1)
        txt = next(self.drive.glob("*.txt"))
        self.assertIn("tone-30s", txt.name, "실패 큐 사본이어도 원본 파일명을 유지")

    def test_budget_cap_stops(self):
        cfg = self.make_cfg(budget__monthly_cap_usd=0.001)
        self.put("tone_30s")
        stt = StubSTT()
        summary, _ = self.run_scan(cfg, stt)
        self.assertEqual(summary.get("budget"), 1)
        self.assertEqual(stt.calls, 0)
        self.assertEqual(list(self.drive.iterdir()), [])

    def test_corrupt_file_goes_to_failed_queue(self):
        cfg = self.make_cfg()
        src = self.put("corrupt")
        summary, _ = self.run_scan(cfg, StubSTT())
        self.assertEqual(summary.get("failed"), 1)
        self.assertEqual(self.row(cfg, src)["status"], "failed")
        self.assertEqual(len(list(cfg["paths"]["failed_dir"].rglob("*.m4a"))), 1)

    def test_dry_run_records_nothing(self):
        cfg = self.make_cfg()
        src = self.put("tone_30s")
        pipe = pipeline.Pipeline(cfg, dry_run=True, stt=StubSTT(), sleep=lambda s: None)
        try:
            summary = pipe.scan()
        finally:
            pipe.close()
        self.assertEqual(summary.get("dry"), 1)
        self.assertIsNone(self.row(cfg, src))
        self.assertEqual(list(self.drive.iterdir()), [])


class UnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mt-unit-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_lock_blocks_and_expires(self):
        lock_path = self.tmp / "p.lock"
        a = pipeline.Lock(lock_path, timeout_sec=3600)
        b = pipeline.Lock(lock_path, timeout_sec=3600)
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        old = time.time() - 7200
        os.utime(lock_path, (old, old))
        self.assertTrue(b.acquire(), "타임아웃이 지난 락은 무효화")
        b.release()
        self.assertFalse(lock_path.exists())

    def test_unstable_file_deferred(self):
        f = self.tmp / "growing.m4a"
        f.write_bytes(b"x")

        def grow(_):
            with open(f, "ab") as fh:
                fh.write(b"y" * 10)

        self.assertFalse(watcher.wait_stable(f, 10, 6, sleep=grow))
        self.assertTrue(watcher.wait_stable(f, 10, 6, sleep=lambda s: None))

    def test_scan_filters_extensions(self):
        (self.tmp / "sub").mkdir()
        (self.tmp / "ApplicationAssets" / "74E119AD").mkdir(parents=True)  # 음성 메모 앱 내부 사본
        for n in ("a.m4a", "b.MP3", "sub/c.caf", "d.txt", ".e.m4a.icloud", "sub/f.wav", "g.qta",
                  "ApplicationAssets/74E119AD/composedAsset.m4a"):
            (self.tmp / n).write_bytes(b"1")
        names = sorted(p.name for p in watcher.scan([self.tmp, self.tmp / "nope"]))
        self.assertEqual(names, ["a.m4a", "b.MP3", "c.caf", "f.wav", "g.qta"])

    def test_config_reports_missing_keys(self):
        p = self.tmp / "config.yaml"
        p.write_text("paths:\n  watch_dirs: []\n", encoding="utf-8")
        with self.assertRaises(config_mod.ConfigError) as ctx:
            config_mod.load(p)
        msg = str(ctx.exception)
        for key in ("paths.watch_dirs", "paths.output_dir", "drive.target_dir"):
            self.assertIn(key, msg)

    def test_slug(self):
        slugify = pipeline.publish.slugify
        self.assertEqual(slugify("20260921 143012.m4a"), "20260921-143012")
        self.assertEqual(slugify("주간 회의 (3팀)!.m4a"), "주간-회의-3팀")

    def test_glossary_case_insensitive(self):
        g = self.tmp / "g.yaml"
        g.write_text('replacements:\n  "chat gpt": "ChatGPT"\n', encoding="utf-8")
        rules = pipeline.load_glossary(g)
        r = pipeline.refine(TranscriptResult("CHAT GPT 좋다", [(0.0, "Chat GPT  좋다")]), rules)
        self.assertEqual(r.text, "ChatGPT 좋다")
        self.assertEqual(r.segments, [(0.0, "ChatGPT 좋다")])

    def test_hallucination_phrases_removed(self):
        g = self.tmp / "g.yaml"
        g.write_text('hallucinations:\n  - "한글자막 by 한효정"\n', encoding="utf-8")
        rules = pipeline.load_glossary(g)
        r = pipeline.refine(TranscriptResult("한글자막 by 한효정 한글자막 by 한효정.",
                                             [(0.0, "한글자막 by 한효정"), (30.0, "한글자막 by 한효정.")]), rules)
        self.assertEqual(r.text, "")
        self.assertEqual(r.segments, [])
        r = pipeline.refine(TranscriptResult("안녕하세요 한글자막 by 한효정",
                                             [(0.0, "안녕하세요"), (3.0, "한글자막 by 한효정")]), rules)
        self.assertEqual(r.text, "안녕하세요")
        self.assertEqual(r.segments, [(0.0, "안녕하세요")])

    def test_recorded_at_from_voice_memo_name(self):
        import publish
        self.assertEqual(publish.recorded_at(Path("/nope/20260921 095356-6A91FC40.m4a")).isoformat(),
                         "2026-09-21T09:53:56")

    def _summ_cfg(self):
        return {"summary": {"claude_binary": Path(sys.executable), "model": "sonnet", "timeout_sec": 5},
                "paths": {"work_dir": self.tmp / "work"}}

    def _fake_run(self, stdout: str, seen: dict | None = None):
        def run(cmd, **kw):
            if seen is not None:
                seen.update(cmd=cmd, **kw)
            return mock.Mock(returncode=0, stdout=stdout, stderr="")
        return run

    def test_summarize_parses_structured_output_and_drops_api_key(self):
        body = {"is_error": False, "structured_output": {
            "title": " 주간 회의 ", "one_line": "요약", "summary": ["a", " "], "topics": [],
            "decisions": [], "action_items": [{"task": "보고서", "owner": "", "due": ""}]}}
        seen: dict = {}
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"}):
            s = summarize.summarize("[00:00] 내용", recorded_at=datetime(2026, 9, 28, 10, 0), duration_sec=600,
                                    source_name="a.m4a", cfg=self._summ_cfg(),
                                    run=self._fake_run(json.dumps(body), seen))
        self.assertEqual(s["title"], "주간 회의")
        self.assertEqual(s["summary"], ["a"])
        self.assertEqual(summarize.fmt_action(s["action_items"][0]), "보고서")
        self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])  # 구독 계정으로만 실행
        self.assertIn("--json-schema", seen["cmd"])
        self.assertIn("2026-09-28 10:00 (월)", seen["input"])

    def test_summarize_auth_error_detected(self):
        body = {"is_error": True, "result": "Failed to authenticate: OAuth session expired"}
        with self.assertRaises(summarize.SummaryAuthError):
            summarize.summarize("x", recorded_at=datetime(2026, 9, 28), duration_sec=60, source_name="a",
                                cfg=self._summ_cfg(), run=self._fake_run(json.dumps(body)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
