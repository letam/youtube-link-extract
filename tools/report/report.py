# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["mlx-whisper"]
# ///
"""Build detailed per-video reports from a recommendations data file.

Stages (each cached per video under cache/<videoId>/, skipped when present):
  meta        yt-dlp metadata, trimmed to the fields reports need -> meta.json
  transcript  captions if YouTube serves them, else audio + mlx-whisper -> transcript.json

Usage:
  uv run tools/report/report.py --latest
  uv run tools/report/report.py data/<file>.json --only=<id>,<id> --force
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
CACHE = ROOT / "cache"
WHISPER_MODEL = "mlx-community/whisper-large-v3-turbo"
META_FIELDS = [
    "id", "title", "channel", "channel_id", "channel_url", "uploader", "upload_date",
    "duration", "view_count", "like_count", "comment_count", "categories", "tags",
    "description", "chapters", "availability", "live_status", "language", "webpage_url",
]
# yt-dlp errors that will not go away on retry; anything else (429, network) is retried next run.
PERMANENT = re.compile(r"members-only|join this channel|private video|video unavailable|"
                       r"has been removed|age-restricted|sign in to confirm your age", re.I)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(msg, flush=True)


def write_json(path: Path, obj) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2))
    tmp.replace(path)


# ---------- input ----------

def latest_data_file() -> Path:
    def key(p: Path):
        m = re.search(r"(\d{4}-\d{2}-\d{2})(?:_(\d+))?", p.name)
        return (m.group(1), int(m.group(2) or 0), p.name) if m else ("", 0, p.name)
    return max(DATA.glob("*.json"), key=key)


def load_videos(path: Path) -> list[dict]:
    # strict=False: some extractor output contains raw control characters inside titles.
    d = json.loads(path.read_text(), strict=False)
    items = (d.get("videos") or []) + (d.get("shorts") or []) if isinstance(d, dict) else d
    seen, out = set(), []
    for it in items:
        vid = it.get("videoId")
        if vid and vid not in seen:
            seen.add(vid)
            out.append(it)
    return out


def ytdlp(args: list[str], logfile: Path) -> subprocess.CompletedProcess:
    p = subprocess.run(["yt-dlp", "--no-progress", *args], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        logfile.write_text(p.stderr)
    return p


def url(vid: str) -> str:
    return f"https://www.youtube.com/watch?v={vid}"


# ---------- stage: meta ----------

def fetch_meta(vid: str, d: Path) -> str:
    """Returns 'ok', 'unavailable' (cached as permanent) or 'retry'."""
    p = ytdlp(["-J", "--skip-download", url(vid)], d / "meta.log")
    if p.returncode != 0:
        err = p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "yt-dlp failed"
        if PERMANENT.search(p.stderr):
            write_json(d / "meta.json", {"id": vid, "unavailable": err, "fetched": now()})
            return "unavailable"
        log(f"  meta retry later: {err}")
        return "retry"
    info = json.loads(p.stdout)
    meta = {k: info.get(k) for k in META_FIELDS}
    meta["manual_caption_langs"] = sorted((info.get("subtitles") or {}).keys())
    meta["auto_caption_langs"] = sorted((info.get("automatic_captions") or {}).keys())
    meta["fetched"] = now()
    write_json(d / "meta.json", meta)
    (d / "meta.log").unlink(missing_ok=True)
    return "ok"


# ---------- stage: transcript ----------

class CaptionBreaker:
    """After the first 429 from the caption endpoint, stop trying captions for this run."""
    tripped = False


def caption_lang(meta: dict) -> tuple[str, bool] | None:
    lang = (meta.get("language") or "en").split("-")[0]
    for code in meta.get("manual_caption_langs", []):
        if code.split("-")[0] == lang:
            return code, False
    auto = meta.get("auto_caption_langs", [])
    for code in (f"{lang}-orig", lang):
        if code in auto:
            return code, True
    return None


def parse_json3(path: Path) -> list[dict]:
    segs = []
    for ev in json.loads(path.read_text()).get("events", []):
        text = "".join(s.get("utf8", "") for s in ev.get("segs") or []).replace("\n", " ").strip()
        if not text:
            continue
        start = ev.get("tStartMs", 0) / 1000
        segs.append({"start": round(start, 2),
                     "end": round(start + ev.get("dDurationMs", 0) / 1000, 2), "text": text})
    return segs


def try_captions(vid: str, d: Path, meta: dict) -> dict | None:
    if CaptionBreaker.tripped:
        return None
    pick = caption_lang(meta)
    if not pick:
        return None
    code, auto = pick
    flag = "--write-auto-subs" if auto else "--write-subs"
    p = ytdlp(["--skip-download", flag, "--sub-langs", code, "--sub-format", "json3",
               "-o", str(d / "subs.%(ext)s"), url(vid)], d / "captions.log")
    if p.returncode != 0:
        if "429" in p.stderr:
            CaptionBreaker.tripped = True
            log("  captions rate-limited (429); using whisper for the rest of this run")
        return None
    files = list(d.glob("subs.*.json3"))
    if not files:
        return None
    segs = parse_json3(files[0])
    for f in files:
        f.unlink()
    (d / "captions.log").unlink(missing_ok=True)
    return {"source": "auto-captions" if auto else "captions", "language": code, "segments": segs}


def download_audio(vid: str, d: Path) -> tuple[Path | None, float]:
    t = time.monotonic()
    for old in d.glob("audio.*"):
        old.unlink()
    p = ytdlp(["-f", "ba[acodec=opus]/ba", "-o", str(d / "audio.%(ext)s"), url(vid)],
              d / "audio.log")
    files = [f for f in d.glob("audio.*") if not f.name.endswith((".part", ".ytdl"))]
    if p.returncode != 0 or not files:
        return None, time.monotonic() - t
    (d / "audio.log").unlink(missing_ok=True)
    return files[0], time.monotonic() - t


def whisper(audio: Path) -> tuple[dict, float]:
    import mlx_whisper  # imported lazily: model load is slow and only needed on fallback
    t = time.monotonic()
    r = mlx_whisper.transcribe(str(audio), path_or_hf_repo=WHISPER_MODEL, verbose=None)
    segs = [{"start": round(s["start"], 2), "end": round(s["end"], 2), "text": s["text"].strip()}
            for s in r["segments"] if s["text"].strip()]
    return {"source": "whisper", "language": r.get("language"), "model": WHISPER_MODEL,
            "segments": segs}, time.monotonic() - t


def finish_transcript(vid: str, d: Path, meta: dict, tr: dict, **timing) -> None:
    words = sum(len(s["text"].split()) for s in tr["segments"])
    write_json(d / "transcript.json", {"id": vid, **tr, "words": words,
                                       "duration": meta.get("duration"), **timing,
                                       "created": now()})


def run_transcripts(vids: list[str], force: bool, captions: bool, workers: int) -> dict:
    stats = {"captions": 0, "auto-captions": 0, "whisper": 0, "none": 0, "failed": 0,
             "whisper_audio_s": 0.0, "whisper_wall_s": 0.0, "download_wall_s": 0.0}
    todo = []
    for vid in vids:
        d = CACHE / vid
        mp = d / "meta.json"
        if not mp.exists():
            stats["failed"] += 1
            continue
        tp = d / "transcript.json"
        if tp.exists() and not force:
            stats[json.loads(tp.read_text())["source"]] += 1
            continue
        meta = json.loads(mp.read_text())
        if meta.get("unavailable"):
            finish_transcript(vid, d, meta, {"source": "none", "reason": meta["unavailable"],
                                             "segments": []})
            stats["none"] += 1
            continue
        if captions and (tr := try_captions(vid, d, meta)):
            finish_transcript(vid, d, meta, tr)
            stats[tr["source"]] += 1
            log(f"  {vid}: {tr['source']} ({len(tr['segments'])} segments)")
            continue
        todo.append((vid, d, meta))

    if not todo:
        return stats
    log(f"whisper fallback for {len(todo)} videos (downloads x{workers}, transcription serial)")
    with ThreadPoolExecutor(workers) as pool:
        futures = [(vid, d, meta, pool.submit(download_audio, vid, d)) for vid, d, meta in todo]
        for i, (vid, d, meta, fut) in enumerate(futures, 1):
            audio, dl_s = fut.result()
            stats["download_wall_s"] += dl_s
            if not audio:
                log(f"  [{i}/{len(todo)}] {vid}: audio download failed (see cache/{vid}/audio.log)")
                stats["failed"] += 1
                continue
            try:
                tr, w_s = whisper(audio)
            except Exception as e:  # keep going; the video is retried next run
                (d / "whisper.log").write_text(repr(e))
                log(f"  [{i}/{len(todo)}] {vid}: whisper failed: {e!r}")
                stats["failed"] += 1
                continue
            finish_transcript(vid, d, meta, tr, download_s=round(dl_s, 1),
                              transcribe_s=round(w_s, 1))
            audio.unlink()
            dur = meta.get("duration") or 0
            stats["whisper"] += 1
            stats["whisper_audio_s"] += dur
            stats["whisper_wall_s"] += w_s
            log(f"  [{i}/{len(todo)}] {vid}: whisper {dur/60:.0f} min audio in {w_s:.0f}s "
                f"({dur / max(w_s, 1e-9):.0f}x realtime)")
    return stats


# ---------- main ----------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("file", nargs="?", type=Path, help="data file (default: --latest)")
    ap.add_argument("--latest", action="store_true", help="use the newest data file")
    ap.add_argument("--only", metavar="ID,ID", type=lambda s: s.split(","),
                    help="restrict to these video IDs (use --only=ID when an ID starts with -)")
    ap.add_argument("--stage", choices=["meta", "transcript"], help="run only this stage")
    ap.add_argument("--force", action="store_true", help="redo stages even if cached")
    ap.add_argument("--no-captions", action="store_true", help="skip captions, always whisper")
    ap.add_argument("--workers", type=int, default=3, help="parallel audio downloads")
    a = ap.parse_args()

    if not shutil.which("yt-dlp"):
        sys.exit("yt-dlp not found on PATH")
    src = a.file or latest_data_file()
    videos = load_videos(src)
    vids = [v["videoId"] for v in videos if not a.only or v["videoId"] in a.only]
    log(f"{src.name}: {len(vids)} videos")

    t0 = time.monotonic()
    meta_counts = {"ok": 0, "cached": 0, "unavailable": 0, "retry": 0}
    if a.stage in (None, "meta"):
        for i, vid in enumerate(vids, 1):
            d = CACHE / vid
            d.mkdir(parents=True, exist_ok=True)
            if (d / "meta.json").exists() and not a.force:
                meta_counts["cached"] += 1
                continue
            r = fetch_meta(vid, d)
            meta_counts[r] += 1
            log(f"[meta {i}/{len(vids)}] {vid}: {r}")
            time.sleep(1.5)  # be gentle; 429s come from bursts
        log(f"meta: {meta_counts}")

    if a.stage in (None, "transcript"):
        stats = run_transcripts(vids, a.force, not a.no_captions, a.workers)
        if stats["whisper_wall_s"]:
            stats["whisper_realtime_x"] = round(stats["whisper_audio_s"] / stats["whisper_wall_s"], 1)
        stats = {k: round(v, 1) if isinstance(v, float) else v for k, v in stats.items()}
        log(f"transcript: {stats}")
    log(f"total wall time: {time.monotonic() - t0:.0f}s")
    return 1 if meta_counts["retry"] else 0


if __name__ == "__main__":
    sys.exit(main())
