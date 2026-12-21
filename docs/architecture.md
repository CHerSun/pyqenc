# Architecture

<!-- markdownlint-disable MD024 -->

This document describes the current architecture, key design decisions, and main flows of pyqenc. Project vocabulary is defined in [glossary.md](glossary.md) and reused verbatim throughout.

## Table of Contents

- [System Overview](#system-overview)
- [Phase Pipeline](#phase-pipeline)
- [Artifact-Based Recovery](#artifact-based-recovery)
- [Quality Search Algorithm](#quality-search-algorithm)
- [Summary Tables](#summary-tables)
- [Metrics](#metrics)
- [Audio Processing](#audio-processing)
- [FFmpeg Runner](#ffmpeg-runner)
- [Key Data Models](#key-data-models)
- [Public API](#public-api)
- [Design Decisions](#design-decisions)

---

## System Overview

pyqenc is a quality-first video encoding pipeline. The user specifies quality targets; the pipeline figures out the right encoding parameters per scene to meet them, automatically, with full resumption support.

### Entry points

```mermaid
flowchart LR
    User -->|CLI| cli["pyqenc CLI\n(cli.py)"]
    User -->|code| api["Public API\n(api.py)"]
    cli --> api
    api --> drive["_drive: closure registry\n+ Runner (terminals in order)"]
    drive --> phases["Phase objects"]
    phases --> ffmpeg["FFmpeg / FFprobe"]
    phases --> mkv["MKVToolNix"]
```

### External dependencies

| Package    | Tools                                   | Used for                                                                                                                                                                           |
| ---------- | --------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| FFmpeg     | `ffmpeg`, `ffprobe`                     | Encoding, metrics, audio processing, crop detection, stream materialization (`ffmpeg`); video metadata probing, timestamps fallback (`ffprobe`)                                    |
| MKVToolNix | `mkvmerge`, `mkvextract`, `mkvpropedit` | Chunk concatenation and final MKV assembly (`mkvmerge`); per-frame timestamps (timecodes_v2), chapters and attachments extraction (`mkvextract`); post-merge frame-rate header patch (`mkvpropedit`) |

Python-side dependencies are managed by `pyproject.toml` — notably `scenedetect-headless` for content scoring (which decodes through the FFmpeg libraries bundled with its OpenCV dependency, not the system `ffmpeg`).

---

## Phase Pipeline

### Phase dependency graph

```mermaid
flowchart TD
    subgraph Job["Job (job.yaml — source binding)"]
        EX["Extraction\nstream inventory + extracted/\ncontainer artifacts"]
        PR["Probe\nprobe.yaml (slow facet)"]
        CH["Chunking\ntimestamp windows (no files)"]
        OP["Optimization\noptimization.yaml\n(optional)"]
        EN["Encoding\nencoding/ attempts,\nencoded/ winners"]
        AU["Audio\naudio/ chain outputs"]
        ME["Merge\nmerged/ output MKVs"]

        EX --> PR
        PR --> CH
        CH --> OP
        CH --> EN
        OP --> EN
        EX --> AU
        EN --> ME
    end
```

Every `DEPENDS_ON` declaration is audited against the phase's actual
dependency reads (`self._deps[...]` sites — the typed result view over the
registry, scoped to the declared dependencies) — an undeclared read would be
a silent absence once the registry is derived from the declarations
(2026-10-05 `cli-intent-commands` spec, Req 13). Audit result: every declared
dependency is read; whole-result assignment reads are summarized as "run
context".

| Phase | Declared `DEPENDS_ON` | Consumed from each dependency |
| --- | --- | --- |
| **Job** | — | — |
| **Extraction** | Job | `file.payload` (source), `work_dir`, `config.extraction` (include/exclude) |
| **Probe** | Job, Extraction | Job: run context (`work_dir`, source); Extraction: stream inventory rows, `timestamps_path` |
| **Chunking** | Job, Extraction, Probe | Job: run context (`work_dir`); Extraction: `timestamps_path` (the frame axis: PTS anchoring and the frame count); Probe: `stream` |
| **Optimization** | Job, Probe, Chunking | Job: run context (`work_dir`, `config`); Probe: `plan`; Chunking: `chunks` |
| **Encoding** | Job, Probe, Chunking, Optimization | Job: run context (`work_dir`, `force`, `cleanup`); Probe: `plan`, `stream`; Chunking: `chunks`; Optimization: `selected_strategies`, `anchor_targets`, `anchor` |
| **Audio** | Job, Extraction | Job: run context (`config.audio`, `work_dir`, source); Extraction: audio stream rows |
| **Merge** | Job, Extraction, Probe, Optimization, Encoding | Job: run context (`source`, `work_dir`, `force`); Extraction: `timestamps_path`; Probe: `plan`, facet; Optimization: `anchor`, `anchor_targets`; Encoding: `winners`, `quality_labels`, `encoded_chunks` |

### Phase descriptions

| Phase            | Ledger rows (internal, complete)                                     | External contract (result fields)                                                       | Key sidecar(s)                                                         |
| ---------------- | --------------------------------------------------------------------- | ----------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ |
| **Job**          | `Artifact[File]` × 1                                                   | `file`; run parameters                                                                       | `job.yaml`                                                              |
| **Extraction**   | video/audio/subs/attachments + chapters rows (video & audio virtual in processing runs; presence-based material rows in `extract` materialization runs) | `video_stream`, `audio_streams`, `subtitle_streams`, `attachment_streams`, `chapters`; derived `timestamps_path` / `chapters_path` | `extraction.yaml`                                  |
| **Probe**        | `Artifact[ExtendedVideoStream]` × 1                                    | `stream`; derived `crop`                                                                     | `probe.yaml`                                                             |
| **Chunking**     | `Artifact[VideoStreamChunk]` × N (set-flip)                            | `chunks`                                                                                      | `chunking.yaml`                                                          |
| **Optimization** | `Artifact[EncodedChunk]` per (test chunk × strategy) + orphaned rows   | `winners` (unconsumed — sanctioned exception), `selected_strategies` (settings subset)      | `optimization.yaml`                                                      |
| **Encoding**     | `Artifact[EncodedChunk]` per (chunk × strategy) + orphaned rows        | `winners` (consumed by Merge), `quality_labels` (settings)                                   | • `encoding.yaml`, <br> • per-attempt `.yaml`, <br> • per-win `.yaml`   |
| **Audio**        | `Artifact[AudioOutput]` per (track × chain) + surplus rows             | `outputs`; derived `audio_files`                                                             | `audio.yaml`                                                             |
| **Merge**        | `Artifact[MergedVideo]` per expected output + surplus rows             | `merged` (consumed by the runner as deliverables)                                            | `merge.yaml` + per-output `.yaml`                                        |

> NOTE: Merge produces video outputs only — the final mux with the chosen audio tracks is left to the end user (e.g. MKVmerge GUI).

### Phase object model

Every phase inherits `Phase`, whose single concrete `run()` owns the uniform
footprint — memoization guard, skip check, dependency walk, banner, timed
`_invalidate()` + `_recover()`, the recovery summary line, dry-run /
no-pending branches, and timed `_execute()`:

```mermaid
classDiagram
    direction LR
    class Phase {
        +run(dry_run) PhaseResult
        _invalidate() None
        _recover() Recovery
        _execute(wanted, dry_run) PhaseResult
    }
    class PhaseResult {
        +outcome
        +message
        +artifacts .. derived
    }
    Phase --> PhaseResult
```

- `_invalidate()` — key-triggered invalidation effects, always DISK
  effects (fatal via `RecoveryError` / wipe-own / conservative re-derive /
  rewrite-own-sidecar); may be empty (encoding's is — the shared namespace's
  keys all live at optimization)
- `_recover()` — classification only: consumes payload-owned expected names
  out of listings, builds the complete internal ledger (one
  `Artifact[PayloadT]` row per owned artifact, wanted or not), applies the
  consumption-triggered curation of the invalidation domain (e.g. encoding's
  winner-layer auto-cleanup), and derives whether work is pending
- `_execute(wanted)` — produces every wanted row not already `COMPLETE`

The runner is a thin, phase-agnostic driver: it runs the run's *terminal*
phases in order (dependencies resolve inside the phases via the registry; a
shared dependency reached by several terminals runs once — later walks read
the memoized result), builds the uniform summary from cached results, and
broadcasts `finalize`. The registry itself is the dependency closure of the
terminals (`dependency_closure`), so `DEPENDS_ON` alone decides membership
and construction order. Results are passed forward directly — no filesystem
re-scanning between phases.

### The Phase pending gate

`Phase.run()` branches on exactly one bit: `Recovery.pending` — whether any
wanted artifact is `ABSENT` or `PARTIAL` after `_recover()`.

- **No pending work → fast exit.** The phase returns `_reused_result`:
  a result built from the recovery ledger and the phase's params sidecar,
  never from per-artifact reads.
- **Pending work → processing path.** `_execute()` produces the missing
  artifacts, then re-persists the phase's summary aggregates.

The gate is load-bearing beyond skip logic. Summary aggregates replayed on
the fast exit (encoding's winning-limiter table, merge's strategy summary
rows) are shown verbatim from the params sidecar, and their freshness is
guaranteed by the gate itself: anything that invalidates even one artifact
flips `pending`, routes the run through the processing path, and the
aggregate is rebuilt and re-saved before it can go stale. This makes
"persist a compact aggregate on the processing path, replay it on the fast
exit" a safe pattern for any phase — its one rule is that everything the
aggregate reflects must itself be a ledger artifact, so invalidating that
work reopens the gate.

### Invalidation and recovery ownership

Recovery runs on two state axes that never blur:

- **Parameter currency** (invalidation): were these artifacts produced under
  the current inputs? Detected by comparing the phase's own persisted keys
  against current inputs; effects come from a fixed vocabulary (fatal /
  wipe-own / conservative re-derive / rewrite-own-sidecar) and are always
  DISK effects, sequenced by the template in `_invalidate()` ahead of the
  classification-only `_recover()` — no state passes between the hooks in
  memory.
- **Presence completeness** (`ABSENT` / `PARTIAL` / `COMPLETE`): are the
  expected files here? Classified by consuming payload-owned expected names
  out of directory listings — name families (compose-only) are owned by
  the entities (`EncodedChunk`, `MergedVideo`, the chain module), and
  lookups are exact-name, never globbed or parsed.

The axes meet only at the pending gate. Permission (`--force`) gates only
the deletion of investments (`encoding/` attempts, whole-workdir source
changes); winner wipes, re-derivation, re-measurement, and reproduction are
automatic.

Layered retention: the investment layer (`encoding/` attempts) is never
auto-deleted; the winner layer (`encoded/`) is auto-curated (consumption
leftovers deleted — it stays merge-ready); the deliverable layer (`merged/`,
materialized `extracted/`) is retained in place, with deletion only via
permission-gated identity wipes or explicit cleanup.

Identity is content-based: every phase sidecar carries a source
**fingerprint** (`{size, token}` — blake2b-128 over sampled source windows,
computed once per run at Job). A mismatch is catastrophic everywhere (fatal
without `--force`; wipe-own with it); a path-only move is a locator update.
Strategy and chain identities are fingerprints of their canonical forms —
hash tokens only, never persisted dumps. Optimization owns every key-based
invalidation over the shared attempt/winner namespace; encoding owns none
(its `_invalidate` is deliberately empty). Merge accepts each output per-file
by provenance (strategy fingerprint, mode/q or targets/anchor, probe facet,
sampling, winner-set fingerprint) — verdicts are always computed live.

The test-basis rules (`optimization.basis`) are deliberately not among
optimization's keys: the persisted `test_chunks` selection is the recovery
contract, so a resumed run keeps its basis even when the config's selection
rules changed — basis knobs shape fresh selections only (work-dirs are
run-once).

### Chunking

Chunks are timestamp windows over the source's extended video stream
(`VideoStreamChunk`) — no files are produced. `ChunkingPhase` owns the whole
method: one decode scores every frame's content; a statistical splitter
(`ChunkingPhase.split_boundaries` — the Hampel descent: each frame is judged
against the frames before it and against the frames after it) selects the
boundaries from the content-score trace, PTS-anchored against the extraction
timestamps index. `chunking.yaml` persists the minimum scene length (frames)
and the boundaries; windows derive from them at load time, and each chunk's
frame count derives from consecutive boundary frames (the counts telescope to
the source total by construction).

---

## Artifact-Based Recovery

Recovery is fully filesystem-driven, and every phase speaks the same artifact
vocabulary.

### The generic artifact

One wrapper — `Artifact[PayloadT]` — wraps every artifact: a typed payload
(a stream-model entity: `File`, `VideoStream`, `AudioStream`,
`SubtitleStream`, `AttachmentStream`, `Chapters`, `ExtendedVideoStream`,
`VideoStreamChunk`, `EncodedChunk`, `MergedVideo`; or the audio phase's
`AudioOutput`, defined in `audio/chain.py` beside the chain it composes) plus
its two recovery axes. No subclasses exist; identity lives on the payload, and
file-backed locations derive from it — the wrapper has no `path` field.

- **state** — presence-based completeness (see below)
- **wanted** — whether the current run selects it; a value derived from
  external input (the stream filter + pipeline mode, the configured
  strategies/chains), never chosen by the phase

Virtual entities (streams, chunk windows) are artifacts too — they carry no
file, and their completeness is gated by their material components (the
video artifact's per-frame PTS index; the persisted scene boundaries).

### The recovery ledger

Each phase's `_recover()` builds the **complete internal ledger**: one row per
owned artifact — wanted and unwanted, external and internal. The ledger is the
single source of truth for pending derivation, resumption, and the recovery
line. Internal rows (`wanted=False` — orphaned strategy directories, surplus
chain outputs) never reach a result: a result's derived `artifacts` is the
read-only concatenation of its **declared typed fields**, the phase's external
contract.

### Artifact states

| State      | Meaning                                                                        |
| ---------- | ------------------------------------------------------------------------------ |
| `ABSENT`   | Components missing — must produce (trivially-reproducible leftovers included)  |
| `PARTIAL`  | Protected investment incomplete — e.g. output present without its sidecar, or attempts exist without a finalized winner |
| `COMPLETE` | All expected components present — ready to be worked on by later stages        |

Selection is orthogonal to completeness: an unwanted-but-present product is
`COMPLETE` with `wanted=False` — retained in place, visible in the ledger for
honest reporting, never pending, deleted only via explicit cleanup.

### Uniform recovery reporting

Every phase emits the standard line over its internal ledger:

```text
Recovery: 9 total, 8 wanted (3 complete, 0 partial, 5 absent) — resuming
```

`total` counts every internal row; the state counts group under `wanted`
(`wanted == complete + partial + absent` always holds). Previously-silent
phases (job, probe, chunking) report it too — their ledgers are non-empty.

### YAML sidecars

Sidecars persist payload info slices and phase parameters — never artifact
wrappers. Each phase owns exactly one parameter sidecar (one phase, one
sidecar); per-attempt and per-output sidecars mark pair/output completeness.

| File                  | Contents                                                                                     |
| --------------------- | -------------------------------------------------------------------------------------------- |
| `job.yaml`            | Source locator + content identity: `{path, source {size, token}}`                             |
| `extraction.yaml`     | Stream inventory (info slices), chapters presence, source identity key                       |
| `probe.yaml`          | Frame count, crop, crop provenance, resulting resolution (human-facing, derived `source − crop`), source identity key |
| `chunking.yaml`       | Scene boundaries + the detection parameter (`min_scene_length`) + identity |
| `optimization.yaml`   | Per-mode union (tag `mode: fixed\|search`): mode key (fixed quality map / targets) + common keys    |
|                       | (source, chunk-set, per-strategy args fingerprints, probe facet, sampling) + `summary` rows |
| `encoding.yaml`       | Replay aggregate: winning-limiter table (empty = no targets) + winners frame totals — no keys  |
| `audio.yaml`          | Per-chain identity fingerprints + source identity key (stale outputs swept by listing)         |
| `merge.yaml`          | Summary replay rows + the outputs' `output_dir` (per-output sidecars are the acceptance records) |
| `<chunk>.q<q>.yaml`   | Attempt facts: full measured metrics, sampling, frame count (the quality is the name)       |
| `<chunk>.yaml`        | Winner facts: quality, targeted metrics subset, frame count, `targets_met`                   |
| `<output>.yaml`       | Merged-output facts (frame count, FULL metrics) + provenance — no verdict                    |
| `metrics.yaml`        | Pipeline execution metrics (time/space distribution, convergence stats)                      |

### What this enables

- **Interruption recovery** — re-run the same command; complete artifacts are reused
- **Parameter changes** — change quality targets or add a strategy; only affected work is redone
- **Manual inspection** — all intermediate files are preserved and human-readable
- **No corruption risk** — all writes use `.tmp`-then-rename; a partial write leaves no stale artifact

---

## Quality Search Algorithm

The quality search is fully generic — it works with any codec's quality parameter (CRF for x264/x265, CQ for NVENC, QP for Vulkan, bitrate for VBR).

### Codec quality configuration

```yaml
# In config.yaml — the quality keys of one codec entry; every codec lives under `codecs:`
codecs:
  h265-10bit:
    default_quality: 18.0
    quality_range: [6.0, 30.0]  # [better_end, worse_end]
    quality_granularity: 0.5    # minimum step
    quality_label: "CRF"        # display label (default)
```

A key the config does not declare — a codec entry placed outside `codecs:`, a misspelled key — is an error at load instead of being ignored.

Three of these values are checked at load: `quality_granularity` must be positive, and `default_quality` must be an exact multiple of it and lie inside `quality_range` — the quality search starts from the default quality and records it like every proposal. A narrowed range (`-q`, a profile's `quality_range`) keeps a `default_quality` it excludes by moving it to the nearest bound.

The search algorithm always moves toward `quality_range[0]` to improve quality and toward `quality_range[1]` to reduce it (find efficiency). This works for both CRF-style (lower=better) and bitrate-style (higher=better) codecs.

### The search

`QualitySearch` (`pyqenc/quality.py`) is the one implementation. Every attempt is scored against the targets: `0.0` is early acceptance, a positive score a pass with surplus, a negative score a miss. Attempts live on the granularity grid between the better and the worse endpoint and are handled as integer depths from the better endpoint. After every recorded attempt the search reads its **decision mode** from the records alone and estimates the next point; the proposal is the untried grid point nearest the estimate, never farther than one max step from the last attempt.

| Situation                                                     | Step          | Estimate                                                                                      |
| ------------------------------------------------------------- | ------------- | --------------------------------------------------------------------------------------------- |
| One attempt so far                                            | opening step  | Half of the leftover to the endpoint its result points to                                     |
| A passing attempt with a miss above it (a *bracket*)          | bracket step  | The earliest *crossing* between them, over the targets that fail at the miss                   |
| Every attempt on one side, the endpoint ahead not recorded    | same-side step | The crossing extrapolated beyond the nearest attempt; the endpoint itself when no target gives one |
| Every attempt fails, the better endpoint included             | back-step, once | The midpoint between the endpoint and its nearest attempt                                      |
| Every attempt fails, the best attempt interior (3-point mode) | 3-point step  | The vertex of the parabola through the best attempt and its neighbours; else the midpoint of the larger gap |

A crossing is where a target's straight line through two attempts reaches the target value. Toward the worse endpoint the search follows the nearest crossing — the first target to fail ends the walk; toward the better endpoint the farthest — every target must pass.

The search is done when a passing and a failing attempt are adjacent (the exact boundary), when an endpoint itself has the result that leaves nothing to search, or when no untried grid point is reachable. The winner is the early-accepted attempt; otherwise the passing attempt with the smallest score, among equals the one nearest the worse endpoint; otherwise the best failing attempt, reported with `targets_met: false`.

A soft target is judged as if it were hard, on its **shifted value**: its measured value plus the attempt's budget in the metric's points. The scorer builds the shifted values once per attempt; the search keeps them beside the measured metrics of the attempt and computes every crossing on them, so the end of the funded region is an ordinary crossing. Early acceptance counts the tightest shifted surplus. Reports, sidecars and the verdict taxonomy keep measured values (spec 2026-12-20 budget-shifted-soft-targets).

The measurements behind every choice of the rule are recorded in the [quality search research logbook](research/2026-12-05%20quality-search.md); those behind the funding rule and the search under soft targets, in the [soft-target funding research logbook](research/2026-12-19%20soft-target-funding.md).

The protocol:

```python
def record(quality: Decimal, metrics: TargetedMetrics) -> Decimal | None:
    # Returns next quality value to try, or None when done
```

`None` means the search is done — by early acceptance or because no step applies any more — and stays so.

### Per-chunk encoding loop

```mermaid
flowchart TD
    A("Get initial quality parameter Q\n(codec config default)") --> B["Encode chunk at quality Q"]
    B --> C["Measure metrics\n(VMAF, VIF, SSIM, PSNR)"]
    C --> D["Score attempt\n(pass/fail per target;\ncheck surplus vs acceptance_delta)"]
    D --> E{"Score?"}
    E -->|"= 0\nWINNER\nall targets met within a negligible positive acceptance_delta"| F["Early accept"]
    E -->|"&gt; 0\npass\nall targets met but at some surplus"| G["search.record(Q, metrics)\n→ next Q toward worse quality\n(narrow search space)"]
    E -->|"&lt; 0\nFAIL\nat least one target missed"| H["search.record(Q, metrics)\n→ next Q toward better quality\n(narrow search space)"]
    G --> I{"Next Q\nis None?"}
    H --> I
    I -->|no| B
    I -->|"yes  exhausted"| J{"Any passing\nattempt recorded?"}
    J -->|yes| K["Save best-efficiency passing attempt\nas winning attempt"]
    J -->|no| L["Save best available\n(targets not fully met)"]
    K --> Z
    L --> Z
    F --> Z
    Z("Winner selected")

    classDef terminal fill:#ccf,stroke:#333,stroke-width:2px
    class A,Z terminal
```

Attempt files are named `<chunk>.q<value>.mkv` — the quality value is the search's cache key (exact-name lookup, no resolution component: the name is fully known before encoding begins). Winners are promoted to the static `<chunk>.mkv` / `<chunk>.yaml` names — pure functions of the chunk identity.

---

## Summary Tables

The optimization and merge summaries are ONE comparison table: one persisted
row shape, one renderer, identical mechanics (`pyqenc/summary_tables.py`).

- **`StrategyRow {strategy, size_bytes, metrics}`** — THE row shape persisted
  in both `optimization.yaml` and `merge.yaml`. Metrics are the targeted set
  role over the `MetricStatKey` pair type (the role instance in memory,
  `vmaf-median` display-name keys on disk — `pyqenc/quality_metrics.py` owns
  the closed metric/statistic sets, the names, the chart labels,
  and tolerant parsing). Breadth is the
  per-phase caveat: optimization rows keep the full worst-chunk statistics
  (the anchor re-derivation substrate); merge rows keep the rendered basis
  (the presentation reference's keys).
- **One renderer** over the generic `format_table` util (`pyqenc/utils/tables.py`):
  sub-column cells (` | ` dividers with per-statistic right alignment; the
  dash rules mark the divider crossings with `+`), the folded size cell
  (MB + %Δ), anchor/targets cues, `◆`-marked absolute pairs, a bare marks
  column, and the convention block above the table — the mode-native basis
  line (`anchor: ◎ <name>` / `targets: ◎ configured (VMAF · …)` naming the
  targeted metrics; uncompared tables carry none), then the legend line
  (delta bases, `≈` negligible, mark legend, size tolerance), then a blank
  line. Column widths are value-driven — the header phrase rides above the
  values without inflating the statistic sub-widths. Presentation constants
  are named and switchable.
- **The basis row (◎)**: search mode = the configured targets (riding the
  source row at merge); fixed mode = the anchor with absolute values.
  Strategy rows show per-statistic deltas vs the basis in BOTH modes —
  never averaged across statistics. Absolute pairs carry one `◆`
  attention marker (uncompared tables render absolutes unmarked);
  positive deltas inside the metric's `acceptance_delta` (the same
  negligible band the dominance pruning ignores) render `≈` in place of
  the `+` — as do positive size deltas inside the stated size tolerance
  (the one-sided selection band, optimization tables only); negative
  deltas keep their sign at every magnitude, and only a true zero —
  exact, or rounding away at two decimals — renders bare `0.0`.
- **Anchors are elected per population**: the test anchor at optimization
  (smallest survivor of tolerance-epsilon dominance pruning — size within
  `optimization.tolerance`, every compared statistic within the metric's
  `acceptance_delta`, size as the tiebreak), the merge anchor over the
  full-movie rows at merge. The test anchor's identity flows to merge for
  the anchor-audit line only; its values participate nowhere there.
- **Marks**: selection-only `◀` at optimization; `◀` smallest output plus
  live `✔`/`✘` verdicts (search only) at merge — all derived at render. The
  merge verdict judges the hard targets on the merged output and fails a
  strategy with a winner below its targets (the encoding phase's per-strategy
  winner tally); a soft target below its bar under funding is no miss.
- **Mechanics**: processing runs aggregate facts into rows and persist;
  fast-exit runs load the rows and re-render byte-identically (no output
  re-stat, no recomputation).

---

## Metrics

### Quality metrics

All quality metrics are computed in a **single ffmpeg pass** via a dynamic filter graph:

```mermaid
flowchart LR
    D["distorted"] --> dsplit["split[d0][d1][d2]"]
    R["reference"] --> rsplit["split[r0][r1][r2]"]
    dsplit --> d0(["d0 stream"])
    dsplit --> d1(["d1 stream"])
    dsplit --> d2(["d2 stream"])
    rsplit --> r0(["r0 stream"])
    rsplit --> r1(["r1 stream"])
    rsplit --> r2(["r2 stream"])
    d0 --> vmaf["[d0][r0] libvmaf\n(+ VIF embedded)"]
    d1 --> ssim["[d1][r1] ssim"]
    d2 --> psnr["[d2][r2] psnr"]
    r0 --> vmaf
    r1 --> ssim
    r2 --> psnr
    vmaf --> out["metrics output"]
    ssim --> out
    psnr --> out

    classDef ref fill:#ccf
    class R,rsplit,r0,r1,r2 ref
```

- VIF is always embedded in the VMAF pass via `feature=name=vif` — no separate branch
- PSNR and SSIM use `select='not(mod(n,factor))'` for subsampling; VMAF uses `n_subsample`
- All metrics normalized to 0–100 scale for consistent targeting

**Metrics pipeline:**

```
run_metrics(...)         → FFmpegRunResult (raw log files)
parse_metrics(artifacts) → pd.DataFrame   (raw per-frame values)
normalize_metrics(df)    → pd.DataFrame   (0–100 scale)
compute_metric_stats(df) → ChunkQualityStats (min, p05, p10, p25, med, p75, p90, p95, max, std)
create_unified_plot(df)  → PNG visualization
```

### Pipeline execution metrics

`AppMetricsCollector` (from `pyqenc/app_metrics.py`) is injected into every
phase. It tracks:

- Wall-clock time per operation type (`AppMetricKey` enum)
- Disk space distribution across work-dir subdirectories
- Quality search convergence statistics

Metrics are written to `metrics.yaml` and flushed periodically — they survive interruptions via signal handlers and `atexit`. Use `--no-metrics` to suppress.

---

## Audio Processing

Audio processing is explicit and config-driven, defined by three pieces under `audio:` in config — a **filter** palette, **chains**, and an optional **select** tree. Each **chain** applied to each **selected** track produces exactly one output file named `<stream name> chain=<name>.<ext>`. See the [Audio Processing Guide](./audio-processing.md) for the full user-facing reference.

### The three pieces

| Piece     | Role                                                                                                                                                                                                                            |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `filters` | A palette of named, reusable transformations. Each has a `type` (`peaknorm`, `loudnorm`, `dynaudnorm`, `downmix`, `encode`, `passthrough`) and its own parameters. Dict-merged across config layers.                            |
| `chains`  | Ordered lists of filter names. One chain applied to N selected tracks produces exactly N outputs. No `encode` filter → lossless FLAC; otherwise the last `encode` filter sets the codec/extension. List-replaced across layers. |
| `select`  | An ordered tree (`for`/`exclude`/`prefer`) deciding which extracted tracks are processed; empty (default) = all tracks. Matched against each track's conventional string `lang=<> ch=<> title=<>`.                              |

Filter types are an **open registry** — a new type is one registered class with no edits to the config model or executor. A chain runs as a single combined ffmpeg `-af` invocation, split into extra passes only where a filter needs measurement first (`peaknorm`, `loudnorm`).

The application pass closes with a **stream restore**: `AudioStreamInfo` keeps each track's sample rate and sample format from the probe, and after the last filter the executor appends the fragment `AudioStreamInfo.restore_fragment()` builds — `aresample=<rate>` for a chain naming its codec, `aformat=sample_fmts=<format>:sample_rates=<rate>` for the FLAC output. The rate therefore survives every chain whatever a filter moved (`loudnorm`'s dynamic fallback runs at 192 kHz); the sample format comes back behind the FLAC default, which would otherwise write the filters' float output as 24-bit. A chosen codec takes the format it negotiates. Measurement passes carry the chain alone; a chain without an emitting filter gets no restore.

### Recovery and invalidation

Each chain's fully-resolved definition (inlined filter params + effective output format) is recorded in a per-run sidecar. On rerun, a changed chain is reprocessed, an unchanged chain with its output on disk is reused, and a removed chain's outputs are cleaned up (matched by exact chain name). Selection is recomputed every run and never persisted.

### Audio processing graph

The graph below shows the model: `select` chooses the working track set, and each (track × chain) pair yields one output.

![Audio processing graph](./audio-processing-graph.mermaid)

### Parallelism

Each (track, chain) job runs through the shared bounded runner at `audio.concurrency` (default 1) — one job per output, per-job error containment (a failing chain fails only its own artifact), and per-chain dotted timing under `audio.<chain>`. Audio jobs are lightweight and I/O-bound, so higher concurrency can pay off where video encode jobs would merely oversubscribe the machine.

---

## FFmpeg Runner

All ffmpeg subprocess calls go through `pyqenc/utils/ffmpeg_runner.py`. Direct subprocess calls are not allowed.

```mermaid
flowchart LR
    caller["Phase / Quality\nEvaluator"] -->|"run_ffmpeg(cmd)\nrun_ffmpeg_async(cmd)"| runner["FFmpeg Runner"]
    runner -->|injects flags| ffmpeg["ffmpeg process"]
    ffmpeg -->|stdout progress blocks| runner
    ffmpeg -->|stderr metadata| runner
    runner -->|FFmpegRunResult| caller
    progress["Progress reporting"] ---|"ProgressCallback"| runner
```

The runner:

- Injects `-hide_banner -nostats -progress pipe:1` automatically
- Reads stdout (structured progress blocks) and stderr (metadata/errors) concurrently
- Enforces `.tmp`-then-rename on all output files
- Optionally populates `VideoMetadata` in-place from ffmpeg stderr
- Optionally invokes `ProgressCallback(frame, out_time_s)` for live progress updates
- `run_ffmpeg()` is sync; `run_ffmpeg_async()` is async — both return `FFmpegRunResult`

---

## Key Data Models

All models are Pydantic and derive from `Model` (`pyqenc/base_model.py`), which states what any model guarantees about the data it holds:

- Validation runs on construction, on attribute assignment and on `copy.replace()` — an instance is changed only through `copy.replace()`, whose keyword names are the field names.
- A field the model does not declare is an error, in constructor keywords and in YAML alike: a typo in a config key or in a sidecar key fails loudly instead of doing nothing.
- A fingerprint is taken from `identity_dump_json()`: the canonical JSON without the fields marked `FingerprintExcluded`, on the model itself and on a model it holds directly. The mark sits on the field's own definition; nothing elsewhere lists field names.
- A `Strategy`, a `VideoStreamChunk` and an `EncodedChunk` are frozen values that hash, so a phase keys its tables by the object itself: the encoding phase's pairs are `(VideoStreamChunk, Strategy)`, its winners are grouped under their `Strategy`, and merge and optimization read them the same way — never a display name or a chunk id matched back to the object.

| Model | Purpose |
|-------|---------|
| `AppConfig` | Full validated application configuration (layers: defaults → user → CLI) |
| `Artifact[PayloadT]` | The generic artifact wrapper: typed payload + `state` + `wanted` |
| `File` | A file on disk plus its identity metadata (path + size) |
| `Stream` family | `VideoStream` / `AudioStream` / `SubtitleStream` / `AttachmentStream` — a `File` composed with its typed info slice |
| `ExtendedVideoStream` | The slow facet (frame count + crop) over the base video stream |
| `VideoStreamChunk` | An extended stream bounded by a `[start, end)` timestamp window; owns the chunk-id name family |
| `Fingerprint` | The identity-comparison value type: `{size, token}` — token REQUIRED, authoritative; size an optional belt. Hash tokens only; canonical dumps are never persisted |
| `EncodedChunk` | A winning attempt as a stream, composed with its chunk and strategy; owns both compose-only name families (attempt `<chunk>.q<q>.*`, winner `<chunk>.*`) — the quality value is a sidecar fact, never a payload field |
| `Chapters` / `AudioOutput` / `MergedVideo` | Artifact payloads: the chapter edition, one (track, chain) audio output, one merged output — `MergedVideo` owns its output-name family incl. the per-strategy fixed-quality suffix; `AudioOutput` composes its `ResolvedChain` and is defined in `audio/chain.py` |
| `Strategy` | Encoding strategy (`display_name()`/`safe_name()`/`fingerprint` triple, codec config, resolved ffmpeg args); its `fingerprint` covers what reaches the encoder — the codec's search-steering parameters and config metadata are marked `FingerprintExcluded` |
| `QualityTarget` | Quality constraint: the metric-statistic pair (`identity`) + threshold value; `display_name()` is the typed form (`vmaf-min:~94.9`) |
| `MetricStatKey` | The metric × statistic identity: `display_name()` is the one name (`vmaf-min`), composed from the metric's and statistic's display names; `parse` is its tolerant inverse for external input (owned by `pyqenc/quality_metrics.py`) |
| `MeasuredMetrics` / `TargetedMetrics` | The map roles: the full measured set and its narrowed subset; narrowing goes through `narrowed_to` / the plan's `targeted()` front |
| `CodecConfig` | Encoder configuration (quality range, granularity, max_step, label, profiles) |
| `CropParams` | Crop geometry (top, bottom, left, right pixel offsets) |
| `PhaseOutcome` | `COMPLETED` / `REUSED` / `PENDING` / `FAILED` |

---

## Public API

`pyqenc/api.py` exposes standalone functions per intent, usable without the CLI:

```python
run_pipeline(config, plan, ...)          # terminals (Audio, Merge) — the `auto` intent
extract_streams(config, ...)             # extraction terminal; plan-free; materialize= for `extract`
chunk_video(config, plan, ...)           # chunking terminal
encode_chunks(config, plan, ...)         # encoding terminal
process_audio(config, ...)               # audio terminal; plan-free
merge_final(config, plan, ...)           # merge terminal — the `video` intent
measure_quality(source, work_dir, ...)   # standalone quality measurement
```

All functions accept `work_dir: Path` as a required parameter (no default). The CLI is the only place where `work_dir` defaults to `.`.

---

## Design Decisions

### Artifact-based recovery over a central state file

A central JSON/YAML tracker is fragile — it can go out of sync with the filesystem, and a corrupted tracker breaks resumption entirely. Artifact-based recovery uses the filesystem itself as the source of truth: the presence of a final artifact file (without `.tmp`) is proof of consistency. This also handles configuration changes automatically — phases re-validate their parameters on every run.

### Generic quality parameter abstraction

The quality search algorithm knows nothing about CRF, CQ, or QP specifically. It operates on a `[quality_better, quality_worse]` range with a configurable granularity and optional max step. This makes the same search logic work for x264/x265 (CRF), NVENC (CQ/QP), and VBR bitrate codecs without any code changes.

### Single-pass all-in-one metrics

Running VMAF, SSIM, PSNR, and VIF in separate ffmpeg passes is ~4× slower and requires 4× the I/O. A single pass with a `split[]` filter graph computes all metrics simultaneously. VIF is embedded in the VMAF pass via `feature=name=vif` — no extra branch needed.

### Automatic crop detection

Crop is detected once during the Probe phase. Detection seeks to 50 keyframes evenly spread over the middle 80 % of the film — the head and the tail stay out, since opening logos and closing credits are no guide to the picture area — and runs ffmpeg's `cropdetect` on each. One frame is decoded per seek, so the pass scales with the sample count, not with the film's length. `cropdetect` reports every frame on its own, at its default black threshold: a fraction of the pixel range that follows the source's bit depth, so 10-bit sources are read as reliably as 8-bit ones.

The crop most keyframes show is the result. Fully black keyframes carry no vote, a dark scene's picture reads as border and merely asks for a larger crop that loses the vote, and a tie resolves to the smaller crop. A source whose picture fills the frame in only a minority of scenes (mixed aspect ratios) is therefore cropped to the majority — state the crop with `--crop` for those. The log announces the examination (`Starting crop detection: … — 50 keyframes`), a count-based progress bar follows the seeks, and the result line states the vote, e.g. `Crop: ↑140 ↓140 ←0 →0 (detected from 47 of 50 keyframes)`.

The same crop parameters are stored in `probe.yaml` and applied consistently across all subsequent phases. Crop is applied as an encode-time filter when reading source segments — the source itself is never modified, and quality measurement crops the reference branch identically so the comparison is like-for-like.

### Per-domain concurrency, uniform bounded execution

ffmpeg and modern codecs (x264, x265, SVT-AV1) already scale across all available CPU cores internally — for video encoding and measurement work (the optimization and encoding phases, and the standalone `measure` command) no benefit from concurrency above `1` was measured; those knobs exist for workloads that genuinely leave the CPU underutilized. Audio is the exception: filter chains are single-process, so parallel (track, chain) jobs demonstrably benefit (`audio.concurrency`). All values are validated at config load: `>= 1` and clamped to the machine's CPU count.

Every bounded phase — optimization, encoding, audio, measure — runs the same `run_bounded` machinery: a pre-filtered, input-ordered job list consumed by bound workers, one result per job in input order, identical order at any value. Progress reporting and error containment are the job's own: count-based bars where items are many and substeps non-deterministic (encoding, optimization, audio — one duration-weighted advance per completed item), duration-based bars with in-job ticks where steps are few and deterministic (merge with measurement on, measure — a measurement-opted-out merge turns count-based: measurement is the only duration carrier, and every strategy spans the same source). Dotted app-metrics sub-spans may overlap under concurrency and are judged against their internal sums, never against wall-clock.

### Free-space floor over space estimation

Upfront pipeline-wide space estimation was dropped (0.37.0): predicting every producing phase's output before the run was high-upkeep and never trustworthy. In its place, every produced item — encode attempt, audio output, merged video, materialized extract — passes a free-space floor check at its production site, immediately before the work starts (after any per-item cleanup, so freed space counts). The floor is the `min_free_space` config key (loose human format in — `2G`, `1 GiB` — exact bytes out; default `1 GiB`), and the check reads the free space of the exact filesystem the item writes to.

Two check shapes share one `SpaceGuard.ensure` context manager: `need=0` for items whose size is unknowable beforehand (floor check only), and `need=N` for size-known items (merge: the sum of winner sizes, already an over-estimate; audio: bitrate × duration, or the documented FLAC PCM worst case; extraction: the source size for video, floor-only for audio tracks). Encode attempts take a flat per-attempt reserve (`ATTEMPT_RESERVE_BYTES`, 300 MB): attempt sizes vary by orders of magnitude across chunks and predicting them was ruled not worth the tracking — the flat reserve keeps the concurrency accounting honest, and `min_free_space` absorbs any single attempt outrunning it. Concurrency is handled by accounting, not reservation: in-flight needs stay on a per-filesystem in-memory ledger and are charged to every subsequent check, so bounded workers cannot collectively overshoot. A refused item raises `InsufficientSpaceError`, which the owning phase converts to a one-line `FAILED` result — the loud stop: already-produced artifacts stay valid and the run resumes after space is freed.

### Atomic writes everywhere

All artifact and sidecar writes use `.tmp`-then-rename. A partial write (from a crash or kill signal) leaves a `.tmp` file that is ignored by artifact scanning — the artifact is treated as `ABSENT` and re-produced on the next run. No corruption, no manual cleanup needed.

### Two-name doctrine (display_name / safe_name)

Every named element (stream, chunk, strategy, chain output, merged output) owns exactly one name pair: `display_name()` — the single verbatim generator — and `safe_name()` — the sanitized filesystem form derived from it. No third accessors, no independent on-disk name assemblies. The usage convention is fixed:

- **Filesystem work always uses `safe_name()`** — building paths, comparing against on-disk names, anything that lands on or is read from disk.
- **Everything else uses `display_name()`** — logging, yaml payloads, dict keys, user-facing tables.

The name's owner is also its only composer: nothing outside the owning class may join name parts manually (e.g. `f"{preset}+{profile}"`); consumers take the composed name from the accessor.

The quality hierarchy follows the rule bottom-up — metric → metric-statistic pair → quality target, each composing from the level below (`vmaf` → `vmaf-min` → `vmaf-p10:~96.5`). Its display names are the typed tokens, spelled strictly; `parse` accepts external input loosely. An element whose name never reaches the filesystem owns no `safe_name()` (the pair, the target); the metric does, for its measurement log files. Plot axes and table headers lay the levels out as chart labels (`VMAF`, `50%`) — the one place names are reformed, for a condensed layout.

A named element travels as its class, not as a name string: a str exists only in external input (CLI flags, config, sidecar text) and is parsed at the boundary. Keying a dict or typing a parameter by a name string is a violation.
