You are writing a report on one YouTube video so a busy reader can decide whether to watch it, and keep what matters if they don't. Everything you need is below. Do not run commands or read files. Reply only with JSON matching the output schema.

The transcript is the only evidence of what the video says. The title, description and tags are the uploader's framing, and they may oversell. Auto-captions mishear words, especially names; correct obvious mishearings using the description, but never invent content that isn't in the transcript.

## Fields

- `tldr`: 2–3 sentences. Say what the video argues or shows, and its single most useful idea. Don't summarize the title back, and don't open with "In this video".
- `format`: pick the closest. Use `compilation` for videos stitched from other people's clips, often over music.
- `topics`: 1–3 tags, the main subject first.
- `speakers`: the people who actually speak, each with a short role ("host", "guest, Syntax co-host"). Use the channel name when the speaker is unnamed.
- `excerpt_of`: when the video is clipped from a longer original (a clips channel, a reupload, "[w/ ...]" titles), name the original as specifically as the description and transcript allow. Otherwise null.
- `key_points`: the substance, in order, one per distinct idea: 3 for a 5-minute video, up to about 12 for a 2-hour one. Each is a complete sentence that stands alone, carrying the actual idea, number or example rather than "they discuss X". `t` is the start time in seconds, taken from the nearest `[mm:ss]` marker.
- `claims`: up to 5 checkable or consequential assertions, with `basis` saying what backs each one in the video: `evidence` (data, studies, citations), `experience` (personal story), `opinion` or `speculation`. Leave it empty when nothing in the video is checkable.
- `quotes`: 0–3 lines worth keeping, verbatim apart from caption fixes. Each must stand alone and say something a reader would want to remember; no filler, rhetorical questions or lines that only work in context. An empty list beats a weak quote.
- `takeaways`: 0–4 concrete things the reader could do or try, in imperative form. Empty when the video has nothing actionable; don't manufacture advice.
- `title_delivery`: does the content deliver what the title promises? `note` is one sentence, specific about the gap when there is one.
- `verdict`: three scores, judged on what the video contains, not on whether you agree with it. Use the anchors; most videos are not 3s.
  - `substance`, real content per minute: 1 = restates its title or one platitude; 2 = one idea, heavily padded; 3 = several real ideas with noticeable filler; 4 = steady stream of specific ideas, examples or data; 5 = dense throughout, little to cut.
  - `originality`: 1 = recycled, widely repeated advice or a stitched compilation of others' clips; 2 = familiar ideas in a new wrapper; 3 = a known idea with a fresh angle or good examples; 4 = first-hand data, expertise or experience that's hard to find elsewhere; 5 = genuinely new argument, research or reporting.
  - `beyond_report`, what watching adds that this report can't carry: 1 = nothing, the report is the video; 3 = some reasoning, stories or delivery that land better in full; 5 = the value is in the watching (a demonstration, a guided practice, a long argument that only works step by step, or more substance than this report can hold).
  - `reason`: one sentence naming what drives the scores.
- `best_segment`: the stretch to watch if the reader watches only part, in seconds, ideally 2–15 minutes. Null for videos under 6 minutes, or when no stretch stands out.

Write plainly. No hype, and no hedging filler ("arguably", "it's worth noting").

## Video

{metadata}

## Transcript ({source})

{transcript}
