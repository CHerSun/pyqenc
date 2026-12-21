# Glossary

Project vocabulary. Terms are reused verbatim across code identifiers, docs, and
user-facing text. Introducing a new term requires explicit approval — the same
gate as new packages/dependencies. Established 2026-10-17 (TODO §129).

## Run modes

- **fixed mode / search mode** — the two run modes (persisted `mode` tags). A
  collapsed quality range or `-q` fixes a run; otherwise the tool searches.
  Prose never uses "pinned run", "ranged strategy", "single-point" — a *range*
  may be called collapsed.
- **quality** — the encoder knob value of one encode. `quality` on interface
  surfaces; `q` in compact contexts (CLI `-q`, filename tokens `.q<q>` /
  `<LABEL>=<q>`). `crf`/`cq`/`qp` appear only as literal
  ffmpeg arguments; display goes through **quality label**; persisted forms are
  neutral (`quality`).
- **quality label** — the codec's display name for the knob (CRF, CQ, QP,
  Mbit/s).
- **quality range** — the knob's `[better, worse]` domain, config order;
  `quality_better`/`quality_worse` are the endpoints; granularity and max-step
  quantize proposals.
- **quality target** (plural: **targets**) — an acceptance constraint: the
  metric-statistic pair + value. `QualityTarget` (field `identity`), config
  entries of `encoding.target_profiles`, `--targets`. Written
  `vmaf-min:95`, soft as `vmaf-p10:~96.5` — one spelling for `--targets`,
  config, logs, and sidecars. Bare "target" in encoding context means this.
- **soft target** — a quality target marked `~` whose bar may be missed by a
  fundable amount (`QualityTarget.soft`); unmarked targets are hard and gate
  unconditionally. Spec 2026-12-08 soft-target-funding. `~` is the target's
  only mark: `≈` is the glyph of approximately equal (funded pass,
  negligible delta) and never spells a target.
- **leftover range** — the room from a target's bar up to the metric's
  maximum (`100 − bar`).
- **budget** — what a soft miss may be paid from: the passing targets'
  normalized surpluses — each the surplus over the smaller of the comparison
  range and the leftover range — summed and divided by the number of targets,
  scaled by `funding_scale` and capped at `funding_max`. A target that misses
  yields nothing and still counts; hard and soft targets feed it alike.
- **cost** — a soft miss's shortfall over its comparison range; the miss
  passes exactly while its cost fits the budget. `funding_max` alone bounds
  how deep a funded miss can be.
- **funded pass** — an attempt that passes with soft misses paid from the
  budget; logged with the `≈` glyph, never a SUBOPTIMAL escalation. Funding
  is decided per attempt only: a merged output is never judged by a budget,
  and its soft readings below their bars carry `≈` while every chunk's
  winner met its targets.
- **shifted value** — the value a soft target is judged on as if it were
  hard: its measured value plus the attempt's budget in the metric's points
  (`budget × comparison_range`); a hard target's shifted value is its
  measured value. The verdict, every crossing and early acceptance read it;
  reports and sidecars keep measured values. Spec 2026-12-20
  budget-shifted-soft-targets.
- **target profile** — a named bundle of quality targets
  (`encoding.target_profiles`; `ultra`/`high`/`medium`/`low` shipped
  all-hard, each with a `~` variant (`high~`) marking the two vmaf targets
  soft — the same mark as on a single target; calibrated at h265+slow CRF
  14/18/22/26 anchor levels). Selected by
  name via `--targets <name>` or by default via `default_target_profile`.
  The qualified compound of **profile**: "profile" alone means the encoding
  profile.

## Judging and comparison

- **anchor** — the runtime-elected reference strategy of a compared fixed run
  (test / merge / presentation anchor by site); never persisted.
- **anchor targets** — the anchor's aggregated metrics expressed as a target
  set; the fixed-mode judging reference.
- **verdict** — the live pass/fail judgment of measurements against the current
  reference; never persisted (`targets_met` is the persisted fact of a
  concluded search).
- **comparison basis** — ordinary English for what table deltas read against:
  the targets (search) or the anchor (fixed). Not an identifier;
  `ComparisonTable.targets` / `.anchor` are. A table with neither is
  *uncompared*.

## Measurement

- **measurement / measure** — scoring an encode against its source
  (VMAF/PSNR/SSIM/VIF); facts only, never verdicts. `QualityMeasurement`,
  `QualityMeasurer`, `measure_chunk`.
- **quality metrics** — the VMAF/PSNR/SSIM/VIF world. Where a more specific
  word applies, it wins: targets, sampling, measurement. The identity
  vocabulary lives in `quality_metrics.py`.
- **metric-statistic pair** — the identity of one measured value: a metric
  paired with a statistic (`MetricStatKey`). Its name is the display name
  (`vmaf-min`) — the one spelling in logs, yaml, and dict keys. Parsing
  external input (config, `--targets`, sidecars) is loose: dash or
  underscore, the `med` alias, any case. Chart labels (`VMAF`, `50%`) are a
  separate vocabulary for plots and tables.
- **measured set / targeted set** — the full set of one measurement's pairs
  and values (`MeasuredMetrics`; the re-judging substrate on sidecars) vs.
  the subset narrowed to a pair set (`TargetedMetrics`; the judging and
  presentation basis). Narrowing goes through `narrowed_to` / the plan's
  `targeted()` front — never hand-rolled.
- **fixed comparison pairs** — `FIXED_COMPARISON_PAIRS`: the fixed-mode
  narrower (every metric × {p10, median}); the sole authority for what
  fixed-mode comparison consumes.
- **app metrics** — telemetry about how the app runs (`app_metrics.py`,
  `metrics.yaml`, `AppMetricsCollector`, `--no-metrics`).
- **sampling** — the frame subsampling factor (config `measurement.sampling`);
  the one spelling everywhere.
- **source / distorted** — the standalone measure command's pair:
  `source_video` is the reference, `distorted_video` is the file being
  measured.

## Search and artifacts

- **quality search** — the per-chunk knob search (`QualitySearch`): walks the
  quality range attempt by attempt toward the winner.
- **bracket** — the passing attempt nearest the worse endpoint together with
  the nearest failing attempt above it; adjacent, they mark the exact
  boundary.
- **crossing** — the quality where a target's straight line through two
  attempts' shifted values reaches the target value. The quality search steps
  to the *earliest crossing* of a bracket, the one nearest the passing
  attempt.
- **back-step** — the single step toward better quality the quality search
  takes once the better endpoint itself has failed.
- **decision mode** — decided anew after every recorded attempt, from the
  recorded attempts alone: *3-point mode* while every recorded attempt fails,
  the better endpoint and at least three attempts are recorded and the best
  failing attempt is not the better endpoint; *2-point mode* otherwise.
- **same-side step** — the step taken in 2-point mode while every recorded
  attempt is on one side — all passing or all failing; with a single recorded
  attempt, the **opening step**.
- **opening step** — the same-side step taken from the first recorded attempt:
  half of the distance to the endpoint its result points to.
- **3-point step** — the step taken in 3-point mode from the best failing
  attempt and its two neighbours.
- **attempt** — one encoded chunk at one quality under one strategy: an
  *intermediate* plus its sidecar. The reproduction cache: re-judging
  substrate, lazily re-measured, cleanup-swept, never traversed by later
  phases.
- **winner** — the attempt with the smallest positive delta from the targets
  (among equals, the one nearest the worse endpoint; on exhaustion, the best
  failing attempt — `targets_met: false`), promoted
  per (chunk, strategy): an *artifact* plus its sidecar. *Early acceptance* is
  recognizing the winner without exhausting the search — a mechanism, not a
  separate concept.
- **artifact** — a product (winner, merged output) plus its **artifact
  sidecar** (`WinnerSidecar`, `MergedOutputSidecar`): the acceptance record;
  presence + identity match ⇒ `COMPLETE`; traversible by later phases.
- **intermediate** — the reproduction-cache layer (attempts); the cleanup
  tiers' removal domain.
- **phase sidecar** — `<Phase>Sidecar`, the phase's own record
  (`<phase>.yaml`); key-bearing (optimization, probe, chunking) or replay-only
  (encoding, merge) per phase.

## Chunking

- **chunk** — one window of the source video: a `[start, end)` range on the
  source timeline (`VideoStreamChunk` — the stream it belongs to plus its two
  timestamps and frame count). The unit of encoding: the *quality search* runs
  per chunk and an *attempt* is one encoded chunk. A chunk is a window, not a
  file — nothing is cut out of the source; its attempts encode the window
  straight from it. Its **chunk id** is the window spelled as two times
  (`00꞉00꞉05․756-00꞉00꞉15․182`, shown with `:` and `.` in the display form)
  and names every attempt and winner file of the chunk. Prose calls a chunk
  a *scene* — the README's "split into scenes", the config's
  `min_scene_length`.
- **content scoring** — the producer of the splitter's input, the per-frame
  **content-score trace**: one decode, PySceneDetect used purely as a scorer
  via its stats manager (its cut logic and threshold play no role).
- **splitter** — the boundary selector (`ChunkingPhase.split_boundaries`):
  the Hampel descent. Each chunk is offered its frames in descending
  content score; the first candidate far enough from both edges whose local
  significance — the larger of two Hampel z's, one against the frames
  strictly before it and one against the frames strictly after it, guarded
  by a raw floor and a centered-average jump — exceeds the bar splits it;
  both children repeat; a chunk with no qualifying candidate is
  statistically uniform and stays whole. Boundaries are PTS-anchored
  exactly.

## Optimization

- **test basis** — the chunks the strategies are tested on before full-length
  encoding: the selection *rules* (config `optimization.basis`,
  `TestBasisConfig`) and the concept; the selected chunk ids themselves are
  the optimization sidecar's `test_chunks` list. Distinct from *comparison
  basis* (table deltas).
- **selection / selected** — the strategy-size pruning of the optimization
  phase (`tolerance` band); `--no-optimize` runs skip it (`plan.optimize`).
