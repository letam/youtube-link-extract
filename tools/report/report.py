# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["mlx-whisper"]
# ///
"""Build detailed per-video reports from a recommendations data file.

Stages (each cached per video under cache/<videoId>/, skipped when present):
  meta        yt-dlp metadata, trimmed to the fields reports need -> meta.json
  transcript  captions if YouTube serves them, else audio + mlx-whisper -> transcript.json
  report      Claude (opus, high effort) summary in report.schema.json's shape -> report.json,
              rendered to <out>/<data-file>/<videoId>.md
  index       verdict-grouped index plus a cross-video overview from Claude
              -> <out>/<data-file>/index.md (skipped with --only)

Reports go to <out>, by default the sibling repo ../youtube-video-reports. When <out> is
a git repo, the run's folder and README are committed and pushed (--no-push to skip).

Meta and transcript run once over the videos of every file given, deduplicated; report and
index run per file.

Usage:
  uv run tools/report/report.py --latest
  uv run tools/report/report.py data/<file>.json --only=<id>,<id> --force
  uv run tools/report/report.py --latest 5 --stage meta,transcript --on-429 wait
"""

from __future__ import annotations

import argparse
import collections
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
                       r"has been removed|age-restricted|sign in to confirm your age|"
                       r"recording is not available", re.I)
RATE_LIMITED = re.compile(r"\b429\b|too many requests|rate.?limit", re.I)
PACE_S = 1.5  # pause between yt-dlp calls; 429s come from bursts
BACKOFF_S = [60, 120, 300, 600, 1200]  # waits on consecutive 429s before giving up for the run
STAGES = ["meta", "transcript", "report", "index"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(msg, flush=True)


def write_json(path: Path, obj) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2))
    tmp.replace(path)


# ---------- input ----------

def run_key(p: Path):
    """Sort key for data files and report folders: date, then run number."""
    m = re.search(r"(\d{4}-\d{2}-\d{2})(?:_(\d+))?", p.name)
    return (m.group(1), int(m.group(2) or 0), p.name) if m else ("", 0, p.name)


def latest_data_files(n: int) -> list[Path]:
    return sorted(DATA.glob("*.json"), key=run_key, reverse=True)[:n]


# Pasting the extractor's clipboard JSON into a terminal can append the kitty keyboard
# protocol's key-release report for Cmd+V (ESC[118;1:3u); every data file up to
# 2026-11-29 had one, and some broke parsing. Those are cleaned; strip any new ones.
TERMINAL_ESCAPE = re.compile(r"\x1b\[[0-9;:?]*[A-Za-z~]")


def load_videos(path: Path) -> list[dict]:
    d = json.loads(TERMINAL_ESCAPE.sub("", path.read_text()), strict=False)  # tolerate raw control chars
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


class RateLimit:
    """Backoff on consecutive 429s, shared by the meta and caption stages (one IP, one limit)."""
    strikes = 0

    @classmethod
    def ok(cls) -> None:
        cls.strikes = 0

    @classmethod
    def wait(cls, what: str) -> bool:
        """Sleep before a retry; False once the schedule is used up (give up for this run)."""
        if cls.strikes >= len(BACKOFF_S):
            return False
        s = BACKOFF_S[cls.strikes]
        cls.strikes += 1
        log(f"  {what} rate-limited (429); waiting {s}s [{cls.strikes}/{len(BACKOFF_S)}]")
        time.sleep(s)
        return True


# ---------- stage: meta ----------

def fetch_meta(vid: str, d: Path) -> str:
    """Returns 'ok', 'unavailable' (cached as permanent), 'rate-limited' or 'retry'."""
    p = ytdlp(["-J", "--skip-download", url(vid)], d / "meta.log")
    if p.returncode != 0:
        err = p.stderr.strip().splitlines()[-1] if p.stderr.strip() else "yt-dlp failed"
        if PERMANENT.search(p.stderr):
            write_json(d / "meta.json", {"id": vid, "unavailable": err, "fetched": now()})
            return "unavailable"
        if RATE_LIMITED.search(p.stderr):
            return "rate-limited"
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
    """Once captions stay rate-limited (at once with --on-429 whisper, after the backoff
    schedule with wait), stop trying captions for this run."""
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


def try_captions(vid: str, d: Path, code: str, auto: bool) -> dict | str | None:
    """The transcript, 'rate-limited', or None if captions could not be had."""
    flag = "--write-auto-subs" if auto else "--write-subs"
    p = ytdlp(["--skip-download", flag, "--sub-langs", code, "--sub-format", "json3",
               "-o", str(d / "subs.%(ext)s"), url(vid)], d / "captions.log")
    if p.returncode != 0:
        return "rate-limited" if RATE_LIMITED.search(p.stderr) else None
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


# mlx-whisper builds the spectrogram of its whole input at once, so peak memory grows with
# length (4 GB at 1 h, 8 GB at 2.3 h); transcribing in pieces of this size caps it.
WHISPER_CHUNK_S = 3600


def whisper(audio: Path) -> tuple[dict, float]:
    import mlx.core as mx
    import mlx_whisper  # imported lazily: model load is slow and only needed on fallback
    from mlx_whisper.audio import SAMPLE_RATE, load_audio
    t = time.monotonic()
    mx.reset_peak_memory()
    samples, step = load_audio(str(audio)), WHISPER_CHUNK_S * SAMPLE_RATE
    segs, language, offset = [], None, 0
    while offset < len(samples):
        try:
            # language: detected on the first piece, then held so later pieces can't drift
            r = mlx_whisper.transcribe(samples[offset:offset + step], verbose=None,
                                       path_or_hf_repo=WHISPER_MODEL, language=language)
        finally:
            # MLX keeps freed GPU buffers cached; across long videos that grew past 12 GB
            # and the run was killed for memory pressure (2026-12-06), so release them.
            mx.clear_cache()
        language = language or r.get("language")
        keep, advance = r["segments"], len(samples)
        if offset + step < len(samples):
            # A cut mid-sentence makes whisper invent words near the end of a piece: keep
            # segments ending 30 s before the cut, and start the next piece where they end.
            keep = [s for s in keep if s["end"] <= WHISPER_CHUNK_S - 30]
            advance = int(max(keep[-1]["end"] if keep else 0, WHISPER_CHUNK_S / 2) * SAMPLE_RATE)
        base = offset / SAMPLE_RATE
        segs += [{"start": round(base + s["start"], 2), "end": round(base + s["end"], 2),
                  "text": s["text"].strip()} for s in keep if s["text"].strip()]
        offset += advance
    return {"source": "whisper", "language": language, "model": WHISPER_MODEL,
            "peak_gb": round(mx.get_peak_memory() / 2**30, 1),
            "segments": segs}, time.monotonic() - t


def finish_transcript(vid: str, d: Path, meta: dict, tr: dict, **timing) -> None:
    words = sum(len(s["text"].split()) for s in tr["segments"])
    write_json(d / "transcript.json", {"id": vid, **tr, "words": words,
                                       "duration": meta.get("duration"), **timing,
                                       "created": now()})


def captions_for(vid: str, d: Path, code: str, auto: bool, on_429: str) -> dict | None:
    """Captions with 429 handling: back off and retry (wait), or trip the breaker."""
    while (tr := try_captions(vid, d, code, auto)) == "rate-limited":
        if on_429 == "wait" and RateLimit.wait("captions"):
            continue
        CaptionBreaker.tripped = True
        log("  captions rate-limited (429); " + (
            "leaving captioned videos for the next run" if on_429 == "wait"
            else "using whisper for the rest of this run"))
        return None
    time.sleep(PACE_S)
    if tr:
        RateLimit.ok()
    return tr


def run_transcripts(vids: list[str], force: bool, captions: bool, workers: int,
                    on_429: str) -> dict:
    stats = {"captions": 0, "auto-captions": 0, "whisper": 0, "none": 0, "no meta": 0,
             "deferred": 0, "failed": 0,
             "whisper_audio_s": 0.0, "whisper_wall_s": 0.0, "download_wall_s": 0.0}
    todo = []
    for vid in vids:
        d = CACHE / vid
        mp = d / "meta.json"
        if not mp.exists():
            stats["no meta"] += 1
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
        pick = caption_lang(meta) if captions else None
        if pick and not CaptionBreaker.tripped and (tr := captions_for(vid, d, *pick, on_429)):
            finish_transcript(vid, d, meta, tr)
            stats[tr["source"]] += 1
            log(f"  {vid}: {tr['source']} ({len(tr['segments'])} segments)")
            continue
        if pick and CaptionBreaker.tripped and on_429 == "wait":
            stats["deferred"] += 1  # has captions; a later run fetches them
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
                f"({dur / max(w_s, 1e-9):.0f}x realtime, peak {tr['peak_gb']} GB)")
    return stats


# ---------- stage: report ----------

HERE = Path(__file__).resolve().parent
REPORTS = ROOT.parent / "youtube-video-reports"  # separate repo; override with --out
MODEL, EFFORT = "opus", "high"
# Replaces Claude Code's default system prompt; with no tools, MCP servers, settings or
# CLAUDE.md, a call carries ~1K tokens of overhead instead of ~21K.
SYSTEM_PROMPT = "You write careful, plain-spoken reports from material the user supplies."


def run_claude(prompt: str, cwd: Path, schema: Path | None = None) -> dict | str:
    """One isolated `claude -p` call. Returns its JSON result, or an error string
    (details in cwd/claude.log)."""
    cmd = ["claude", "-p", "--model", MODEL, "--effort", EFFORT, "--tools", "",
           "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
           "--disable-slash-commands", "--system-prompt", SYSTEM_PROMPT, "--output-format", "json"]
    if schema:
        cmd += ["--json-schema", schema.read_text()]
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=900,
                           cwd=cwd)
    except subprocess.TimeoutExpired:
        return "claude timed out after 900s"
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError:
        out = None
    if p.returncode != 0 or not out or out.get("is_error"):
        (cwd / "claude.log").write_text(p.stdout + "\n" + p.stderr)
        detail = str(out.get("result") or "") if out else (p.stderr or p.stdout)
        return f"claude exited {p.returncode}: {' '.join(detail.split())[:200]}"
    (cwd / "claude.log").unlink(missing_ok=True)
    return out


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
        f"- Duration: {ts(meta.get('duration') or 0)} ({meta.get('duration') or 0} s; every "
        f"timestamp in the report falls within 0–{meta.get('duration') or 0} s)",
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


# `claude -p` runs on the logged-in Claude plan; once its usage limit is reached every
# call fails until the reset, so stop the stage and leave the rest for a later run.
USAGE_LIMIT = re.compile(r"usage limit|hit your [\w -]*limit|limit reached|out of usage|limit will reset", re.I)


class UsageLimit:
    hit = False


def write_with_claude(prompt: str, d: Path) -> dict | str:
    """Returns the report, schema-checked by the CLI, or an error string."""
    out = run_claude(prompt, d, HERE / "report.schema.json")
    if isinstance(out, str):
        return out
    if not isinstance(r := out.get("structured_output"), dict):
        return "no structured output"
    return {"model": next(iter(out.get("modelUsage") or {}), MODEL), "effort": EFFORT,
            "cost_usd": round(out.get("total_cost_usd") or 0, 4), **r}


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
    retry_note = ""
    for attempt in (1, 2):
        if UsageLimit.hit:
            return "deferred"
        r = write_with_claude(prompt + retry_note, d)
        if isinstance(r, str) and USAGE_LIMIT.search(r):
            if not UsageLimit.hit:
                log(f"  Claude usage limit reached ({r}); leaving the rest for a later run")
            UsageLimit.hit = True
            return "deferred"
        problems = [r] if isinstance(r, str) else check_report(r, meta.get("duration") or 0)
        if not problems:
            break
        log(f"  {vid}: attempt {attempt} rejected: {'; '.join(problems[:3])}")
        if not isinstance(r, str):  # tell the retry what was wrong with its first answer
            retry_note = ("\n\n## Correction\n\nA previous answer was rejected: "
                          + "; ".join(problems) + ". Recheck every timestamp against the "
                          "transcript's markers.")
    else:
        return "failed"
    write_json(rp, {"id": vid, "transcript_source": tr["source"],
                    "seconds": round(time.monotonic() - t), "created": now(), **r})
    return "ok"


def verdict_rating(v: dict) -> str:
    """Watch/skim/skip from the model's scores; thresholds live here, not in the prompt."""
    total = v["substance"] + v["originality"] + v["beyond_report"]
    if v["substance"] <= 2 or total <= 6:
        return "skip"
    # Calibrated on 2026-11-29_01 (39 videos): beyond_report rarely exceeds 2, so >= 11
    # left a single watch; >= 10 picks the six with strong substance or first-hand material.
    if total >= 10 or (v["substance"] >= 4 and v["beyond_report"] >= 4):
        return "watch"
    return "skim"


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
    out += ["", f"**Verdict: {verdict_rating(v).capitalize()}.** {v['reason']} "
                f"<sub>(substance {v['substance']} · originality {v['originality']} · "
                f"beyond this report {v['beyond_report']}, out of 5)</sub>"]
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
    log(f"report: {counts}")
    return counts


def render_all(src: Path, entries: list[dict], out_root: Path) -> None:
    out_dir = out_root / src.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    for e, meta, r in load_reports(entries):
        (out_dir / f"{e['videoId']}.md").write_text(render_md(e, meta, r))


# ---------- stage: index ----------

def load_reports(entries: list[dict]) -> list[tuple[dict, dict, dict | None]]:
    out = []
    for e in entries:
        d = CACHE / e["videoId"]
        if not (d / "meta.json").exists():
            continue
        rp = d / "report.json"
        out.append((e, json.loads((d / "meta.json").read_text()),
                    json.loads(rp.read_text()) if rp.exists() else None))
    return out


def batch_counts(compact: list[dict]) -> dict:
    """Numbers the overview may cite; models miscount over dozens of reports."""
    c = collections.Counter
    verdict = c(x["verdict"] for x in compact)
    return {
        "videos": len(compact),
        "verdict": dict(verdict),
        "format": dict(c(x["format"] for x in compact).most_common()),
        "excerpts_or_compilations": sum(bool(x["excerpt_of"]) or x["format"] == "compilation"
                                        for x in compact),
        "compilations_rated_skip": sum(x["format"] == "compilation" and x["verdict"] == "skip"
                                       for x in compact),
        "title_delivery": dict(c(x["title_delivery"]["rating"] for x in compact)),
        "videos_per_topic": dict(c(t for x in compact for t in x["topics"]).most_common()),
        "videos_tagged_ai_or_coding": sum(bool({"ai", "coding"} & set(x["topics"]))
                                          for x in compact),
        "channels_with_several_videos": {k: v for k, v in
                                         c(x["channel"] for x in compact).most_common() if v > 1},
        "minutes_by_verdict": {k: sum(x["minutes"] for x in compact if x["verdict"] == k)
                               for k in verdict},
        "skips_under_15_min": sum(x["verdict"] == "skip" and x["minutes"] < 15 for x in compact),
    }


def write_overview(src: Path, rows: list, force: bool) -> str | None:
    """Cross-video overview from Claude; cached next to the per-video caches."""
    path = CACHE / f"{src.stem}.overview.md"
    if path.exists() and not force:
        return path.read_text().strip()
    compact = [{"id": e["videoId"], "title": m["title"], "channel": m["channel"],
                "minutes": round((m.get("duration") or 0) / 60), "format": r["format"],
                "topics": r["topics"], "verdict": verdict_rating(r["verdict"]),
                "verdict_reason": r["verdict"]["reason"], "title_delivery": r["title_delivery"],
                "excerpt_of": r["excerpt_of"], "tldr": r["tldr"],
                "best_segment": r["best_segment"] and {**r["best_segment"],
                                                       "start": ts(r["best_segment"]["start"]),
                                                       "end": ts(r["best_segment"]["end"])},
                "key_points": [k["point"] for k in r["key_points"]]}
               for e, m, r in rows if r]
    prompt = ((HERE / "overview-prompt.md").read_text()
              .replace("{count}", str(len(compact)))
              .replace("{counts}", json.dumps(batch_counts(compact), ensure_ascii=False, indent=1))
              .replace("{reports}", json.dumps(compact, ensure_ascii=False, indent=1)))
    out = run_claude(prompt, CACHE)
    if isinstance(out, str) or not (text := (out.get("result") or "").strip()):
        log(f"  overview: {out if isinstance(out, str) else 'empty reply'}")
        return None
    ids = {e["videoId"] for e, _, _ in rows}
    if bad := set(re.findall(r"\]\(([\w-]+)\.md\)", text)) - ids:
        log(f"  overview: links to unknown videos {sorted(bad)}; not saved")
        return None
    path.write_text(text + "\n")
    return text


def write_index(src: Path, entries: list[dict], force: bool, out_root: Path) -> None:
    rows = load_reports(entries)
    out_dir = out_root / src.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    groups: dict[str, list] = {"watch": [], "skim": [], "skip": [], "none": []}
    for row in rows:
        groups[verdict_rating(row[2]["verdict"]) if row[2] else "none"].append(row)
    for g in groups.values():
        g.sort(key=lambda row: -sum(row[2]["verdict"][k] for k in
                                    ("substance", "originality", "beyond_report"))
               if row[2] else 0)
    hours = sum(m.get("duration") or 0 for _, m, _ in rows) / 3600
    watch_min = sum(m.get("duration") or 0 for _, m, _ in groups["watch"]) / 60

    def item(e, m, r, short=False) -> list[str]:
        vid = e["videoId"]
        head = (f"- **[{m['title']}]({vid}.md)** · {m['channel']} · {ts(m.get('duration') or 0)}"
                f" · {', '.join(r['topics'])}")
        if short:
            return [head, f"  {r['verdict']['reason']}"]
        lines = [head, f"  {r['tldr']}"]
        if b := r["best_segment"]:
            seg = link(vid, b["start"], f"{ts(b['start'])}–{ts(b['end'])}")
            lines.append(f"  Best segment: {seg}")
        return lines

    out = [f"# Video reports: {src.stem}", "",
           f"{len(rows)} videos, {hours:.1f} hours · {len(groups['watch'])} watch "
           f"({watch_min:.0f} min) · {len(groups['skim'])} skim · {len(groups['skip'])} skip"
           + (f" · {len(groups['none'])} without a transcript" if groups["none"] else ""), "",
           "Verdicts come from three 1–5 scores per video (substance, originality, and what "
           "watching adds beyond the report). Each title links to its full report."]
    if overview := write_overview(src, rows, force):
        out += ["", overview]
    for name, title, short in (("watch", "Watch", False), ("skim", "Skim", False),
                               ("skip", "Skip: the report is enough", True)):
        if groups[name]:
            out += ["", f"## {title}", ""]
            for row in groups[name]:
                out += item(*row, short=short)
    if groups["none"]:
        out += ["", "## No transcript", ""]
        out += [f"- **[{m.get('title') or e['title']}]({e['videoId']}.md)** · "
                f"{(e.get('channel') or {}).get('name')} · {e.get('duration')}"
                for e, m, _ in groups["none"]]
    (out_dir / "index.md").write_text("\n".join(out) + "\n")
    log(f"index: {out_dir / 'index.md'}")
    update_readme_runs(out_root)


RUNS_START, RUNS_END = "<!-- runs:start -->", "<!-- runs:end -->"


def update_readme_runs(out_root: Path) -> None:
    """List every run's index, newest first, between the markers in <out>/README.md,
    so the repo's front page (e.g. in the GitHub app) links straight to the latest run."""
    readme = out_root / "README.md"
    if not readme.exists() or RUNS_START not in (text := readme.read_text()):
        return
    lines = [RUNS_START]
    for d in sorted((p.parent for p in out_root.glob("*/index.md")), key=run_key, reverse=True):
        summary = (d / "index.md").read_text().split("\n")[2]  # the counts line
        lines.append(f"- [{d.name}]({d.name}/index.md): {summary}")
    lines.append(RUNS_END)
    head, rest = text.split(RUNS_START, 1)
    readme.write_text(head + "\n".join(lines) + rest.split(RUNS_END, 1)[1])


def publish(src: Path, out_root: Path) -> None:
    """Commit this run's folder and the README in <out> and push, so the reports show up
    on GitHub (and the phone) without a manual step. Warns rather than fails: the
    reports are already written locally."""
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(out_root), *args], capture_output=True, text=True)

    if git("rev-parse", "--is-inside-work-tree").returncode:
        return
    paths = [p for p in (src.stem, "README.md") if (out_root / p).exists()]
    git("add", "-A", "--", *paths)
    if not git("diff", "--cached", "--quiet", "--", *paths).returncode:
        log("publish: no changes")
        return
    if (r := git("commit", "-q", "-m", f"data: add reports ({src.stem})", "--", *paths)).returncode:
        log(f"publish: commit failed: {r.stderr.strip()}")
        return
    if (r := git("push", "-q")).returncode:
        log(f"publish: committed but push failed: {r.stderr.strip()}")
        return
    log("publish: committed and pushed")


# ---------- main ----------

def stage_list(s: str) -> list[str]:
    stages = s.split(",")
    if bad := [x for x in stages if x not in STAGES]:
        raise argparse.ArgumentTypeError(f"unknown stage {bad[0]!r}; choose from {STAGES}")
    return stages


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("files", nargs="*", type=Path, help="data files (default: --latest)")
    ap.add_argument("--latest", metavar="N", type=int, nargs="?", const=1,
                    help="use the newest N data files (default 1)")
    ap.add_argument("--only", metavar="ID,ID", type=lambda s: s.split(","),
                    help="restrict to these video IDs (use --only=ID when an ID starts with -)")
    ap.add_argument("--stage", metavar="STAGE,STAGE", type=stage_list, default=STAGES,
                    help=f"run only these stages, of {','.join(STAGES)}")
    ap.add_argument("--force", action="store_true", help="redo stages even if cached")
    ap.add_argument("--no-captions", action="store_true", help="skip captions, always whisper")
    ap.add_argument("--on-429", choices=["whisper", "wait"], default="whisper",
                    help="when captions are rate-limited: whisper the rest of the run (default),\n"
                         "or back off and retry, leaving captioned videos for the next run\n"
                         "if the limit persists (for big batches: whisper runs ~25x realtime)")
    ap.add_argument("--workers", type=int, default=3, help="parallel audio downloads")
    ap.add_argument("--out", type=Path, default=REPORTS,
                    help=f"directory for rendered reports (default: {REPORTS})")
    ap.add_argument("--report-workers", type=int, default=4, help="parallel Claude runs")
    ap.add_argument("--no-push", action="store_true",
                    help="don't commit and push <out> when it is a git repo")
    a = ap.parse_args()
    if a.files and a.latest:
        ap.error("give data files or --latest, not both")

    out_dir = a.out.expanduser().resolve()
    if not shutil.which("yt-dlp"):
        sys.exit("yt-dlp not found on PATH")
    srcs = a.files or latest_data_files(a.latest or 1)
    per_file: dict[Path, list[dict]] = {}
    vids: list[str] = []  # every selected video once, in file order
    for src in srcs:
        per_file[src] = [v for v in load_videos(src) if not a.only or v["videoId"] in a.only]
        log(f"{src.name}: {len(per_file[src])} videos")
        vids += [v["videoId"] for v in per_file[src]]
    vids = list(dict.fromkeys(vids))
    if len(srcs) > 1:
        log(f"{len(vids)} unique videos across {len(srcs)} files")

    t0 = time.monotonic()
    meta_counts = {"ok": 0, "cached": 0, "unavailable": 0, "retry": 0}
    if "meta" in a.stage:
        for i, vid in enumerate(vids, 1):
            d = CACHE / vid
            d.mkdir(parents=True, exist_ok=True)
            if (d / "meta.json").exists() and not a.force:
                meta_counts["cached"] += 1
                continue
            while (r := fetch_meta(vid, d)) == "rate-limited" and RateLimit.wait("meta"):
                pass
            if r == "rate-limited":
                left = sum(not (CACHE / v / "meta.json").exists() for v in vids[i - 1:])
                meta_counts["retry"] += left
                log(f"meta: still rate-limited; stopping with {left} left for the next run")
                break
            if r == "ok":
                RateLimit.ok()
            meta_counts[r] += 1
            log(f"[meta {i}/{len(vids)}] {vid}: {r}")
            time.sleep(PACE_S)
        log(f"meta: {meta_counts}")

    pending = meta_counts["retry"]
    if "transcript" in a.stage:
        stats = run_transcripts(vids, a.force, not a.no_captions, a.workers, a.on_429)
        if stats["whisper_wall_s"]:
            stats["whisper_realtime_x"] = round(stats["whisper_audio_s"] / stats["whisper_wall_s"], 1)
        stats = {k: round(v, 1) if isinstance(v, float) else v for k, v in stats.items()}
        log(f"transcript: {stats}")
        # "no meta" already counts this run's meta retries
        pending = stats["no meta"] + stats["deferred"] + stats["failed"]

    failed = False
    for src, entries in per_file.items():
        if "report" in a.stage:
            if not shutil.which("claude"):
                sys.exit("claude not found on PATH")
            counts = run_reports(src, entries, a.force, a.report_workers)
            failed |= bool(counts.get("failed"))
            pending += counts.get("deferred", 0)
            if counts.get("failed") or counts.get("deferred"):
                continue  # an index missing reports would mislead; a rerun completes it
        if {"report", "index"} & set(a.stage):
            render_all(src, entries, out_dir)
            if not a.only:  # an index of a subset would be misleading
                if not shutil.which("claude"):
                    sys.exit("claude not found on PATH")
                write_index(src, entries, a.force and "index" in a.stage, out_dir)
            if not a.no_push:
                publish(src, out_dir)
    log(f"total wall time: {time.monotonic() - t0:.0f}s")
    if pending:
        log(f"{pending} videos still need meta, a transcript or a report; rerun the same command")
    return 1 if failed or pending else 0


if __name__ == "__main__":
    sys.exit(main())
