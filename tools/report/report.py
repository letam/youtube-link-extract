# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["mlx-whisper"]
# ///
"""Build detailed per-video reports from a recommendations data file.

Stages (each cached per video under cache/<videoId>/, skipped when present):
  meta        yt-dlp metadata, trimmed to the fields reports need -> meta.json
  transcript  captions if YouTube serves them, else audio + mlx-whisper -> transcript.json
  report      Codex (gpt-6.1-sol) summary in report.schema.json's shape -> report.json,
              rendered to reports/<data-file>/<videoId>.md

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


# ---------- stage: report ----------

HERE = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
CODEX_MODEL, CODEX_EFFORT = "gpt-6.1-sol", "medium"


def ts(s: float) -> str:
    s = int(s)
    h, m, sec = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02}:{sec:02}" if h else f"{m}:{sec:02}"


def chunk_transcript(segments: list[dict], every: float = 30) -> str:
    """One line per ~30s of speech, prefixed with its start time; keeps the prompt compact."""
    lines, start, buf = [], None, []
    for s in segments:
        if start is None:
            start = s["start"]
        buf.append(s["text"])
        if s["start"] - start >= every:
            lines.append(f"[{ts(start)}] {' '.join(buf)}")
            start, buf = None, []
    if buf:
        lines.append(f"[{ts(start)}] {' '.join(buf)}")
    return "\n".join(lines)


def metadata_block(meta: dict) -> str:
    d = meta.get("upload_date") or ""
    rows = [
        f"- Title: {meta.get('title')}",
        f"- Channel: {meta.get('channel')}",
        f"- Uploaded: {d[:4]}-{d[4:6]}-{d[6:]}" if d else "- Uploaded: unknown",
        f"- Duration: {ts(meta.get('duration') or 0)}",
        f"- Views / likes / comments: {meta.get('view_count')} / {meta.get('like_count')} / "
        f"{meta.get('comment_count')}",
        f"- Tags: {', '.join(meta.get('tags') or []) or 'none'}",
    ]
    if meta.get("chapters"):
        rows.append("- Chapters: " + "; ".join(f"{ts(c['start_time'])} {c['title']}"
                                               for c in meta["chapters"]))
    desc = (meta.get("description") or "").strip()
    if len(desc) > 3000:
        desc = desc[:3000] + " […]"
    return "\n".join(rows) + f"\n\nDescription:\n\n{desc or '(none)'}"


def run_codex(prompt: str, d: Path) -> dict | str:
    """Returns the parsed report, or an error string."""
    out = d / "report.raw.json"
    out.unlink(missing_ok=True)
    try:
        p = subprocess.run(
            ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only",
             "-C", str(d), "-m", CODEX_MODEL, "-c", f"model_reasoning_effort={CODEX_EFFORT}",
             "--output-schema", str(HERE / "report.schema.json"), "-o", str(out), "-"],
            input=prompt, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return "codex timed out after 900s"
    if p.returncode != 0 or not out.exists():
        (d / "report.log").write_text(p.stdout + "\n" + p.stderr)
        return f"codex exited {p.returncode}"
    try:
        return json.loads(out.read_text())
    except json.JSONDecodeError as e:
        return f"invalid JSON: {e}"
    finally:
        out.unlink(missing_ok=True)


def check_report(r: dict, duration: int) -> list[str]:
    """Problems the schema can't catch; any problem triggers one retry."""
    limit = duration + 5
    times = [x["t"] for k in ("key_points", "claims", "quotes") for x in r[k]]
    if b := r.get("best_segment"):
        times += [b["start"], b["end"]]
    problems = [f"timestamp {t}s outside 0–{duration}s" for t in times if not 0 <= t <= limit]
    if not r["key_points"]:
        problems.append("no key points")
    return problems


def make_report(vid: str, force: bool) -> str:
    d = CACHE / vid
    rp = d / "report.json"
    if rp.exists() and not force:
        return "cached"
    tp, mp = d / "transcript.json", d / "meta.json"
    if not tp.exists():
        return "no transcript yet"
    tr, meta = json.loads(tp.read_text()), json.loads(mp.read_text())
    if tr["source"] == "none":
        return "skipped (no transcript)"
    prompt = ((HERE / "prompt.md").read_text()
              .replace("{metadata}", metadata_block(meta))
              .replace("{source}", tr["source"])
              .replace("{transcript}", chunk_transcript(tr["segments"])))
    t = time.monotonic()
    for attempt in (1, 2):
        r = run_codex(prompt, d)
        problems = [r] if isinstance(r, str) else check_report(r, meta.get("duration") or 0)
        if not problems:
            break
        log(f"  {vid}: attempt {attempt} rejected: {'; '.join(problems[:3])}")
    else:
        return "failed"
    write_json(rp, {"id": vid, "model": CODEX_MODEL, "effort": CODEX_EFFORT,
                    "transcript_source": tr["source"], "seconds": round(time.monotonic() - t),
                    "created": now(), **r})
    (d / "report.log").unlink(missing_ok=True)
    return "ok"


def link(vid: str, t: int | None, label: str | None = None) -> str:
    """Markdown link to the video, at time t in seconds when given."""
    at = f"&t={int(t)}s" if t is not None else ""
    return f"[{label or ts(t or 0)}](https://www.youtube.com/watch?v={vid}{at})"


def render_md(entry: dict, meta: dict, r: dict | None) -> str:
    vid = entry["videoId"]
    title = meta.get("title") or entry.get("title")
    channel = meta.get("channel") or (entry.get("channel") or {}).get("name")
    if meta.get("unavailable") or r is None:
        reason = meta.get("unavailable") or "no report generated"
        reason = re.sub(r"^ERROR: \[\w+\] [\w-]+: ", "", reason)  # yt-dlp's prefix
        return (f"# {title}\n\n**{channel}** · {entry.get('duration')} · {link(vid, None, 'YouTube')}"
                f"\n\nNo report: {reason}\n")

    up = meta.get("upload_date") or ""
    stats = " · ".join(x for x in [
        f"**{channel}**", ts(meta.get("duration") or 0),
        f"uploaded {up[:4]}-{up[4:6]}-{up[6:]}" if up else "",
        f"{meta['view_count']:,} views" if meta.get("view_count") is not None else "",
        f"{meta['like_count']:,} likes" if meta.get("like_count") is not None else "",
        link(vid, None, "YouTube")] if x)
    who = ", ".join(f"{s['name']} ({s['role']})" for s in r["speakers"])
    tags = " · ".join(x for x in [r["format"].capitalize(), ", ".join(r["topics"]), who] if x)

    out = [f"# {title}", "", stats, "", tags]
    if r["excerpt_of"]:
        out += ["", f"Excerpt of: {r['excerpt_of']}"]
    v = r["verdict"]
    out += ["", f"**Verdict: {v['rating'].capitalize()}.** {v['reason']}"]
    if b := r["best_segment"]:
        out += ["", f"**Best segment:** {link(vid, b['start'], f'{ts(b['start'])}–{ts(b['end'])}')}."
                    f" {b['why']}"]
    td = r["title_delivery"]
    label = {"delivers": "Title delivers", "partly": "Title partly delivers",
             "misleading": "Title misleads"}[td["rating"]]
    out += ["", f"**{label}.** {td['note']}"]
    out += ["", "## TL;DR", "", r["tldr"], "", "## Key points", ""]
    out += [f"- {link(vid, k['t'])} {k['point']}" for k in r["key_points"]]
    if r["claims"]:
        out += ["", "## Claims", ""]
        out += [f"- {link(vid, c['t'])} {c['claim']} *({c['basis']})*" for c in r["claims"]]
    if r["quotes"]:
        out += ["", "## Quotes", ""]
        for q in r["quotes"]:
            out += [f"> {q['quote']}", ">", f"> — {q['speaker']}, {link(vid, q['t'])}", ""]
        out.pop()
    if r["takeaways"]:
        out += ["", "## Takeaways", ""] + [f"- {t}" for t in r["takeaways"]]
    if meta.get("chapters"):
        out += ["", "## Chapters (from the uploader)", ""]
        out += [f"- {link(vid, c['start_time'])} {c['title']}" for c in meta["chapters"]]
    out += ["", "---", "", f"<sub>Transcript: {r['transcript_source']} · report: {r['model']} "
                          f"({r['effort']}) · {r['created'][:10]}</sub>", ""]
    return "\n".join(out)


def run_reports(src: Path, entries: list[dict], force: bool, workers: int) -> dict:
    counts: dict[str, int] = {}
    with ThreadPoolExecutor(workers) as pool:
        futs = {pool.submit(make_report, e["videoId"], force): e for e in entries}
        for i, (fut, e) in enumerate(futs.items(), 1):
            r = fut.result()
            counts[r] = counts.get(r, 0) + 1
            if r != "cached":
                log(f"[report {i}/{len(entries)}] {e['videoId']}: {r}")
    out_dir = REPORTS / src.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    for e in entries:
        d = CACHE / e["videoId"]
        if not (d / "meta.json").exists():
            continue
        meta = json.loads((d / "meta.json").read_text())
        rp = d / "report.json"
        r = json.loads(rp.read_text()) if rp.exists() else None
        (out_dir / f"{e['videoId']}.md").write_text(render_md(e, meta, r))
    log(f"report: {counts} -> {out_dir.relative_to(ROOT)}/")
    return counts


# ---------- main ----------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("file", nargs="?", type=Path, help="data file (default: --latest)")
    ap.add_argument("--latest", action="store_true", help="use the newest data file")
    ap.add_argument("--only", metavar="ID,ID", type=lambda s: s.split(","),
                    help="restrict to these video IDs (use --only=ID when an ID starts with -)")
    ap.add_argument("--stage", choices=["meta", "transcript", "report"], help="run only this stage")
    ap.add_argument("--force", action="store_true", help="redo stages even if cached")
    ap.add_argument("--no-captions", action="store_true", help="skip captions, always whisper")
    ap.add_argument("--workers", type=int, default=3, help="parallel audio downloads")
    ap.add_argument("--report-workers", type=int, default=4, help="parallel Codex runs")
    a = ap.parse_args()

    if not shutil.which("yt-dlp"):
        sys.exit("yt-dlp not found on PATH")
    src = a.file or latest_data_file()
    videos = load_videos(src)
    entries = [v for v in videos if not a.only or v["videoId"] in a.only]
    vids = [v["videoId"] for v in entries]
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

    if a.stage in (None, "report"):
        if not shutil.which("codex"):
            sys.exit("codex not found on PATH")
        counts = run_reports(src, entries, a.force, a.report_workers)
        if counts.get("failed"):
            return 1
    log(f"total wall time: {time.monotonic() - t0:.0f}s")
    return 1 if meta_counts["retry"] else 0


if __name__ == "__main__":
    sys.exit(main())
