# Audio Processing Guide

<!-- markdownlint-disable MD024 -->

`pyqenc` processes each source audio track through explicit, user-defined recipes. You describe what you want with three pieces of config under `audio:` — a **filter** palette, a set of **chains**, and an optional **select** tree — and pyqenc produces exactly the outputs you asked for. There is no combinatorial fan-out: one chain applied to one track produces one file. (Tracks are consumed directly from the source — "extracted" below means enumerated at extraction, not materialized to files; `pyqenc extract` is the command that writes standalone audio files.)

The guiding principle is source fidelity: unless a filter explicitly changes something (channel count, loudness), everything else — sample rate, bit depth, timing — is preserved.

---

## The three pieces

```mermaid
flowchart LR
    T["Source audio tracks"] --> S["select<br/>(which tracks to process)"]
    S -->|working track set| X["chains x tracks"]
    P["filters<br/>(named palette)"] --> C["chains<br/>(ordered filter recipes)"]
    C --> X
    X --> O["outputs<br/>stream name chain=name.ext"]
```

- **filters** — a palette of named, reusable transformations. Each filter has a `type` and its own parameters. Defined as a mapping, so you can add or tune one filter in a later config layer without redefining the whole palette (dict-merge).
- **chains** — ordered lists of filter names. A chain is a recipe; applied to N selected tracks it produces exactly N outputs. Defined as a list that a later config layer replaces wholesale (list-replace).
- **select** — decides which source tracks get processed at all. Empty (the default) means every audio track. Also list-replace across layers.

All three live under the top-level `audio:` key in your config. See `pyqenc/default_config.yaml` for the shipped starter palette. Because the palette dict-merges across config layers, tuning a bundled filter only requires stating the changed param in a higher layer — the rest of the entry is inherited from the base.

---

## Filters

A filter definition is `{type: <type-id>, ...params}`. The `type` selects the behaviour; the remaining keys are that type's parameters. Unknown parameters are rejected at config load (each type forbids extras), and an unknown `type` is rejected the same way — the error lists the known type ids — so a typo fails fast with a clear message instead of being silently ignored.

The built-in filter types are below.

### `peaknorm` — two-pass peak normalisation

Measures the track's peak sample level across all channels (via `astats`), then applies a single `volume` gain so the peak lands at your target. Preserves sample rate and bit depth — it only shifts level. A digital-silence track has no peak to normalise and passes through without the gain.

#### Parameters

| Param | Type | Meaning |
|-------|------|---------|
| `target_dbfs` | float | Target peak level in dBFS. `0` is full scale; `-1.0` leaves 1 dB of headroom. Negative values are the norm. |

```yaml
peaknorm:
  type: peaknorm
  target_dbfs: -1.0
```

### `loudnorm` — two-pass EBU R128 loudness normalisation

Measures integrated loudness, true peak, and loudness range in a first pass, then linear-normalises to your targets in a second pass. This is perceptual loudness normalisation (LUFS), not peak.

All three params are optional — an unstated param is omitted from the emitted filter fragment and **ffmpeg's default applies** (`I=-24`, `TP=-2`, `LRA=7`).

#### Parameters

| Param | Type | Meaning |
|-------|------|---------|
| `i`   | float, optional | Integrated loudness target, in LUFS. `-23` is the EBU R128 broadcast/film target; `-16` the Apple ecosystem; `-14` common music-streaming normalization. |
| `tp`  | float, optional | Maximum true peak, in dBTP. `-1.0` is the usual delivery ceiling. |
| `lra` | float, optional | Target loudness range, in LU. Leave unset to keep ffmpeg's `7`; matters only when linear normalization is impossible. |

The shipped palette carries three industry-standard presets — reference one in a chain by name:

```yaml
loudnorm_r128:    # European broadcast / film (EBU R128): -23 LUFS, TP -1 dBTP
  type: loudnorm
  i: -23.0
  tp: -1.0
loudnorm_stream:  # Spotify / YouTube / Amazon (~-14 LUFS)
  type: loudnorm
  i: -14.0
  tp: -1.0
loudnorm_apple:   # Apple Music / Sound Check (~-16 LUFS)
  type: loudnorm
  i: -16.0
  tp: -1.0
```

For US broadcast (ATSC A/85: −24 LKFS, −2 dBTP), copy a preset and tune `i`/`tp`.

### `dynaudnorm` — single-pass dynamic normalisation

Applies ffmpeg's `dynaudnorm` filter in one pass. Dynamic normalisation smooths level over time with a moving analysis window, rather than applying one fixed gain. Good for content with a wide dynamic range where you want a more consistent listening level.

Parameter names are ffmpeg's **long** option names — run `ffmpeg -h filter=dynaudnorm` to inspect the full option set the filter accepts. All params are optional — unstated params are omitted from the emitted fragment and **ffmpeg's defaults apply** (`framelen=500`, `gausssize=31`, `peak=0.95`, `maxgain=10`, `targetrms=0`). The shipped palette states only its one deliberate divergence:

#### Parameters

| Param | Type | Meaning |
|-------|------|---------|
| `framelen`  | int, optional   | Analysis window length in milliseconds. |
| `gausssize` | int, optional   | Gaussian window size in frames. Larger values give smoother, slower gain changes. |
| `peak`      | float, optional | Target peak magnitude, `0`–`1`. |
| `maxgain`   | float, optional | Maximum gain factor. |
| `targetrms` | float, optional | Target RMS. `0` disables RMS targeting (pure peak-based). |

```yaml
dynaudnorm:
  type: dynaudnorm
  maxgain: 3.0   # steadier than ffmpeg's default 10, which audibly pumps; rest = ffmpeg defaults
```

### `downmix` — downmix-only channel fold

Reduces channel count from a surround layout to a smaller one (for example 5.1 → 2.0). It is **downmix-only**: if the source already has the same number of channels as the target or fewer, the filter is a no-op — it emits nothing and the channels pass through untouched. It never upmixes.

#### Parameters

| Param | Type | Meaning |
|-------|------|---------|
| `to`     | string | Target layout: `"2.0"`, `"5.1"`, or `"7.1"`. Quote it in YAML so it is read as a string. |
| `matrix` | string \| omitted | Fold coefficients for a 5.1→2.0 (and derived 7.1→2.0) fold: `std`, `lfe`, or `boosted`. Omit for a 7.1→5.1 reduction, which uses a plain channel map with no matrix. |

The matrices are **index-addressed** — they take channels by physical position (`c0=FL c1=FR c2=FC c3=LFE c4=BL c5=BR`, and for 7.1 `c6=SL c7=SR`) rather than by channel name. Named addressing depends on how ffmpeg interprets a particular source's layout (`5.1` vs `5.1(side)`, back vs side labels) and can silently mis-map; addressing by position is robust across encodings.

The three fold matrices differ in more than just LFE handling:

- `std` — the canonical ITU-R BS.775 / ATSC Lo/Ro fold; LFE is dropped.
- `lfe` — the "night" fold; mixes centre, surrounds, and a share of the LFE into both channels. Personally I prefer this over `std` always.
- `boosted` — the dialog-boosting preset; full centre, reduced surrounds, LFE dropped. Should help when dialogs are too quiet.

LFE - low frequency effects channel. It preserves special effects, like explosions. Many people
notice that LFE preservation gives sound more clarity.

`std` and `boosted` can push the signal past full scale: with channels that peak together, `std` comes out about 6.7 dB above it and `boosted` about 3.2 dB. The chain keeps that in float, but the output clips — in the file for a lossless target, on playback for a lossy one — so follow the fold with a normaliser (`peaknorm`, `loudnorm` or `dynaudnorm`) unless that is what you want. `lfe` cannot exceed full scale: its coefficients sum to 1.

```yaml
to_stereo:
  type: downmix
  to: "2.0"
  matrix: std
to_stereo_lfe:
  type: downmix
  to: "2.0"
  matrix: lfe
to_stereo_dialog:
  type: downmix
  to: "2.0"
  matrix: boosted
```

### `encode` — terminal output target

Sets the output codec, bitrate, and file extension for a chain. It contributes no audio filter; it only decides how the chain's output is written. See [Chains](#chains) for how `encode` interacts with the implicit-FLAC default.

#### Parameters

| Param                 | Type   | Meaning                                                                                                                                               |
| --------------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `codec`               | string | ffmpeg audio codec (`-c:a` value), e.g. `aac`.                                                                                                        |
| `bitrate_per_channel` | string | Per-channel bitrate, e.g. `64k`. Scaled by the **output** channel count at run time — `64k` becomes `128k` for a 2.0 output, `384k` for a 5.1 output. |
| `extension`           | string | Output file extension without the dot, e.g. `m4a`.                                                                                                    |

```yaml
aac:
  type: encode
  codec: aac
  bitrate_per_channel: 64k
  extension: m4a
```

### `passthrough` — reserved, not yet implemented

Declares a stream-copy (no filtering) filter. The config accepts it today so recipes can be written future-ready, but running a passthrough chain currently **fails loudly** with a clear error — it is reserved for a future in-memory-stream feature. It never silently produces an incorrect file. A `passthrough` filter must be the only filter in its chain (enforced at config load); it takes no parameters.

```yaml
passthrough:
  type: passthrough
```

---

## Chains

A chain is a named, ordered list of filter names:

```yaml
chains:
  - name: normal
    filters: [peaknorm]
  - name: night
    filters: [to_stereo_lfe, dynaudnorm]
  - name: aac
    filters: [to_stereo, peaknorm, aac]
```

Key rules:

- **One output per track (deterministic).** A chain applied to N selected tracks produces exactly N outputs — one per track. Chains have no track targeting of their own — every chain is applied to the full working track set that `select` produced; two configured chains therefore yield two outputs per selected track, each from its own recipe.
- **Combined execution.** The filters in a chain run as a single combined ffmpeg `-af` invocation, split into extra passes only where a filter genuinely needs measurement first (`peaknorm`, `loudnorm`). A chain with K measuring filters uses K measurement passes plus one final pass. Sources are never converted to a FLAC intermediate as a separate step.
- **Stream restore.** A chain hands the stream back at the rate it received it: after the last filter the track's own sample rate is restored. A filter may move it while it works — `loudnorm` falls back to a 192 kHz dynamic mode, so a 44.1 kHz track would otherwise come out at 192 kHz (96 kHz through AAC). The FLAC output also gets the track's own sample format back: every filter step runs in float and FLAC writes float as 24-bit, so a 16-bit track would otherwise come out 24-bit. A codec named in the chain takes the sample format it negotiates. A chain whose filters all turn out no-ops keeps its plain command.
- **Implicit-FLAC default.** A chain with no `encode` filter is written as lossless FLAC. FLAC is the default output format, not a filter you add — you never need to list it.
- **Last-encode-wins.** If a chain contains one or more `encode` filters, the **last** one decides the output codec and extension; earlier `encode` filters are ignored.
- **Referential integrity.** Every filter name in a chain must exist in the palette, chain names must be unique, chain names must be filesystem-safe, and a `passthrough` filter must be alone in its chain. All of these are checked at config load and raise a clear error before any processing runs.

So in the example above: `normal` produces a peak-normalised FLAC; `night` downmixes to stereo with the night fold, dynamic-normalises, and writes FLAC; `aac` downmixes to stereo with the std fold, peak-normalises, and encodes to AAC in an `.m4a`.

---

## Select

`select` decides which source audio tracks are processed. When it is empty or absent, **all** audio tracks are selected.

Selection matches your regexes against each track's **conventional string** — a stable description of the track, not its filename:

```text
lang=<code> ch=<layout> title=<text>
```

For example `lang=eng ch=5.1(side) title=Surround`. The `ch=` token uses the faithful source layout token (so `ch=5.1(side)`, qualifier and all), `title=` is omitted when the track has no title, and matching is **case-insensitive**.

`select` is an ordered list of entries. Each entry has:

| Field | Meaning |
|-------|---------|
| `for`     | Regex gate. Tracks whose conventional string matches become candidates for this entry. |
| `exclude` | Optional regex. Candidate tracks whose conventional string matches are dropped. |
| `prefer`  | Optional ordered list of regex tiers (priority preferences). |

### How an entry picks tracks

1. **Candidates** = tracks matching `for` and (if present) not matching `exclude`.
2. **If `prefer` is present:** tiers are evaluated in order. The **first tier that matches at least one candidate wins**, and that entry contributes **all** candidates matching that winning tier. Tiers are never merged — a lower tier is only consulted when higher tiers matched nothing.
3. **If `prefer` is present but no tier matches any candidate:** the implicit fallback contributes all candidates that passed `for`/`exclude`.
4. **If `prefer` is absent:** all candidates that passed `for`/`exclude` are contributed.

### How entries combine

Entries are **additive, not fallbacks**. Each entry independently contributes its picked tracks, and all the contributed sets are combined into the working track set. A track picked by more than one entry appears once (deduplicated), so a chain never produces two identical outputs for it.

```mermaid
flowchart TD
    S{select empty?} -->|yes| ALL[all tracks]
    S -->|no| E[for EACH entry independently]
    E --> C["candidates = match 'for' and not 'exclude'"]
    C --> P{prefer present?}
    P -->|no| ADDALL[entry picks all candidates]
    P -->|yes| T["first tier matching one or more candidates"]
    T -->|found| ADDTIER[entry picks all matches in that tier]
    T -->|none| FB[implicit fallback: all candidates]
    ADDALL --> COMB[combine entry picks + dedup]
    ADDTIER --> COMB
    FB --> COMB
    COMB --> OUT[working track set]
```

### Example (a): Russian dubs, dropping commentaries

Select tracks in Russian language, drop commentary tracks by title, and prefer tracks that look like dubs:

```yaml
select:
  - for: "lang=rus"
    exclude: "title=.*(comment|коммент)"
    prefer:
      - "dub|дубляж"
      # no second tier -> implicit fallback: all surviving Russian tracks
```

Given a track set:

| Track | Conventional string                           | Selected?                  |
| ----- | --------------------------------------------- | -------------------------- |
| A     | `lang=rus ch=5.1 title=Дубляж`                | yes (tier 1 matched)       |
| B     | `lang=rus ch=2.0 title=Комментарии режиссёра` | no (excluded by title)     |
| C     | `lang=rus ch=2.0`                             | no (tier 1 won; not in it) |
| D     | `lang=eng ch=5.1 title=Original`              | no (fails `for`)           |

The `prefer` tier `"dub|дубляж"` matches candidate A only, so the entry contributes exactly A. Track C survives `for`/`exclude` but is not in the winning tier — a winning tier contributes **only** its matches. Had no Russian track matched the tier, the implicit fallback would have contributed all surviving candidates (A, B, C). The English track and the Russian commentary are never candidates.

### Example (b): English 7.1, then 5.1, else any

Prefer a 7.1 English track; if none, take 5.1 English; if neither, take any English track:

```yaml
select:
  - for: "lang=eng"
    prefer:
      - "ch=7.1"
      - "ch=5.1"
      # no third tier -> implicit fallback: any English track
```

Note: Patterns are regex, so normally you'd need to escape the dot (`.` means any 1 character in regex), but considering we have `ch=` prefix - that's not really required here.

What this selects for different track sets:

| English tracks present       | Winning tier               | Selected                                                         |
| ---------------------------- | -------------------------- | ---------------------------------------------------------------- |
| `ch=7.1`, `ch=5.1`, `ch=2.0` | tier 1 (`ch=7.1`)          | the 7.1 track only                                               |
| `ch=5.1`, `ch=2.0`           | tier 2 (`ch=5.1`)          | the 5.1 track only                                               |
| `ch=2.0` only                | no tier matches → fallback | the 2.0 track (all English candidates)                           |
| two `ch=7.1` tracks          | tier 1                     | **both** 7.1 tracks (a winning tier contributes all its matches) |

To also process all Russian dubs alongside the English preference, add the Russian entry from example (a) as a second list item — the two entries are additive.

---

## Output filenames and automatic reprocessing

### Filename convention

Each chain output is named after its source audio stream:

```text
<stream name> chain=<chain-name>.<ext>
```

The stream name is the track's display identity — `#<track-id> (audio-<codec>) lang=<code> ch=<layout> [title=<text>]` (the free-form title always comes last), sanitized for the filesystem — so outputs stay tied to the exact track they came from, even when several tracks share a language. `<chain-name>` is the chain's configured `name`, and `<ext>` is `flac` when the chain has no `encode` filter, otherwise the effective (last) `encode` filter's extension. For example a source track displayed as `#2 (audio-eac3) lang=eng ch=5.1(side) title=Original` processed by the `aac` chain becomes `#2 (audio-eac3) lang=eng ch=5.1(side) title=Original chain=aac.m4a`.

All outputs are written atomically (a temporary file is renamed into place only on success), so a partial output never appears under its final name.

### Automatic reprocessing on change

pyqenc records each chain's fully-resolved definition — all referenced filter parameters inlined plus its effective output format — in a per-run sidecar. On the next run it compares each configured chain against that record:

- **Changed chain** — if you reorder its filters, tune a referenced filter's parameters, or change its encode target, that chain's resolved definition no longer matches. pyqenc invalidates and reprocesses that chain's outputs.
- **Unchanged chain** — if the resolved definition matches and the output file is already on disk, the output is reused as-is; no reprocessing.
- **Removed chain** — if you delete a chain from config, its outputs are cleaned up. Deletion matches the exact chain name parsed from the ` chain=<name>` filename suffix, so a chain named `night` never affects one named `nightlong`.

Editing the `audio:` section is therefore all it takes to re-run only what changed. **Selection is never persisted** — the working track set is recomputed from the current tracks and `select` config on every run, so it is always current for free.

---

## Where to configure

Everything above lives under `audio:` in your config file. Start from the shipped `pyqenc/default_config.yaml`, which ships a working palette (`peaknorm`, the `loudnorm_r128`/`loudnorm_stream`/`loudnorm_apple` presets, `dynaudnorm`, `to_stereo`/`to_stereo_lfe`/`to_stereo_dialog`, `aac`, `passthrough`), example chains, and an empty `select` with commented rus-dub and eng-7.1-then-5.1 examples. Config is layered — a user or project config can add filters, replace the chain list, or set a select tree without editing the bundled defaults.
