# Quality Targeting Guide

<!-- markdownlint-disable MD024 -->

`pyqenc` encodes each video chunk to meet a set of quality targets rather than a fixed bitrate or CRF. This guide explains what metrics are available, how to choose good target values, and how to tune them. Terms follow [glossary.md](glossary.md).

---

## Available metrics

Each metric measures similarity between the source and encoded frame on a 0–100 scale (100 = identical). All metrics are scaled to that range. They capture different aspects of visual quality, and none is sufficient on its own.

### VMAF

VMAF (Video Multi-Method Assessment Fusion) is a Netflix-developed perceptual metric that models the human visual system. It correlates well with perceived quality on typical filmed content.

**Strengths:** Good general-purpose perceived quality indicator. Well-calibrated for broadcast and streaming content. A score of 95+ is generally considered high quality; 98+ is visually near-lossless for smooth content.

**Limitations:**

- Strongly biased toward smooth, clean content. It rewards blurring fine texture (film grain, noise) because a denoised frame looks "cleaner" to its model. If preserving original grain matters, VMAF alone will push toward over-smoothing.
- The first frame of a chunk gets a significantly different score because VMAF lacks motion context at frame 0. This makes `min` and `max` scores unreliable.
- Some content types — title cards, solid-color transitions — hit a VMAF ceiling around 97–97.5 even at very high bitrate. This is a known model limitation, not an encoding problem. `pyqenc` handles this gracefully by accepting the best achievable result if target is unreachable.

### VIF

VIF (Visual Information Fidelity) is actually a component inside the VMAF computation, but `pyqenc` exposes it as a standalone metric. It measures how much visual information is preserved from source to encode.

**Strengths:** Less biased than VMAF toward smooth content. More sensitive to loss of fine texture and grain. A good companion to VMAF when grain retention matters. A score of 90–94 typically gives good retention of original noise structure.

**Limitations:** Less well-known reference points than VMAF. Not a replacement for VMAF — use both together.

### PSNR

PSNR (Peak Signal-to-Noise Ratio) is a classical engineering metric based on mean squared error between frames.

**Strengths:** Stable, reliable, and predictable. Well-understood. Resistant to the content-type biases of VMAF. A median around 44–48 dB typically corresponds to good perceptual quality.

**Limitations:** Does not model human perception — a numerically identical PSNR can look quite different depending on where errors occur. Use as a secondary control alongside perceptual metrics.

### SSIM

SSIM (Structural Similarity Index) measures luminance, contrast, and structure similarity between frames, normalised to a 0–100 scale here.

**Strengths:** Captures structural degradation well. Less pixel-level than PSNR.

**Limitations:** Highly non-linear near 100 — the difference between 98 and 99 is much larger than between 90 and 91 in visual terms. A median of 98+ is generally good; 99+ is near-lossless for typical content. Do not use as a primary metric; it badly correlates with perceived quality on its own.

---

## Why target multiple metrics

A single metric can be fooled. The table below shows a real example where `vulkan-h265-10bit-qp+any` looks excellent by median scores across all four metrics:

| Strategy                     | Size (MB) | PSNR med | SSIM med | VMAF med | VIF med |
| ---------------------------- | --------- | -------- | -------- | -------- | ------- |
| vulkan-h265-10bit-qp+any     | 186.6     | 46.9     | 98.8     | 98.7     | 94.9    |
| nvenc-h265-10bit-cq+p7       | 174.7     | 48.1     | 99.0     | 98.4     | 94.6    |
| nvenc-h265-10bit-vbr+p7      | 136.3     | 47.5     | 98.8     | 98.2     | 93.8    |
| h265-crisp+slow              | 142.2     | 47.5     | 98.8     | 98.5     | 94.3    |
| h265-aq+slow                 | 149.9     | 47.6     | 98.8     | 98.6     | 94.4    |
| h265+slow                    | 146.8     | 47.5     | 98.8     | 98.6     | 94.4    |
| h264+veryslow                | 206.8     | 47.4     | 98.9     | 98.5     | 94.3    |

Yet its minimum scores tell a different story - a VMAF min of 84 and a VIF min of 84 (not in the table). Manual inspection confirmed visible quality problems. Median-only comparison missed them entirely.

## Which statistics to target

`pyqenc` supports several statistics over the per-frame metric scores within a chunk:

| Statistic           | Description              | Notes                                                                                                         |
| ------------------- | ------------------------ | ------------------------------------------------------------------------------------------------------------- |
| `min`               | Worst single frame       | Fragile — a single bad frame (e.g. VMAF frame 0 bias) distorts it. Avoid as a primary target.                 |
| `p05`               | 5th percentile           | Robust worst-case — but on the shortest chunk (24 frames) it covers a single frame.                           |
| `p10`               | 10th percentile          | Robust worst-case. Recommended over `min`/`p05` for VMAF — spans >=2 frames on any chunk with default config. |
| `p25`               | 25th percentile          | Useful for tighter floor control.                                                                             |
| `med`               | Median (50th percentile) | Good general target. Stable per-chunk. Recommended.                                                           |
| `p75`, `p90`, `p95` | Upper percentiles        | Rarely needed for targeting; useful for analysis.                                                             |
| `max`               | Best single frame        | Not useful for targeting; useful for analysis.                                                                |

Metrics are measured on per-chunk basis. So median values in general are quite stable, but a floor (p10) safeguard is recommended.
For VMAF specifically, prefer `p10` over `min`/`p05` due to the first-frame bias.

---

## Target profiles

Quality targets ship as named bundles — **target profiles** (`ultra` / `high` / `medium` / `low`, each all-hard, plus a `~` variant of each — `ultra~`, `high~`, `medium~`, `low~` — marking the two vmaf targets soft) defined in `encoding.target_profiles`, selected by name (`--targets high`) or via `default_target_profile` for a bare run. Raw pairs still work for full control (`--targets vmaf-med:97,...`).

One principle per profile (calibrated on 1080p source, `h265-crisp+slow` fixed runs at CRF 14/18/22/26): **every bar is the anchor run's own measured level** — the vmaf target at the anchor's merged `p10` (vmaf targets use the p10 stat; its `min` carries a first-frame bias, and the p10 level exceeds the p5 median level at every anchor, so no `vmaf-med` bar is shipped — `p10 ≤ median` per chunk means it could never bind), psnr/ssim/vif targets at the duration-weighted p5 of the anchor's per-chunk medians (loose: most of the movie stays at or above the anchor CRF), and psnr/ssim/vif floor safeguards at the anchor's merged min stats (no chunk may measure worse than the anchor's own worst). The crisp anchor carries the grain-preservation focus; there is no per-metric tilt. The full tables live in `default_config.yaml` and [cli-reference.md](cli-reference.md#quality-target-format).

To tune (in order of preference):

1. Pick a different profile: `--targets medium` / `--targets ultra` — or change `default_target_profile`.
2. Edit or add a profile in your config — `target_profiles` dict-merges across config layers, so a local layer can tune one profile or add `anime-high` without retyping the rest.
3. Raw pairs for one-off control.

To increase quality (larger files): raise the most constraining passing target (marked `•` in logs and in winning-limiter distribution summary table of encoding phase, see below) by 0.5–1.0.

To decrease quality (smaller files): lower the most constraining failing target (marked `✘`) by 0.5–1.0.

Tune on a representative sample clip first. Metrics do not linearly map to perceived quality, so small numeric changes can have larger visual effects than expected. As long as intermediate results have not been cleaned up, re-running with adjusted targets only re-encodes the affected chunks.

NOTE: If you have multiple encoding strategies - those targets will not only affect chunk quality search, but also optimal strategy selection.

---

## Soft targets and funding

A `~` prefix on a target's value (`vmaf-min:~92.7`) marks it **soft**: its bar
may be missed by a fundable amount, while hard targets gate unconditionally.
This exists for the skewed case — one metric structurally unreachable on some
content (vmaf floors on dark or grainy scenes are the classic) used to drag
those chunks' search all the way to the quality floor, parking a huge file
next to its CRF 16–20 siblings.

A soft miss passes when two normalized numbers agree: its **cost**
(`shortfall / comparison_range`, the worst soft miss) fits the **budget** —
the smallest of the passing hard targets' surplus contributions, scaled by
`encoding.funding_scale` and capped at `encoding.funding_max` (the scale
applies first; the maximum is the absolute cap on the normalized budget, so
it alone bounds how deep a funded miss can be — at the shipped 0.25, 4 VMAF
points). A surplus contribution is the surplus over the smaller of the
comparison range and the **leftover range** above the bar (`100 − bar`):
near the metric maximum every point of surplus is expensive, and over the
full range it would count for nothing. A passing soft target never adds to
the budget, and no budget exists while any hard target fails. Funded
attempts and winners are visible as `≈` states (a `fund` column in the
winning-limiter distribution) with their deficits shown — they are not
SUBOPTIMAL. Simulation over 913 recorded chunks (two sources) shaped the
mechanism; live both-soft runs on dark content (2026-12-09) moved the budget
aggregation from mean to min — the tightest passing hard target now gates
the funding, repairing the vmaf-min floor while keeping roughly a third of
chunks funded. Soft targets were then taken out of the budget (2026-12-11):
with min or mean, a soft target that barely passes collapsed the budget and
failed attempts that were better on every metric. Surpluses were then
measured against the leftover range and the miss allowance dropped
(2026-12-18): over the full comparison range a bar near the maximum left
almost nothing to fund with — on the recorded attempts ultra~ funded 296
attempts where low~ funded 579.

The search judges a soft target as if it were hard, on its **shifted value**:
the measured value plus the attempt's budget, in the metric's points. A
shifted value reaches the bar exactly when the miss fits the budget, so the
verdict, the crossing the walk interpolates and early acceptance all read one
set of values and the walk keeps no rule of its own for soft targets. Early
acceptance counts the distance to the *funding* edge: an attempt is accepted
when the tightest target's shifted surplus is within its acceptance delta —
for a funded soft target that is the leftover budget in its points — and a
soft target that still passes on its measured value never accepts early
while a budget exists. Until 2026-12-20 the walk accepted a soft miss within
its acceptance delta of the bar and stopped up to 12 steps short of the
cheapest passing quality; on a uniform grid of real attempts the shifted
values land within one step on every chunk, with fewer attempts than under
all-hard targets.

Shipped profiles are all-hard; each carries a `~` variant (`high~` and so on)
marking vmaf-p10 and vmaf-min soft — the same mark as on a single target, and
safe to type unquoted because a shell expands a tilde only at the start of a
word. Softness is adjustable per target or per profile layer, in any
composition.

One limit follows from the rule: a target set with **no hard target** cannot
fund anything. The budget is built from hard targets only, so with none it is
empty and `~` has no effect — every soft target then behaves as a hard one.
The shipped profiles all carry nine hard targets, so this bites a custom
target set made of soft targets alone (`--targets "vmaf-min:~95"` is one).
How to give such a set a budget without destabilizing the scoring again is an
open question (TODO 199); the research is recorded in the [soft-target
funding research logbook](research/2026-12-19%20soft-target-funding.md).

## Winning-limiter distribution

At the end of the encoding phase `pyqenc` prints a per-strategy summary that groups every chunk's winning attempt by its **limiter** — the target that decided the outcome for that chunk: the tightest satisfied target on a passing chunk, or the worst-missed target on a chunk whose search ended without a pass. The per-attempt `•`/`✘` markers aggregate into this table. It is also persisted in `encoding.yaml` and re-printed verbatim on fully-reused runs.

```text
Winning-limiter distribution
----------
｟h265-crisp+ultrafast ｠ — 107 chunks
  Limiter            pass •         miss ✘     share    med CRF
  vmaf-median            40       6 (-0.2)     43.0%       10.0
  vif-median             41              0     38.3%       13.0
  vif-min                 7              0      6.5%        9.0
  vmaf-min                6       1 (-4.7)      6.5%       10.5
  psnr-median             4              0      3.7%       16.0
  psnr-min                2              0      1.9%       13.0
----------
｟h265+ultrafast ｠ — 107 chunks
  Limiter            pass •         miss ✘     share    med CRF
  vmaf-median            39       6 (-0.2)     42.1%       10.0
  vif-median             40              0     37.4%       13.0
  vmaf-min                8       1 (-4.6)      8.4%       11.5
  vif-min                 7              0      6.5%        9.0
  psnr-median             4              0      3.7%       16.0
  psnr-min                2              0      1.9%       13.0
```

Columns:

| Column    | Meaning                                                                                                                                                                                     |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pass •`  | Passing chunks whose tightest target is this limiter.                                                                                                                                       |
| `miss ✘` | Chunks that exhausted the search without passing, limited by this target. The parenthesized number is the **median deficit** — how far below the target the misses landed, in metric units. |
| `share`   | Percentage of the strategy's chunks in this row.                                                                                                                                            |
| `med <label>` | Median winning quality value of the row's chunks. The column is labeled with each strategy's own knob label (`med CRF`, `med CQ`, `med QP`, `med Mbit/s`).                                              |

How to read it for tuning:

- **Small deficits** (`-0.2` above) are near-misses: lowering that target by the deficit flips those chunks — the cheapest tuning lever visible in the table.
- **Large deficits on `min` statistics while the medians pass** (the `vmaf-min` rows above: `-4.7`/`-4.6` with `vmaf-median` dominating the passes) mark content the metric structurally punishes — VMAF's grain and first-frame biases — not a tuning problem. This is also what later surfaces as the merged-output `vmaf-min` target-miss warning.
- **Compare strategy groups**: the median-quality column shows where each strategy's quality values land under the same targets — a grain-preserving profile converging at lower CRF on `vif` rows while a plain profile binds on `vmaf` is the grain-retention trade-off made visible.
- Most chunks are limited by vmaf and vif - those are the points to tune if you want to lower quality and resulting size.

---

## Narrowing the quality search range

By default the quality search explores the full range declared on the codec — e.g. CRF 6–30 for h.265. For most content that's fine. But you may want tighter control:

- **Avoid extreme values.** CRF 6 on h.265 produces enormous files. Constraining to CRF 12–24 keeps the search focused.
- **Pin the knob for a run.** The `-q` CLI override (see [Fixed-quality mode](#fixed-quality-mode-q)) pins the knob without touching the config; a collapsed `quality_range` profile is the legacy config-side equivalent.
- **Per-content tuning.** Film grain, anime, and clean CGI converge at different CRF bands. A narrowed profile encodes more predictably for a specific type of content.

### Adding a local profile with a range override

Create or edit a `pyqenc.yaml` in your project directory (`pyqenc config . -y` copies the active config as a starting point). Add your profile under `profiles` — only the fields you want to change are needed:

```yaml
profiles:
  h265-tight:                # NEW profile — needs full profile fields
    codec: h265-10bit
    description: "Basic h.265 with a tighter CRF band"
    extra_args: []
    quality_range: [12.0, 24.0]   # narrows the codec's default [6.0, 30.0]

  h265-crisp:                # OVERRIDING an existing profile — only add what changes
    quality_range: [18.0, 18.0]   # collapsed range — legacy fixed-knob form; prefer -q 18
```

Then use it:

```sh
pyqenc auto movie.mkv --strategies h265-tight -y
pyqenc auto movie.mkv --strategies "h265*" -y   # picks up any overridden h265 profiles too
```

### Constraints

- The profile range must be a **subset** of the codec's declared range — only narrowing is allowed. A range that extends beyond the codec's bounds raises a `ValidationError` at startup.
- Direction is preserved: for CRF/CQ/QP codecs `[better, worse]` means `[low_crf, high_crf]`; for VBR codecs it means `[high_bitrate, low_bitrate]`.
- Both endpoints must be exact multiples of the codec's `quality_granularity` — the search can attempt a range boundary verbatim, so a misaligned endpoint would reach the encoder unquantized.
- A collapsed range (`min == max`) fixes the run — quality search is skipped but not the pipeline: chunking, resumption, and merge still work normally. This is the legacy form of a fixed run; `-q <value>` is the ergonomic path.
- To affect all profiles that share a codec, override `quality_range` under `codecs:` instead of under `profiles:`. The profile-level override is preferable when you want per-profile control without changing the shared codec definition.

## Fixed-quality mode (`-q`)

The second operating mode: pin the quality knob (CRF/CQ/QP, or Mbit/s for the
VBR-labelled codec) to a known value and encode, using pyqenc for chunking,
resumability and measurement — not for search.

```sh
pyqenc auto movie.mkv -q 18 -y                       # pin every matched strategy at 18
pyqenc auto movie.mkv -q 18:24 -y                    # constrain the search band (order-free: 24:18 works too)
pyqenc auto movie.mkv -q 18 -y --strategies "h265-aq+ultrafast,h264+ultrafast"
```

The pair separators `:`, `-` and `..` are all accepted (`18:24`, `18-24`,
`18..24`). The override applies uniformly to every matched strategy and
replaces any profile-level `quality_range` (precedence: CLI > profile > codec
bounds); it must stay within each codec's range, and every endpoint must sit
on each matched codec's granularity grid (`-q 18.5` with an integer-step
codec such as AV1 fails at startup naming the nearest aligned values).

### What changes in a fixed run

- **The mode is derived, never declared.** A run is fixed iff every resolved
  strategy's effective range is a single point. A collapsed config profile
  and `-q 18` are the same thing through one door; mixing collapsed and
  ranged strategies stops loudly before any phase runs.
- **One attempt per chunk.** The per-chunk quality search is disabled — each
  chunk encodes exactly once at the fixed value and is accepted
  unconditionally. Resumability is untouched: attempts are keyed by
  quality-embedded filenames as always.
- **A WARNING banner** declares what a fixed run does not guarantee: strategy
  sizes are compared at *nominally* equal knob, and knob scales are **not**
  comparable across encoder families (h264 CRF ≠ h265 CRF ≠ AV1 CRF). The
  merged-output measurement remains the final check.
- **Compared runs (optimization on, multiple strategies):** strictly-dominated
  strategies (bigger **and** no better on any measured metric) are pruned;
  every **survivor** is fully encoded — no auto-pick, no composite score.
  The smallest survivor becomes the measurement **anchor**: its min-across-
  test-chunks metrics form the anchor target set against which the other
  survivors are shown as size and metric deltas in the optimization table.
  `--no-optimize` runs skip the phase entirely — attempts encode unmeasured,
  the merged-output measurement remains. A single-strategy run keeps the
  test population and elects its only strategy as the anchor (§123) — the
  substrate the target-profile calibration recipe runs on.
- **Cleanup is blocked.** A fixed run with `--cleanup` (level INTERMEDIATE or
  above) hard-stops before any work: attempts in `encoding/` are the
  re-derivation substrate for fixed re-runs, and cleanup would delete them —
  winners alone cannot re-derive after a value change or interruption.

### Iterating on the value

"Try CRF 18, look, adjust, re-run on the same work dir" costs only the new
encodes. Every fixed start wipes the winner layer (`encoded/`) wholesale and
re-derives it from the attempt workspace — nothing about the fixed value is
persisted. Merged outputs carry the knob in their name
(`<movie> <strategy> CRF=18.0.mkv` — label + value quantized to the
strategy's granularity), so switching to `-q 20` merges fresh outputs
while your q18 results stay on disk untouched:

```sh
pyqenc auto movie.mkv -q 18 -y    # encode at 18
pyqenc auto movie.mkv -q 18 -y    # re-run: near-zero work (re-promotion from attempts)
pyqenc auto movie.mkv -q 20 -y    # new value: only the q20 encodes run;
                                  # q18 attempts stay on disk, unwanted but intact
```

Configuration targets do not drive any decision or verdict in a fixed run —
encoding presentation judges winners against the anchor targets
(the anchor's min-across-test-chunk p10 and median values per metric;
compared runs) or shows absolute values (uncompared runs), and the merged
phase suppresses the config-target missed-targets warning.
