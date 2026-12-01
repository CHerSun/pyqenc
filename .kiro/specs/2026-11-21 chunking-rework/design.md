# Chunking rework — change spec (draft for review)

<!-- markdownlint-disable MD024 -->

- Created: 2026-11-21
- Completed:

Replaces the threshold-based scene detection with statistical chunking.
Research basis: `research.md` (same folder). Algorithm reference, as
implemented: `algorithm.md` (same folder). The parked work on the
encoder's own measurements: `slow-chunking.md` (same folder).

REVISED 2026-11-23 to the implemented design, 2026-11-28 to a single
scoring (the slow mode removed), and 2026-12-01 to the splitter merged
into `ChunkingPhase`. The 2026-11-21 draft specified a
different splitter and duration-based length keys; what the draft said
and why each piece was replaced is recorded under
[Design history](#design-history).

## Goals

- Encoding scenes: segments homogeneous in encoding difficulty.
- No detector threshold and no opaque per-source value: the end-user
  tunes one key — the minimum scene length, in frames.
- Stability — carried over from the draft; delivered in practice, not by
  construction. The draft asked for a nested cut family: a re-tune only
  subdivides, boundaries never move or vanish. The descent offers
  candidates by raw content score, so a looser setting can in principle
  let a stronger-raw candidate take the place of the frame that split a
  chunk before. Measured on the reference source it does not happen:
  tightening either setting only removes boundaries, loosening adds
  none, and nothing relocates (significance bar 2 → 8: the same 115
  frames; minimum length 12 → 24 frames: 115 → 110, the default set
  losing five).

## Non-goals

- No change to the chunk windows, recovery, or downstream phases (the
  boundary list remains the only contract; scenario injection proved the
  existing sidecar shape carries new boundaries unchanged).
- No per-frame trace persistence in sidecars: the content-score trace lives
  in memory until the split is done; sidecars store the minimum length +
  results.

## Architecture — separation of concerns

Two seams inside ChunkingPhase (both its own members since 2026-12-01):

1. **Content scoring** (`ChunkingPhase._content_scoring`): one decode pass
   producing the per-frame content-score trace. PySceneDetect is used
   purely as a scorer (its stats manager); its cut-decision logic is not
   consumed anywhere and no detector threshold exists in the pipeline.
2. **Splitter** (pure function —
   `ChunkingPhase.split_boundaries(content, pts, min_scene_length)`, a
   public static method): the Hampel descent.
   - **Significance**: two Hampel z's per frame — one against the 12
     frames strictly before it, one against the 12 frames strictly after
     it (local median and 1.4826·MAD scale each) — and the frame's
     significance is the larger of the two. Each window sees only one
     kind of neighbor: a cut out of calm is an outlier of the backward
     window, a cut into calm of the forward one, which matters when
     active movement precedes the cut.
   - **Content guards** (raw score units — guards, not rulers): a floor
     (content score ≥ 15) and a jump from the centered 7-frame average
     (≥ 10). The jump is the anti-panning guard: a ramp onset from a
     quiet baseline collapses the local MAD and reads as a huge z, but
     lacks the absolute departure a cut has.
   - **Descent**: top-down. Each chunk is offered its frames in
     descending content score; the first candidate at least
     `min_scene_length` frames from both chunk edges whose significance
     is over the bar (4.2) splits it; both children repeat. The boundary
     frame opens the right child (the right edge of the legal zone is
     inclusive), so both children hold at least the minimum. A chunk
     with no qualifying candidate is statistically uniform and stays
     whole at any length — there is no target-length pass and no forced
     split.
   - **Anchoring**: every boundary is the exact frame that fired and
     carries its PTS from the extraction timestamps index.
   - **Frame alignment**: the frame axis is the pipeline's. Its length
     is the frame count of the extraction timestamps index — the same
     frame lines `count_frames` counts for the probe — and the content
     scorer is given that count and must deliver a score for every one of
     those frames. The decoder's own frame count is never consulted: the
     OpenCV backend estimates it from the container duration (the longest
     stream's, which can outlast the video: 9528 against 9526 on the
     reference source). A decoder that falls short of the index's frames
     or scores past them fails the phase; nothing is trimmed or padded.
     The index's end-of-stream entry is told from a frame line in one
     place (`utils/timestamps.py`).
   - The significance bar and the guards are algorithm constants (private
     class constants of `ChunkingPhase`), not config. The lookback lives
     in `constants.py` because it is also the config minimum's bound.
3. **Phase wiring**: ChunkingPhase runs scoring → splitter, prepends
   the stream-start boundary, and persists the minimum length + scenes
   to `chunking.yaml`. No interior boundaries → the whole video is one
   chunk.

A simpler neighbor-gap guard (`score − max(prev, next) > 10`) produced
an identical boundary set on the reference source. Not adopted: a
2-neighbor gate can swallow fast (~3-frame) blends that the 7-frame
average still sees. It is documented at `ChunkingPhase._centered_jump`.

## Config

`chunking:` section:

| key | status | default | meaning |
|---|---|---|---|
| `mode` | REMOVED 2026-11-28 | — | the slow mode retired; one scoring needs no mode key |
| `min_scene_length` | kept — the pre-rework key and unit (frames); default 24 → 15; lower bound: above the splitter's lookback (`min_scene_length > HAMPEL_LOOKBACK`, 12) | `15` | hard minimum segment length in FRAMES — the only length ruler |
| `scene_threshold` | REMOVED | — | replaced by the statistical significance bar (an algorithm constant) |

The draft's duration-based keys (`min_scene_duration`, 1.0 s, and
`target_scene_duration`, 15.0 s) were never shipped. Frames were kept
because the splitter's legality check is a frame count and the value is
consumed downstream by per-chunk measurement. The target was dropped
because the descent has no target-length pass. The minimum must exceed
the splitter's lookback, read from the same constant (`HAMPEL_LOOKBACK`):
the significance is computed once for the whole trace, and a minimum of
the lookback or less would let a chunk's last legal candidate be scored
against the next chunk's first frame. The bound is enforced on assignment
too (`validate_assignment`) — the CLI applies its override by assigning
the field.

The default 15 is the value the splitter was validated with (boundary
detection against the full visual inspection). Whether 15-frame chunks
hold up for per-chunk statistics is part of the validation run.

CLI: `--scene-threshold` / `--scene-min-length` are replaced by
`--min-scene-length FRAMES` (same one-flag-one-meaning rule as the rest of
the CLI).

## Sidecar (`chunking.yaml`)

Persists: source fingerprint (unchanged), `min_scene_length`, `scenes`
(PTS-anchored, frames + timestamps as today). Invalidation: a change of
the parameter key re-detects (same semantics as the old threshold key); a
sidecar written before the rework fails validation and re-detects, while
one that still carries the retired `mode` key loads unchanged. The
significance bar and the guards are algorithm constants, not config —
they are not invalidation keys.

## Where the change belongs

- `pyqenc/phases/chunking.py`: content scoring, the splitter
  (`ChunkingPhase.split_boundaries`), the window derivation, the phase
  wiring and the sidecar keys, all members of `ChunkingPhase`;
  `detect_scenes()` retired. (Until 2026-12-01 the scoring and the
  splitter were module-level functions, the latter in its own module
  `chunking_split.py`.)
- `pyqenc/app_config.py` + `default_config.yaml`: the config keys above.
- `pyqenc/cli.py`: flag changes.
- Tests: property suite for the splitter (minimum-length gaps in frames,
  Σ counts telescope, PTS anchoring, termination, ramp and ramp-onset
  rejection), calling `ChunkingPhase.split_boundaries` directly; the
  phase lifecycle through `ChunkingPhase.run()` with only the decode
  boundary replaced (`tests/fixtures/scenedetect_fakes.py`); a real-sample
  smoke test of the whole phase.
- Docs: `docs/glossary.md`, `docs/architecture.md`, `docs/cli-reference.md`.

## Companion fixes (land independently, regardless)

1. `DURATION*` language-suffixed tag parsing in the stream inventory
   (already local, gates green; COMMITTED 382dcf4).
2. ~~Merged-output measurement applies the per-chunk first-reading skip at
   every chunk boundary~~ RETRACTED (user ruling 2026-11-22): the ONLY
   allowed skip is VMAF's first reading of a measurement session — one per
   session, merged or chunk. Measurements are never skipped to make
   numbers agree; boundary frames measuring badly is an encoding-side
   problem to investigate, not hide.

## Validation plan (implementation gate)

1. **Fast mode, boundary detection** — the reference source against the
   user's full visual inspection (111 must-break / 5 optional /
   8 must-not-break groups). PASSED offline 2026-11-23: 115 boundaries =
   all 111 must-break groups + 4 optional, no must-not-break violation,
   no unaccounted boundary; the prod splitter reproduces the lab set
   frame for frame.
2. **Fast mode, pipeline** — one search run on the reference source with
   the shipped chunking, compared with the stock-chunking reference run
   at equal settings (size, per-chunk delivery). RESULT 2026-11-23:
   neutral. Merged 531.53 MiB against 531.77 MiB (−0.05%), 9526 frames
   preserved. All targets met on the merged output except vmaf-min, in
   both runs (88.4 / 88.0 against 92.7 — chunks exhausted at the CRF
   floor: 6 here, 7 with stock chunking, the same pockets). p10 and min
   stats within ±0.07 of stock; the medians moved most — psnr −0.41 dB,
   vif −0.20, ssim −0.04, vmaf 0.00 — all inside their bars. 91 windows
   are shared with identical CRF; the difference sits in 10 regions:
   −2.88 MiB in the ending (eight cuts stock missed) and −1.80 MiB at
   29–35 s, against +4.31 MiB at 5.8–15.2 s, where a stock cut the visual
   inspection rejects (no break, but an encoding-difficulty boundary) is
   gone — content-only scoring cannot see it. Boundaries: 100 shared;
   15 only in the new set, all in must-break groups; 7 only in the stock
   set — 4 in must-not-break groups, 1 optional, and 2 the same blend
   events placed one frame later (peak frame instead of first frame over
   the threshold: 1506/1505 and 8288/8287).
3. **Merged-vs-winner consistency invariant** (user directive 2026-11-22,
   born from the merged-min investigation): in every e2e run, per min stat,
   the merged-output measurement must sit at or above the winner
   population's floor — no discrepancies. psnr/ssim/vif have no skips, so
   equality is expected there (same frames, same encodes; large gaps =
   investigate the specific frames, as the t2 psnr-min 37.2 glitch and
   the t2-stat vmaf-min 84.6 dip both demanded). vmaf carries the known
   session-first-frame allowance (per-chunk stats never judge chunk-first
   frames; the merged session does) — a dip there flags a chunk-start
   frame worth looking at, not a measurement error. The e2e harness checks
   all four and FAILS the validation on any unexplained discrepancy.
   PASSED on the run above: the merged minimum equals the winner floor
   on all four min stats (psnr 43.93, ssim 97.645, vif 88.605, vmaf
   88.371).
4. **Static + suite gates.** PASSED 2026-11-23 for ruff, ty and the
   non-slow suite. The e2e pytest suite still hangs in ffmpeg
   (TODO §114) and was not run; the pipeline run above is the e2e
   evidence.
5. **Fast mode on the movie source** — one search run with the shipped
   chunking against the stock-chunking reference at equal settings,
   sharing its attempts store. RESULT 2026-11-24, at the bar of 4: merged
   6738.2 against 6795.1 MiB (−0.84%), 132,336 frames preserved; target
   statistics within 0.03 of stock on the merged output; psnr/ssim/vif
   minima equal their winner floors exactly. 702 of 839 windows identical
   to stock's with the same CRF. Two findings: the merged VMAF minimum
   sits on a chunk's first frame (TODO §171), and the bar of 4 refused
   stock's cut at 806.875 s (content 31.35, z 3.37), leaving a 20 s
   window below bar. The user confirmed that cut by eye; the bar was
   lowered to 3.
6. **Slow mode — parked 2026-11-27, removed 2026-11-28.** It was never
   validated; where the work stands is `slow-chunking.md`.
7. **Rerun with the bar of 3** on the movie source, same settings and
   the same shared attempts store. RESULT 2026-11-24: merged 6735.0 MiB
   (−0.88% against stock, −0.05% against the bar of 4), 132,336 frames
   preserved; 10 regions changed, 98 s of video, 3.1 MiB less. The
   window that missed vmaf-min and vif-min at the bar of 4 (13:25–13:45)
   is split where stock splits it, and both parts pass. The one that
   missed vmaf-p10 (13:08–13:25) shrinks to a 3.3 s part that still
   misses it. Merged vif-min is back at stock's value; the other merged
   statistics are within 0.02 of the bar-4 run. psnr, ssim and vif
   minima equal their winner floors; the merged VMAF minimum is the
   same chunk-first frame as above (TODO §171).

## Design history

- **2026-11-21 — draft.** Splitter: measure-once sliding Welch t over
  min-scene-length windows, strongest-first sorted-application tree
  nested in k = 6, floor-gated target-duration pass (√(2·ln m)), PTS
  anchoring. Base layer: the detector's cut list in slow mode only; in
  fast mode the tree over the content trace was the whole boundary set.
  Config: duration-based `min_scene_duration` (1.0 s) and
  `target_scene_duration` (15.0 s). The retired splitter's statistic is
  summarized in `slow-chunking.md`.
- **2026-11-22 — fast-mode gate run failed.** 28 interior boundaries
  against the stock chunking's 107, misplaced. Cause: the content score
  is an impulse/event signal and the Welch t is a level-shift statistic
  — a cut spike dilutes 24× into a window mean and never clears the bar.
  An interim compromise (the detector's cut list as a base layer in both
  modes, at an internal threshold) was rejected by the user — a hidden
  opaque threshold with the same instability — and removed.
- **2026-11-22/23 — user lab.** The user's top-down descent
  (`tree_descent_cher`) with swappable local-significance scorers, plus
  a full visual inspection of the reference source as ground truth.
  Converged on causal Hampel z (lookback 12), raw floor 15, jump guard,
  k = 4, 15-frame minimum. Tuning findings: the causal window beats the
  centered one; lookback 12 beats 5 and 24; the raw floor is needed
  (without it: 274 boundaries); a centered 7-frame jump replaced a
  trailing 5-frame one and removed the last must-not-break violation.
- **2026-11-23 — implemented** as specified above. A working-tree
  interim variant (global-z Hampel sorted tree, event-start placement)
  was replaced by it.
- **2026-11-24 — bar lowered from 4 to 3** after the movie-scale run. In
  a busy neighborhood the Hampel z of a real cut drops below 4 (stock's
  cut at 806.875 s: content 31.35, jump 20.4, z 3.37). At 3 the movie
  source gains 10 boundaries — all content 20–44 and jumps 13–28, four
  of them stock's own — and the short source is unchanged.
- **2026-11-27/28 — slow mode parked and removed.** After a review of
  the codec traces against the validated breaks (a few extra breaks,
  candidate sets unstable with the rule's settings) the user parked the
  work. The mode, its scoring, the probe workspace and the codec
  features of the splitter left the code, and with them the `mode` key
  of the config, the CLI and the sidecar. Standing: `slow-chunking.md`.
- **2026-11-30 — forward Hampel window; bar 4.2.** Reviewing a 128-min
  source, the user found a cut the backward-only rule missed (at
  53.637 s: content 67, jump 50, backward z 1.5): active movement
  precedes it, so it is no outlier of its backward window, while the
  frames after it belong to the new scene (forward z 145). Each frame
  now gets a second z against the 12 frames after it; the significance
  is the larger of the two, and the bar is 4.2 (strict). Simulated
  outside the repo first and judged by the user by eye on that source
  (2,065 → 2,081 boundaries), then put into the code reproducing the
  simulation frame for frame. Reference source unchanged (the same 115);
  92 min 846 → 851, 107 min 1,668 → 1,681, 91 min 321 → 335.
- **2026-12-01 — splitter merged into ChunkingPhase.** The splitter
  module (`chunking_split.py`) and the module-level scoring and window
  builder had one consumer, `ChunkingPhase` (TODO §122); they became its
  members — `split_boundaries` a public static method, the scoring, the
  generic Hampel z, the centered jump, the split-offset search and the
  window builder private, the algorithm constants private class
  constants. Behavior unchanged: the boundary lists of all five measured
  sources are reproduced frame for frame. The phase's own length check
  between the content trace and the PTS index became unreachable (the
  scoring returns exactly one entry per indexed frame or raises) and was
  removed. The tests no longer patch or call a private member: they run
  `ChunkingPhase.run()` with only the decode boundary replaced by fakes
  for scenedetect's classes, and the property suite calls the public
  static method.
- **2026-12-01 — review fixes.** The legal zone's right edge is
  inclusive: the boundary frame opens the right child, so a chunk of
  exactly `2 · min_scene_length` frames splits into two of the minimum
  (before, the right child demanded one frame more than the left). With
  the inclusive edge the minimum must exceed the lookback rather than
  equal it — at equality the forward window of a chunk's last legal
  candidate reaches the next chunk's first frame — so the config bound
  moved from `≥ 12` to `> 12`, and it now holds on assignment as well
  (`validate_assignment`): the CLI override used to bypass it, and a
  non-positive minimum never released the splitter's right child. The
  stream-start boundary carries frame 0's PTS instead of a hard-coded
  zero. An expected `RecoveryError` from the detection no longer logs a
  traceback. The decoder's capture is released explicitly after the
  decode (scenedetect's streams are no context managers).
