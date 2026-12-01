# The splitter — algorithm reference

<!-- markdownlint-disable MD024 -->

- Created: 2026-11-21
- Completed:

Implementable specification of the boundary-selection algorithm that is
implemented in `ChunkingPhase.split_boundaries`
(`pyqenc/phases/chunking.py`): the Hampel descent. It is fed
the content score alone; the parked work on feeding it the encoder's own
measurements is `slow-chunking.md`.

## Inputs

- **Content trace**: the per-frame content score, from one decode with
  the detector used purely as a scorer (its cut logic never runs). Frame
  0 has no predecessor and scores 0.
- **PTS axis**: the per-frame presentation timestamps in seconds, read
  from the extraction timestamps index. This is the pipeline's frame
  axis: its length is the frame count, the scorer must deliver one score
  per indexed frame, and a disagreement with the decoder fails the phase.
- **`min_scene_length`** (config, frames): the only length ruler. Above
  the splitter's lookback (`min_scene_length > HAMPEL_LOOKBACK`).

Constants — algorithm constants, not config. The lookback lives in
`constants.py` because the config's minimum is bounded by it; the rest
are private class constants of `ChunkingPhase`:

| Constant | Value | Role |
|---|---|---|
| `_SENSITIVITY` | 4.2 | The significance bar, in Hampel z: the larger of a frame's two z's must be greater than it |
| `HAMPEL_LOOKBACK` | 12 | Frames on each side of a frame that form its two neighborhoods; `min_scene_length` must exceed it |
| `_HAMPEL_SCALE` | 1.4826 | MAD to standard deviation for Gaussian noise |
| `_SCALE_FLOOR` | 1e-9 | Lower clamp on the neighborhood scale |
| `_MIN_CONTENT_SCORE` | 15.0 | Raw content-score floor |
| `_JUMP_HALF_WIDTH` | 3 | Half-width of the centered average |
| `_MIN_JUMP` | 10.0 | Minimum departure from that average |

## Step 1 — significance, computed once for the whole trace

**Two Hampel z's**, for each frame `i` of a trace. Each is computed on
the 12 frames on one side of the frame:

- backward — the 12 frames strictly before `i`, fewer at the start; a
  frame with fewer than two predecessors scores 0;
- forward — the 12 frames strictly after `i`, fewer at the end; a frame
  with fewer than two followers scores 0. It is the backward computation
  on the reversed trace.

On either window:

1. `median` = `sorted(window)[len(window) // 2]`.
2. `mad` = the same statistic of `|v − median|` over the window.
3. `scale` = `max(1.4826 · mad, 1e-9)`; `z_i = |x_i − median| / scale`.

**Content guards** (raw score units, a guard and not a ruler). The z's
count only where both hold:

- `x_i ≥ 15`;
- `jump_i ≥ 10`, with `jump_i = |x_i − mean(x[i−3 .. i+3])|`, the window
  clipped at the ends.

**The significance** of a frame is the larger of its two guarded z's.

Why it is built this way:

- The content score is an event signal: one spike per cut, noise
  elsewhere. A cut is a huge outlier of a window that lies on one scene;
  a pan or ramp with history is not, because the median tracks the climb.
- Each window sees only one kind of neighbor. The backward window sees a
  cut out of calm. When active movement precedes the cut, every content
  score before it is high: the median and the MAD sit at the motion's
  level and the cut is no outlier there. The frames after the cut belong
  to the new scene, so the forward window sees the same cut as a huge
  outlier. The forward window returns the favor for a cut into motion. A
  cut with motion on both sides hides from both windows.
- z is scale-free, so a gradual drift that starts from a flat stretch
  collapses the MAD and reads as a huge outlier. The jump guard supplies
  the absolute scale a real cut has and a drift lacks. The centered
  average may look ahead because it rejects continuity: on a ramp the
  next frames are already climbing and absorb the peak.
- A constant neighborhood gives a zero MAD; the floor keeps z finite, and
  the raw guards are what bound it.

## Step 2 — the descent

1. **Candidates**: every frame with significance > 4.2, ordered by content
   score descending; equal scores keep the lower frame first.
2. Start with one chunk, the whole trace. Take a chunk `[start, end)`:
   the first candidate `c` in that order with
   `start + L ≤ c ≤ end − L` (`L = min_scene_length`) splits it into
   `[start, c)` and `[c, end)`; both are processed the same way. The
   boundary frame opens the right child, so the right edge is inclusive
   and a chunk of exactly `2 · L` frames can split into two of `L`. A
   chunk with no such candidate is terminal and stays whole at any
   length.

There is no target-length pass and no forced split: a segment is split
only where a frame's significance is over the bar.

Properties:

- Every segment holds at least `L` frames, and each split leaves at
  least `L` in both children, so the descent terminates.
- The significance is computed once for the whole trace, where a
  neighborhood never shrinks at a chunk edge. That is exact for every
  legal candidate because the config's minimum exceeds the lookback: the
  backward window of a candidate `L` frames after a chunk's start reaches
  no further back than the start, and the forward window of a candidate
  `L` frames before a chunk's end reaches `L − 1` frames ahead at most,
  short of the end. At `L` equal to the lookback that last window would
  include the next chunk's first frame — the cut spike that opened it.
  The centered average is narrower and never binds.
- Not nested by construction: candidates are offered by content score, so
  a looser bar can let a stronger-raw candidate take the place of the
  frame that split a chunk before. On the short source it does not
  happen (bar 2 → 8: 115 at every bar; minimum 12 → 24 frames:
  115 → 110). On the 92-min source lowering the bar from 4.2 to 3 adds
  four boundaries and drops two.

## Step 3 — boundaries and anchoring

- A boundary is the exact frame that fired. Its timestamp is that
  frame's entry in the PTS axis, taken exactly — never `frame × period`.
  On a millisecond-quantized source a grid timestamp can sit above the
  real PTS and let the boundary frame slip into the predecessor's window,
  or one millisecond below it and pull the previous frame into the
  successor. Both break frame preservation. This rule is inherited from
  the research and unchanged.
- The splitter returns interior boundaries only; the phase prepends the
  stream start — frame 0, carrying that frame's entry in the PTS axis: a
  stream need not begin at time zero. No interior boundary means the
  whole video is one chunk.
- A trace shorter than `2 · min_scene_length`, or one whose length
  differs from the PTS axis, yields no boundaries.

## Known behavior on the measured sources

Boundaries were compared across five sources (6.6 to 128 minutes) when
the forward window was added to the backward-only rule at the bar of 3.

- **Reference source** (6.6 min, validated against a full visual
  inspection: 111 must-break, 5 optional, 8 must-not-break groups): 115
  boundaries — all 111 must-break groups plus 4 optional, none in a
  must-not-break group, none unaccounted for. The forward window changes
  nothing there: same 115 frames.
- **Longer sources**: 92 min 846 → 851, 128 min 2,065 → 2,081,
  107 min 1,668 → 1,681, 91 min 321 → 335. Of the 35 boundaries the
  backward-only rule had there, 28 give way to a boundary of the same
  event within 15 frames and 7 disappear. A forward-qualified frame with
  a higher raw score takes the split in 20 of the 28. The seven that
  disappear have a larger z between 3 and 4.2. No boundary has the next
  frame's score higher than its own; under the backward-only rule four on
  the 128-min source did.
- **Blends**: the boundary is the peak frame. For two three-frame blends
  on the reference source that is one frame later than the stock
  detector, which cuts at the first frame over its threshold (1506
  against 1505, 8288 against 8287). Whether to cut at the first frame of
  the event instead is an open decision.
- **Blind to encoding-only transitions**: on the reference source a
  movement-to-grain transition near 11.7 s, and the 39.5 s mixed segment
  05:06–05:45 with its difficulty cliff near 05:15, show no event in the
  content score and are not cut. The content score is the ceiling of what
  chunking sees; the parked work on the encoder's own measurements is
  `slow-chunking.md`.
- **The bar matters little at movie scale now**: on the 92-min source the
  bar of 4.2 gives 851 boundaries and 772 of the stock run's 804 are
  reproduced on the exact frame; 4 and 5 give the same 851, 3 gives 853,
  6 gives 849, 8 gives 845.
- **Two qualifying cuts within the minimum length**: the higher raw score
  wins, even where the other is far more significant. Under the
  backward-only rule at the bar of 3 that moved two cuts on the 92-min
  source onto a second spike 12–15 frames later (0:32:25.250 →
  0:32:25.750 and 1:21:51.333 → 1:21:51.958). At the bar of 4.2 both
  cuts are back on the stock frame. Ranking the candidates by significance
  instead was tried offline and not adopted.

## Alternative recorded, not adopted

A neighbor-gap guard — `x_i − max(x[i−1], x[i+1]) > 10` — with the raw
floor subsumed gives an identical boundary set on the reference source.
Not adopted: a two-neighbor gate can swallow a fast blend of about three
frames that the centered seven-frame average still sees. It is noted at
`ChunkingPhase._centered_jump`.
