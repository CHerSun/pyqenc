# scripts/

Standalone helper scripts. They are not part of the `pyqenc` package and
follow none of its code rules: each declares its own Python dependencies in
its script metadata (PEP 723) and runs with `uv run` in an environment of
its own.

## `review_encode.py` — review boundary sets over the whole movie

### When and why

Use it whenever you work on chunking: a new boundary rule, a candidate list,
a suspected miss. Reviewing candidate by candidate can only tell how many of
the *found* boundaries are right; it can never show what the sets miss.

The tool re-encodes the whole movie ultrafast at a fixed CRF with the listed
boundaries burned in, and writes a table with one row per frame. One pass —
about the movie's own running time — covers both sides: validate the found
boundaries, and mark the ones nobody found.

### How to use

```sh
uv run scripts/review_encode.py <movie> --cuts <name>=<boundary list> [--cuts ...]
```

One list per algorithm or rule, for example:

```sh
uv run scripts/review_encode.py movie.mkv --cuts baseline=old/chunking.yaml --cuts fast=run/chunking.yaml --cuts slow=candidates.csv --join last-review.frames.csv
```

- A boundary list is a `chunking.yaml`, a CSV with a `frame` column, or a
  file of frame numbers. `name=list.csv:5` keeps only the rows whose
  `significance` column is at least 5.
- A CSV list may also carry a `label` column (its own marker names instead of
  the running number) and a `note` column (the rule that put the boundary
  there — the table appends it to the reason).
- Each list gets its own color, in the order given: green, amber, blue,
  grey, magenta, orange.
- `--at name=11.5,315.0` adds a few markers by time.
- `--from` / `--to` (seconds) render an excerpt only.
- `--crop W:H:X:Y` crops the video.
- `--join review.csv` brings a previous per-frame review (any CSV with a
  `frame` column) into the table: its other columns join, and its `Visual`
  and `Reason` values pre-fill yours, so marks accumulate across reviews.
- `--weak` (default 4): bitrate shifts of at least this significance with no
  listed boundary within a window on either side get a tick on the strip.
- `--crf` (default 20; `--crf 26` gives a much smaller file), `--no-audio`,
  `--no-chart`, `--table-only`.

Needs `ffmpeg` and `ffprobe` on PATH.

### What you get

Written next to the movie, in `<movie dir>/_review/<movie stem>/` (pass
`--work` or `--out` when the movie lives inside a repository):

- `traces.csv` — the probe's per-frame traces. The first run pays for the
  probe (h265 ultrafast at a fixed CRF 23 in full resolution, PSNR/SSIM
  against the source, packet sizes — the data the parked chunking research
  worked on); every later run reuses the file. `--traces` points at an
  existing one.
- `review.mp4` — the review encode.
- `review.frames.csv` — the per-frame table.

### The per-frame table

One row per frame of the movie, aligned by frame number, semicolon CSV:

- `frame`, `time` — the frame number and its time as shown on screen.
- **Raw inputs:** `content_val` (how much the picture changed from the
  previous frame), `size` (packet bytes of the probe encode), `psnr` and
  `ssim` (the probe's quality against the source). A joined review adds its
  own columns, for example the HSV deltas.
- **Calculated values, on every frame:**
  - `content_hampel_z` — the content score as an outlier of the 12 frames
    before it; `content_hampel_z_forward` — the same against the 12 frames
    after it (the pipeline's splitter takes the larger of the two);
    `content_jump` — how far it stands above the average of its 3
    neighbors on each side, the splitter's guard against pans and ramps.
  - `bitrate_step` — the bitrate of the `--window` frames from the frame on,
    divided by that of the `--window` frames before it: 2.00 means twice the
    bitrate. The frame itself counts towards the frames after it.
  - `psnr_step`, `ssim_step` — the same window comparison for the quality
    traces, in dB and SSIM.
  - `bits_shift`, `psnr_shift`, `ssim_shift` — those three changes in units
    of this source's typical change between adjacent windows.
- **Judgement per algorithm:** one yes / no column per `--cuts` name
  (`scenedetect`, `fast`, `slow`, ...). A list whose CSV carries a `note`
  column also gets a `<name>_reason` column with that note on its rows.
- **Yours to fill:** `Visual` and `Reason`.

### What is on screen

- **Top right:** source time and frame number.
- **Top left, with a frame border:** for 1.5 s after each listed boundary its
  label — list, number, time, the bitrate step (`--window` frames per side),
  and the strongest PSNR / SSIM / bitrate shift. Overlapping labels stack.
- **Bottom:** a scrolling strip of bitrate, PSNR and SSIM around the current
  frame (±3 s). One vertical line per listed boundary; the white centre line
  is the current frame; small white ticks mark the strongest bitrate shifts
  with no listed boundary nearby.

### What to pay attention to

1. **A scene change with no marker** is a boundary every list misses. Mark
   its row.
2. **A `tick` with no marker** is a change the encoder sees and no list
   acted on. Decide whether a break is wanted there.
3. **A marker with all three traces flat** is a cut the encoder does not
   feel. It may still be a wanted scene break.
4. **Flat traces at the bottom of the strip** mean static or black frames.
   PSNR and SSIM say little there, and so do their steps.
5. **The shifts** are relative to each trace's own typical change, not
   absolute quality. Use them to rank; judge with your eyes.
6. **To hunt misses in the table**, sort by `bits_shift`, `psnr_shift` or
   `ssim_shift` and look at the top rows whose marker columns are empty.
7. **Mark in the table** as you watch: the verdict in `Visual`, a note in
   `Reason`, the same vocabulary for every row.
