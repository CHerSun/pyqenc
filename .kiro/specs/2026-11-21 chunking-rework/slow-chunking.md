# Slow chunking — current standing

<!-- markdownlint-disable MD024 -->

- Created: 2026-11-28
- Completed: 2026-11-28

Status: parked (user ruling 2026-11-27) and not in the product (removed
2026-11-28). This file states where the work stands, with no chronology. The
record of the research phase is `research.md`; the product's design is
`design.md`.

## Standing

Chunking in the product scores one thing — the per-frame content score —
and selects boundaries with the causal-Hampel descent (`algorithm.md`).
The work on using the encoder's own measurements (a probe encode's PSNR,
SSIM and packet sizes) to find more boundaries is parked: on the reference
source it produced only a few breaks beyond what the content score finds,
for the cost of a probe encode plus a measurement pass, and no method tried
so far produced a boundary set that could be trusted. Nothing of it is in
the code.

## Why it was pursued

The content score sees events — cuts — and nothing else. It is blind to
transitions that matter to the encoder but not to the eye:

- a movement-to-static-grain transition near 11.7 s of the reference source
  (content score at most 11 against the old detector's threshold of 24);
- the difficulty cliff near 05:15 inside the 39.5 s mixed segment
  05:06–05:45 — one chunk that cost 20% of that source's whole output;
- difficulty pockets the detector leaves inside long segments.

A single chunk takes one quality value, so a mixed chunk is encoded at the
value its worst part demands. That is the size these transitions can cost.

## The data

The probe: the source encoded once with h265, preset ultrafast, fixed CRF
23, 10-bit, full resolution, no crop. Measured against the source it gives
per-frame PSNR and SSIM; its packets give per-frame byte sizes. On the
6.6-minute reference source, at two cores under machine load: 20 minutes to
encode, 6 to measure, next to 9 for the content decode.

What each measurement sees:

| Measurement | Sees | Blind to |
|---|---|---|
| probe bitrate (packet bytes at fixed quality) | difficulty — the strongest single signal | grain (expensive but stable); dark detail (cheap but fragile) |
| probe PSNR, SSIM | fragility — quality at that fixed quality | cost (grain moves bits, not SSIM) |
| content score | cuts | everything gradual |

Difficulty and fragility are independent (correlations 0.14–0.51), so one
cannot stand in for the other; a weighted average of the three hid exactly
the cases that motivated the work.

Frame type is part of the data and was never used. On the reference source
the probe's packets are `I` then `P B B B`, repeating: 39 I-frames (one every
250 frames exactly), 2,394 P, 7,093 B, with medians of 59 KB, 9.4 KB and
1.2 KB. Every fourth packet is about eight times its neighbors. A reference
frame (I or P) follows the previous one four frames later in 96% of cases,
so a window whose length is a multiple of four holds the same number of
reference frames wherever it starts, and any other length does not: a
15-frame window holds three in 21.5% of positions and four in 74.1%, and
the two windows compared at a frame disagree in that count at 46.6% of all
frame positions.

## What was tried, and what it showed

| Attempt | What it was | What it showed |
|---|---|---|
| research-phase splitter | a two-window level-shift statistic on the probe traces, on the old detector's cut list as its base, with a target-duration pass | −4.5% on the reference source (531.8 → 507.8 MiB) and −2.21% on a 92-minute movie (6,793.6 → 6,643.3 MiB) at equal per-chunk delivery. It stands on two things the product has rejected since: the detector's cut list and a target duration |
| the descent with codec features | the product's descent, with the probe traces as unguarded Hampel z beside the content score | a noise dicer: 373 boundaries against 115 on the reference source, 4,641 against 846 on the movie. A flat stretch gives a tiny deviation a z of 10⁹ or more |
| threshold rules on top of the fast set | level-shift or bitrate-ratio tests with guards (a bitrate floor, a keep-out zone around fast breaks, spacing) | a few candidates beyond the fast set, and candidate sets that change with the averaging convention and the window length. Of the first list's candidates judged by the user (18): 3 yes, 1 maybe, 15 no |

## What the review measured

Reference source: 9,526 frames, 115 fast breaks, the probe traces above.

- **A window comparison does not line up with breaks.** Of the 115 highest
  isolated peaks of each trace's shift significance, the share within one
  frame of a fast break:

  | window (frames per side) | bitrate | PSNR | SSIM |
  |---|---|---|---|
  | 12 | 0.33 | 0.59 | 0.50 |
  | 15 | 0.28 | 0.57 | 0.48 |
  | 24 | 0.26 | 0.56 | 0.49 |

  A shorter window does not help, and bitrate alone finds one break in
  four.
- **The current frame belongs to the future.** The comparison at frame N is
  the mean of frames N..N+W−1 against the mean of the W frames before it —
  the convention of a boundary, whose frame is the first of the next chunk.
  Counting it towards the past, or towards neither, is untested.
- **A threshold rule fires on the edge of its own exclusion zone.** On the
  steady ramp after the fast cut at frame 138 the bitrate rule said yes at
  frame 186 = 138 + 48, the first frame its keep-out zone allows, where
  nothing changes. A candidate has to be justified by a change at that
  frame, not by passing a threshold on a ramp; with local peaks as the
  candidates, frame 186 disappears.
- **Threshold rules do not fit these traces** (user's reading): a
  tree-like descending selection, as the fast mode does it, looks better
  suited to codec traces.

## What a future attempt would need

- A selection shaped like the fast descent — strongest first, minimum-length
  legality — rather than threshold rules.
- Frame type as an input: compare P-frames only, or bytes per group of
  pictures.
- Every candidate justified by a change at its own frame.
- A settled window length and a settled side for the current frame.
- Ground truth that includes encoding-only transitions: the visual marks of
  the reference source cover content-visible breaks only.
- Its own gate: a smaller output than the fast set at equal delivery, on a
  real run.
- TODO §174 out of the way on the affected source: the content scorer fails
  there, and the census trace of that source is missing one frame in three.

## Where things are

- In the repo: `scripts/review_encode.py` — the review video (breaks drawn
  over the movie with the probe traces) and its per-frame table, the
  instrument every finding above was read from.
- Outside the repo, in the research workspace: probe traces for five
  sources (6.6 to 128 minutes), the prototypes, and the run data.
