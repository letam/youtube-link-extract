# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline checks for report.py: data loading and 429 handling, with yt-dlp faked.

Usage: uv run tools/report/test_report.py
"""

import json
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import report as R  # noqa: E402


def test_load_videos_strips_terminal_escape(tmp: Path) -> None:
    f = tmp / "data.json"
    f.write_text('{"videos": [{"videoId": "a", "duration": "1:00",\x1b[118;1:3u\n'
                 '"title": "t"}, {"videoId": "a"}, {"videoId": "b"}]}')
    assert [v["videoId"] for v in R.load_videos(f)] == ["a", "b"]


def test_latest_orders_by_date_then_run(tmp: Path) -> None:
    for name in ("x-2026-11-15_04_a.json", "x-2026-11-24_01_b.json", "x-2026-10_20_06_c.json",
                 "x-2026-11-15_01_d.json"):
        (tmp / name).write_text("{}")
    R.DATA = tmp
    assert [p.name for p in R.latest_data_files(2)] == ["x-2026-11-24_01_b.json",
                                                         "x-2026-11-15_04_a.json"]


def captions_scenario(tmp: Path, on_429: str) -> tuple[dict, int]:
    """Three videos, two with captions, every caption request rate-limited."""
    cache = tmp / on_429
    R.CACHE, R.BACKOFF_S, R.PACE_S = cache, [0, 0], 0
    R.CaptionBreaker.tripped, R.RateLimit.strikes = False, 0
    calls = []

    def fake_ytdlp(args, logfile):
        calls.append(args)
        return types.SimpleNamespace(returncode=1, stdout="",
                                     stderr="ERROR: HTTP Error 429: Too Many Requests")

    R.ytdlp = fake_ytdlp
    R.download_audio = lambda vid, d: (None, 0.0)  # whisper path ends as 'failed', offline
    for vid, caps in (("a", ["en"]), ("b", ["en"]), ("c", [])):
        (cache / vid).mkdir(parents=True)
        (cache / vid / "meta.json").write_text(json.dumps(
            {"id": vid, "language": "en", "manual_caption_langs": caps,
             "auto_caption_langs": [], "duration": 60}))
    stats = R.run_transcripts(["a", "b", "c", "no-meta"], False, True, 1, on_429)
    return stats, len(calls)


def test_429_wait_defers_captioned_videos(tmp: Path) -> None:
    stats, calls = captions_scenario(tmp, "wait")
    assert calls == 3, calls  # first try plus one per backoff step, then give up
    assert (stats["deferred"], stats["failed"], stats["no meta"]) == (2, 1, 1), stats


def test_429_whisper_falls_back_at_once(tmp: Path) -> None:
    stats, calls = captions_scenario(tmp, "whisper")
    assert calls == 1, calls
    assert (stats["deferred"], stats["failed"]) == (0, 3), stats


def test_usage_limit_defers_remaining_reports(tmp: Path) -> None:
    R.CACHE, R.UsageLimit.hit = tmp, False
    calls = []

    def fake_claude(prompt, cwd, schema=None):
        calls.append(cwd.name)
        return "claude exited 1: You've hit your limit · resets 3pm"

    R.run_claude = fake_claude
    for vid in ("a", "b"):
        (tmp / vid).mkdir()
        (tmp / vid / "meta.json").write_text(json.dumps({"id": vid, "title": "t", "duration": 60}))
        (tmp / vid / "transcript.json").write_text(json.dumps(
            {"source": "captions", "segments": [{"start": 0, "end": 5, "text": "hi"}]}))
    assert [R.make_report(v, False) for v in ("a", "b")] == ["deferred", "deferred"]
    assert calls == ["a"], calls  # no retry, no call for b
    assert not (tmp / "a" / "report.json").exists()


def test_stage_list() -> None:
    assert R.stage_list("meta,transcript") == ["meta", "transcript"]
    try:
        R.stage_list("meta,transcripts")
    except Exception as e:
        assert "transcripts" in str(e)
    else:
        raise AssertionError("unknown stage accepted")


if __name__ == "__main__":
    R.log = lambda msg: None
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_")]
    for name, fn in tests:
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d)) if fn.__code__.co_argcount else fn()
        print(f"ok  {name}")
    print(f"{len(tests)} passed")
