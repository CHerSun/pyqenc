# CLI Reference

<!-- markdownlint-disable MD024 -->

## Commands

The command set is intent-based — you say what you want done:

```sh
# intents
pyqenc auto    <source_video> [options]   # Everything: base extraction + audio processing + the video chain
pyqenc video   <source_video> [options]   # The video chain only
pyqenc audio   <source_video> [options]   # Audio processing only
pyqenc extract <source_video> [options]   # Materialize all streams from the source into standalone files
# tools
pyqenc measure <source_video> [targets]   # Measure quality metrics
pyqenc config  [target_dir]               # Copy active config for customization
```

Use `pyqenc --help` or `pyqenc <command> --help` for full argument lists.

`video` and `audio` are complimentary and form `auto` intent.

---

## Base Options

Applies to all subcommands.

| Option              | Description                                           | Default |
| ------------------- | ----------------------------------------------------- | ------- |
| `--work-dir PATH`   | Working directory for intermediate files and state    | `.`     |
| `--log-level LEVEL` | Logging level: `debug`, `info`, `warning`, `critical` | `info`  |

## Execution Options

Applies to all pipeline subcommands (`auto`, `video`, `audio`, `extract`).

| Option          | Description                                                                                                                                                                                                        | Default |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------- |
| `-y, --execute` | Actually execute phases (omit = dry-run preview)                                                                                                                                                                   | dry-run |
| `--force`       | On source-file mismatch or unrecoverable config changes in execute mode: delete all intermediate artifacts and reset state to start anew                                                                           | off     |
| `--cleanup`     | Delete workspace files per artifact after completion. `--cleanup all`: also remove remaining intermediate directories after full pipeline success. Not available on `extract` — materialized files are the product | off     |
| `--no-metrics`  | Suppress process metrics.yaml output (pipeline run stats). Does not affect quality metrics measurements.                                                                                                           | off     |
| `--concurrency N` | Concurrency for bounded work — sets every config knob (encoding, audio, measurement); each phase consumes its own. Values above the CPU count are clamped. Per-domain control: edit the config file. Applies to `auto`, `video`, `audio`, `measure`. | from config (`1`) |

### Concurrency

Every concurrency knob defaults to `1` — no concurrency.

- **`audio.concurrency`** — benefits from concurrency: audio filter chains are single-process, so parallel (track, chain) jobs put the extra cores to work (measured ~2× faster wall at 4 jobs; the exact effect depends on the machine).
- **`encoding.concurrency`** (video chain: optimization + encoding) and **`measurement.concurrency`** (`measure` command) — no measured benefit above `1`: ffmpeg already scales encoding and metric computation across the CPU. Raise only if you observe real CPU underutilization on your workload.

---

## `auto` / `video` Options

### Quality & Strategy

These options apply to `auto` and `video` (the video chain resolvers).

| Option                    | Description                                                                                                                                                                    | Default                            |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------- |
| `--targets TARGETS`       | Quality targets: a target profile name or raw pairs (see [Quality Target Format](#quality-target-format))                                                                       | `default_target_profile` from config (`high`) |
| `--strategies STRATEGIES` | Encoding strategies (see [Strategy Format](#strategy-format))                                                                                                                  | from config (`h264*,h265*`)        |
| `-q, --quality V`         | Quality knob override for every matched strategy: a single value (`18`) pins it — a [fixed-quality run](./quality-targeting.md#fixed-quality-mode-q) with the per-chunk search disabled; a pair (`18:24`, `18-24`, `18..24`, order-free) constrains the search band. Replaces profile-level `quality_range` | off (config ranges) |
| `--no-optimize`           | Disable optimization — produce output for all strategies. Fixed runs skip the optimization phase and attempt measurements entirely (nothing eliminates, no anchor judges the attempts); the merged-output measurement stays unless `--no-measure` | `False` (optimization enabled)     |
| `--no-measure`            | Skip quality measurements — always the merged-output one, plus all attempt measurements on fixed runs; see [Measurement Opt-Out](#measurement-opt-out---no-measure) | `False` (measurements enabled)    |
| `--sampling N`            | Frame sampling for quality measurement: every N-th frame. Lower = more precise but slower. Measurements precision directly affect encoding results. sampling=1 is recommended. Short chunks automatically use a lower factor (keeps >=20 VMAF readings after the first-frame exclusion from the statistics). | from config (`1`)                  |
| `--no-visual-hash`        | Disable emoji visual-hash prefix on chunk log lines                                                                                                                            | off                                |
| `--scale W[xH]`           | Scale the encoded output to this resolution (the archive-shrink tool). Crop is applied first; no upscaling (except a deliberate `exact`); a target the source already satisfies is a no-op. The scaler is `encoding.scale_algorithm` from config (`lanczos`) | off                                |
| `--scale-mode MODE`       | How `--scale` maps onto the cropped source: `contain` (default) fits inside the box preserving the displayed aspect; `cover` scales down to the minimum size reaching the box on both axes; `exact` uses `WxH` verbatim — aspect may change by design (the fix-distorted-aspect tool) and the output snaps to square pixels | `contain`                          |

### Measurement Opt-Out (`--no-measure`)

One rule decides every skip: measurement runs iff something consumes it — a
decision (the per-chunk search steering, the elimination's test population)
or reporting (judged attempts, the merged-output measurement). `--no-measure`
opts out of the reporting half.

- **Searched runs:** merged-output measurement is skipped; everything else is
  unchanged — the search itself still measures (it steers by the results).
- **Fixed runs:** attempts are measured only for the judged reporting an
  anchor makes meaningful — optimize and measurement both on. `--no-optimize`
  skips the optimization phase entirely: attempts encode unmeasured while the
  merged-output measurement remains. `--no-measure` skips attempts on every
  fixed run; the phase itself still runs when an elimination needs it
  (optimize on, multiple strategies), feeding on its own measured test
  population while attempts and merged outputs go unmeasured.

Runs with unmeasured attempts write no attempt or winner sidecars — winners
are video-only, and same-flag reruns resume from them directly. A later run
with measured attempts sees those winners as pending and re-measures the
existing videos in place (never re-encodes). Fixed runs of any kind also skip
the per-chunk quality-knob plot at merge (the knob is constant, the plot
would be a flat line).

When measurements are skipped the log says so and points at the escape hatch:
run `pyqenc measure <output>` afterwards for quality metrics on exactly the
outputs you care about.

### Cropping

| Option            | Description                                                                            | Default     |
| ----------------- | -------------------------------------------------------------------------------------- | ----------- |
| `--crop "VALUES"` | Manual crop: `"top,bottom"` or `"top,bottom,left,right"`. Use `"0,0"` for no cropping. | Auto-detect |

Automatic crop detection examines 50 evenly spread keyframes with ffmpeg's `cropdetect` filter and applies the crop most of them show; the log states the vote. A source with mixed aspect ratios — the picture filling the frame in only some scenes — needs an explicit `--crop`. The same crop parameters are applied consistently across all phases. Source remains untouched.

> NOTE: ⚠ Change of cropping value midway requires full re-encode.

### Stream Filtering

Applied during the extraction phase, use dry-run to preview. Applies to all
pipeline subcommands (`auto`, `video`, `audio`, `extract`).

| Option            | Description                      | Example            | Default      |
| ----------------- | -------------------------------- | ------------------ | ------------ |
| `--include REGEX` | Regex pattern to include streams | `"\b(RUS\|ENG)\b"` | Include all  |
| `--exclude REGEX` | Regex pattern to exclude streams | `"comment"`        | Exclude none |

> Audio processing (filters, chains, track selection) is configured under `audio:` in your config file, not via CLI flags. See the [Audio Processing Guide](./audio-processing.md).

### Chunking

Chunks are timestamp windows computed directly from the source — no intermediate copy or lossless re-encode is produced. Boundaries come from a statistical splitter (the Hampel descent) over the per-frame content-score trace; the minimum scene length is the only tuning surface.

| Option                      | Description                                                                                                                            | Default              |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | -------------------- |
| `--min-scene-length FRAMES` | Hard minimum scene length in frames, more than 12 — the only length ruler; the splitter stops at statistical uniformity. | from config (`15`)   |

---

## `extract` Subcommand

Materializes streams from the source into standalone files under
`<work-dir>/extracted/` — every kind matching the include/exclude filters:
subtitles, attachments, chapters, and the pass-through video and audio
tracks that processing runs consume directly from the source. Video and
audio land remuxed into Matroska containers — `.mkv` and `.mka` — so any
codec works and the stream's timestamps are kept.

The dry-run prints the stream table, the per-stream destinations, and the
planned cost bound before anything is written; `-y` materializes. No
`--cleanup` (the files are the product), no quality or crop options.

```sh
pyqenc extract source.mkv -y                      # everything
pyqenc extract source.mkv --exclude "video-" -y   # everything except video
pyqenc extract source.mkv --include "eng" -y      # English-named streams only
```

Materialized files are facts: a later processing run in the same workdir
neither consumes nor deletes them.

---

## `config` Subcommand

Copies the active configuration file to a target location for customisation.

```sh
pyqenc config              # Preview copy to ~/.config/pyqenc/config.yaml (user home)
pyqenc config .            # Preview copy to ./pyqenc.yaml (current directory)
pyqenc config /some/dir    # Preview copy to /some/dir/config.yaml
pyqenc config -y           # Actually copy the config
```

Config search order (first found wins):

1. `./pyqenc.yaml` (current directory)
2. `~/.config/pyqenc/config.yaml` (user home)
3. Built-in defaults (embedded in the package)

---

## Quality Target Format

**Format:** a target profile name (`high`, or its soft variant `high~`) or `metric-statistic:value[,...]`

`--targets` accepts either form; raw pairs parse first, and a value that is
neither valid pairs nor a profile name fails listing the available profiles.

A metric-statistic pair may appear once in a set, whichever way the set is
given — `--targets` or a `target_profiles` entry. A set with two bars on one
pair is rejected when the plan is built (`Invalid configuration: The targets
name the metric-statistic pair 'vmaf-min' twice …`). One metric may still be
targeted under several statistics (`vmaf-min:95,vmaf-p10:96.5`).

### Soft targets

A `~` prefix on a pair's value (`vmaf-min:~92.7`, also valid in
`target_profiles` entries) marks the target **soft**: its bar may be missed by
a fundable amount. Hard targets (no marker) gate unconditionally. A soft miss
passes when its cost — the miss over its `comparison_range` — fits the budget:
the passing targets' surpluses (each the surplus over the smaller of
`comparison_range` and the room up to 100 above the bar) averaged over every
target, scaled by `encoding.funding_scale`, then capped at
`encoding.funding_max`. Hard and soft targets feed the budget alike; a set of
soft targets alone funds from the ones that pass. Funded attempts and winners
log with the `≈` glyph and appear as a `fund ≈` state in the winning-limiter
distribution; unfunded misses behave as ordinary misses.
See [quality-targeting.md](quality-targeting.md) for the reasoning.

### Target profiles

Named bundles of targets defined in `encoding.target_profiles` (dict-merged
across config layers — a local layer can tune one profile or add its own
without retyping the rest). One principle: **every bar is the `h265-crisp`
anchor run's own measured level** (calibrated on 1080p animation) — the
vmaf target at the anchor's merged `p10` (vmaf targets use the p10 stat;
its `min` carries a first-frame bias, and the p10 level exceeds the p5
median level at every anchor, so no `vmaf-med` bar is shipped — it could
never bind), psnr/ssim/vif targets at the duration-weighted p5 of the
anchor's per-chunk medians, and psnr/ssim/vif floor safeguards at the
anchor's merged min stats. The crisp anchor carries the grain-preservation
focus; no per-metric tilt.

| Profile  | Anchor CRF | `vmaf-p10` | `psnr-med` | `ssim-med` | `vif-med` |
| -------- | ---------- | ---------- | ---------- | ---------- | --------- |
| `ultra`  | 14         | 96.5       | 48.6       | 99.0       | 95.7      |
| `high`   | 18         | 95.3       | 46.4       | 98.5       | 93.5      |
| `medium` | 22         | 93.8       | 44.4       | 97.8       | 90.9      |
| `low`    | 26         | 91.6       | 42.2       | 97.1       | 88.4      |

Each profile also carries floor safeguards — `psnr-min` /
`ssim-min` / `vif-min` (vmaf needs no min floor: its `p10` target above
already plays that role, and its `min` carries a first-frame bias) — see
`default_config.yaml`.

A bare run uses `default_target_profile` (`high`). A profile is ignored on
fixed runs (`-q <value>`): those judge by the runtime-elected anchor, and
combining explicit `--targets` with a single-point `-q` is rejected at
startup.

### Metrics

| Metric | Scale                       | Notes                                                                                                                             |
| ------ | --------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `vmaf` | 0–100                       | Main perceived quality metric. Biased toward smooth content — combine with `vif` if film grain matters. Good quality is ~95+      |
| `vif`  | 0–100                       | Visual Information Fidelity. Embedded in the VMAF pass. Less biased than VMAF for noisy/grainy content. Good quality is ~90+.     |
| `psnr` | 0–100 (clipped, dB scale)   | Good quality is typically in 40–60 dB range. Stable and reliable, but doesn't directly correlates with perceived quality.         |
| `ssim` | 0–100 (normalized from 0–1) | Non-linear scale, compressed near 100. Good quality is ~98+. Use as a secondary control. Badly correlates with perceived quality. |

### Statistics

| Statistic       | Description                                                     |
| --------------- | --------------------------------------------------------------- |
| `min`           | Minimum across all frames — avoid, sensitive to outliers        |
| `p05`           | 5th percentile                                                  |
| `p10`           | 10th percentile — **recommended over `min`**                    |
| `p25`           | 25th percentile                                                 |
| `med`, `median` | Median (50th percentile)                                        |
| `p75`           | 75th percentile                                                 |
| `p90`           | 90th percentile                                                 |
| `p95`           | 95th percentile                                                 |
| `max`           | Maximum across all frames — avoid, often useless for measuring. |

> NOTE: `vmaf-min` is unreliable due to a first-frame bias (VMAF lacks motion context on frame 0). Use `vmaf-p10` instead, it should be more stable. See [quality-targeting.md](quality-targeting.md) for a detailed discussion.

### Examples

```sh
# Override with a single metric
--targets vmaf-p10:95

# Multiple targets (any failing target forces higher quality)
--targets vif-med:92,vmaf-p10:95,psnr-med:45,ssim-med:98

# Higher quality targets for near-lossless archival
--targets vif-med:94,vmaf-p10:97,psnr-med:48,ssim-med:99
```

When omitted, the config defaults apply (the `default_target_profile`).

---

## Strategy Format

**Format:** `profile[+preset][,profile[+preset],...]`

A strategy combines a profile (the encoding configuration) with a preset (the encoder speed/quality tradeoff). The profile part is required; the preset part is optional — omit it to use each codec's configured `default_preset`.

Strategy names in logs and on disk are composed in the same way - `profile+preset`.

### Profiles

Profiles define the codec and optional extra encoder tuning. Each profile references a codec and may add extra ffmpeg arguments.

**Built-in profiles:**

| Profile                     | Codec      | Description                                                                |
| --------------------------- | ---------- | -------------------------------------------------------------------------- |
| `h264`                      | h264-8bit  | h.264 8-bit, no extra tuning                                               |
| `h265`                      | h265-10bit | h.265 10-bit, no extra tuning                                              |
| `h265-crisp`                | h265-10bit | h.265 10-bit tuned for crisp edges and fine detail — cartoons or grain     |
| `h265-aq`                   | h265-10bit | h.265 10-bit with adaptive quantization (crisper, better dark area detail) |
| `h265-grain`                | h265-10bit | h.265 10-bit with the native grain tune — for live-action film grain       |
| `h265-animation`            | h265-10bit | h.265 10-bit with the native animation tune — hand-drawn line art          |
| `nvenc-h265-10bit-cq`       | nvenc CQ   | HEVC NVENC GPU encoding — CQ mode. Requires NVIDIA GPU.                    |
| `nvenc-h265-10bit-vbr`      | nvenc VBR  | HEVC NVENC GPU encoding — multipass VBR mode. Not recommended.             |
| `vulkan-h265-10bit-qp`      | vulkan QP  | HEVC Vulkan GPU encoding — QP mode. Strongly not recommended.              |
| `av1`                       | av1-10bit  | AV1 10-bit, no extra tuning                                                |
| `av1-grain`                 | av1-10bit  | AV1 10-bit tuned to preserve original grain                                |
| `fgs-av1-light/medium/high` | av1-10bit  | AV1 10-bit with Film Grain Synthesis at varying strength                   |

Additional profiles can be defined in the configuration file. Profile names must not contain `+`.

> NOTE: There is no default h264 10-bit profile — h.264 is not well-suited for 10-bit. Similarly, there is no h.265 8-bit profile — h.265 is tuned for 10-bit and should be used even with an 8-bit source.

> NOTE: Currently there's no color space management implemented. You need to control that yourself.

### Presets

Presets control encoder speed vs quality tradeoff and are defined per codec. Each codec declares a `default_preset` used when the preset is omitted from a strategy pattern.

**h.264 / h.265:** `ultrafast`, `superfast`, `veryfast`, `faster`, `fast`, `medium`, `slow`, `slower`, `veryslow`, `placebo`
- h.264 default: `veryslow` (affordable on modern CPUs, good benefit)
- h.265 default: `slow` (veryslow is too slow for most use cases)

**nvenc (GPU):** `p1`…`p7` — default: `p7` (highest quality; speed difference between presets is negligible on modern GPUs)

**AV1 (SVT-AV1):** `0`…`13` — default: `4` (good speed/quality balance; `2` or lower is recommended for grain retention profiles)

### Pattern Syntax

```sh
--strategies h265-aq               # h265-aq with its default preset (slow)
--strategies h265*                 # all h265* profiles with their default presets
--strategies h265-aq+slow          # h265-aq with explicit slow preset
--strategies h265*+slow            # all h265* profiles with slow preset
--strategies h265*+*               # all h265* profiles with all their presets
--strategies "*"                   # all profiles with their default presets
--strategies "*+*"                 # all profiles with all presets
--strategies h265-aq,h264          # multiple patterns, comma-separated
```

> NOTE: Some shells require quoting for wildcards and asterisks: `"h265*"`, `"*"`, `"*+*"`

### Optimization Phase

By default, pyqenc tests all specified strategies on a subset of chunks (the test basis — `optimization.basis` in the config: coverage % of chunks, minimum count, head/tail skips), then encodes the full video using only the strategy(ies) with the smallest output size that still meets quality targets. Strategies within the size tolerance (`optimization.tolerance`) of the best size are also selected.

Use `--no-optimize` to skip optimization and produce one output per strategy.

---

## `measure` Subcommand

Measure quality metrics between a source and one or more encoded videos.

```sh
pyqenc measure <source_video> [<distorted_video> ...] [options]
```

> NOTE: ORDER MATTERS — swapping source and distorted produces incorrect metrics (VMAF is not symmetric).

With no distorted videos — or with `--no-measure` — the command runs in screenshots-only mode: every listed video gets its screenshots, nothing is measured (no metrics, plots, or sidecars); useful when a pipeline run already measured the outputs.

Outputs go under `<work-dir>/measure/`:

- Per-distorted-video measurement YAML sidecar
- Per-distorted-video quality plot
- Screenshots from source and each distorted video

| Option             | Description                                                                  | Default              |
| ------------------ | ---------------------------------------------------------------------------- | -------------------- |
| `--no-measure`     | Skip quality measurement — screenshots only for every listed video (no metrics, plots, or sidecars) | measurements on     |
| `--sampling N`     | For metrics measure every N-th frame (tradeoff: speed vs accuracy)           | from config          |
| `--screenshots N`  | Number of screenshots per video (caps the total in interval mode)            | `20`                 |
| `--every INTERVAL` | Screenshot interval (e.g. `"30s"`, `"5m"`) instead of count mode             | —                    |
| `--include-edges`  | Include frame 0 and the last frame in screenshot positions (count mode only) | off                  |
| `--scale W[xH]`    | Scale both videos to this resolution for a common measuring scale (crop applied to the source first; screenshots unaffected); `--scale-mode` selects the mapping, exactly like on `auto`/`video` | no scaling           |
| `--crop PARAMS`    | Crop parameters (same format as `auto`)                                      | auto from probe.yaml |
