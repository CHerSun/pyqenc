# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "numpy>=2",
#     "opencv-python-headless<5",
# ]
# ///
"""Review encode: the movie re-encoded ultrafast at a fixed CRF with the
proposed scene boundaries burned in, for a full-length visual check in about
the movie's own running time.

A diagnostic for chunking work.  Reviewing candidate by candidate can only
show how many of the found boundaries are right; it can never show what a
boundary set misses.  This tool shows the whole movie in one pass: every
listed boundary is marked, and everything else is still there to be seen.

Drawn on every frame:

  - the running source time and frame number (top right): a boundary the lists
    miss is reported by this time;
  - each listed boundary: a coloured border for a quarter second and a label for
    about a second and a half (top left) — which list, which boundary, and what the
    probe's own data says about it (the bitrate step, the strongest
    PSNR/SSIM/bitrate shift);
  - a scrolling strip of the probe's traces (bottom): bitrate, PSNR and SSIM
    around the current frame, every listed boundary as a vertical line, the
    current frame as the white centre line.  A step in a trace with no line
    through it is a boundary the lists may have missed; faint ticks mark the
    strongest of them on the bitrate trace.

Next to the video it writes a table with one row per frame of the movie:
the frame and its time, the raw inputs (the content score; packet size,
PSNR, SSIM), the calculated values on every frame (the content score's
backward and forward Hampel z and its jump; the bitrate across the frame;
the PSNR / SSIM / bitrate level changes and their significances), a
yes / no column per boundary list
(plus a reason column for a list that carries notes), and ``Visual`` and
``Reason`` to fill in while watching.

The traces come from a probe encode of the movie (h265 ultrafast, fixed
CRF 23, full resolution; per-frame PSNR/SSIM against the source and
per-packet sizes) — the data the parked chunking research worked on.  They
are computed once per movie and cached: the first run pays for the probe,
later runs reuse it.

Dependencies are declared in the script metadata above (PEP 723), so the
script runs standalone through ``uv run``.  External programs: ``ffmpeg``
and ``ffprobe`` on PATH.

Examples:
    uv run scripts/review_encode.py movie.mkv --cuts fast=run/chunking.yaml
    uv run scripts/review_encode.py movie.mkv --cuts baseline=old/chunking.yaml --cuts fast=run/chunking.yaml \
        --cuts slow=candidates.csv:5 --crop 1480:1080:220:0
    uv run scripts/review_encode.py movie.mkv --at check=11.220,315.482 --from 300 --to 330

A cut list is a CSV with a ``frame`` column, or a text with ``frame: N``
records (a chunking.yaml), or one frame number per line.  ``NAME=FILE:MIN``
keeps only the rows whose ``significance`` column is at least MIN.  A CSV
may also carry a ``label`` column, which replaces the running number on
screen and in the table, and a ``note`` column saying what put the boundary
there; a list with notes gets a reason column in the table.  Each list
gets its own colour, in the order given: green, amber, blue, grey, magenta,
orange.

Outputs go next to the movie by default, in ``<movie dir>/_review/<stem>/``:
``traces.csv`` (the probe's traces), ``review.mp4`` and ``review.frames.csv``
(the per-frame table).  Pass ``--work`` or ``--out`` when the movie lives
inside a repository.  ``--join`` brings a previous per-frame review (a CSV
with a ``frame`` column) into the table: its other columns join, and its
``Visual`` and ``Reason`` values pre-fill yours.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

PALETTE = [                # BGR, one per cut list in --cuts / --at order
    (60, 220, 60),         # green
    (40, 215, 255),        # amber
    (255, 150, 40),        # blue
    (190, 190, 190),       # grey
    (230, 90, 230),        # magenta
    (20, 220, 255),        # orange
]
BORDER_SECONDS = 0.3       # how long a cut's frame border stays on
LABEL_SECONDS = 1.5        # how long a cut's label stays on
LABEL_ROWS = 3             # overlapping labels stack, up to this many rows
LABEL_ROW_HEIGHT = 44      # pixels between two stacked labels
LABEL_X, LABEL_Y = 16, 38  # the first label's position; the timecode shares its row
CHART_SECONDS = 3.0        # half-width of the scrolling strip
RULER = 30                 # seconds ruler height at the bottom of the strip
TRACK_HEIGHT = 46
TRACKS = (                 # name, BGR colour, traces.csv column
    ("bits", (110, 190, 255), "size"),
    ("psnr", (120, 215, 120), "psnr"),
    ("ssim", (210, 160, 80), "ssim"),
)
FONT = cv2.FONT_HERSHEY_DUPLEX
KEY_NAME = {"size": "bits", "psnr": "psnr", "ssim": "ssim"}
SMOOTH = 5                # frames averaged for the strip's traces
FRAME_RECORD = re.compile(r"frame:\s*(\d+)")
NUMBER = re.compile(r"\d+(?:\.\d+)?")
HAMPEL_LOOKBACK = 12      # the pipeline splitter's statistics for the content
HAMPEL_SCALE = 1.4826     # score, mirrored here so the table's reasons match
SCALE_FLOOR = 1e-9        # what fast mode decided on
JUMP_HALF_WIDTH = 3


# --------------------------------------------------------------------------
# external tools
# --------------------------------------------------------------------------

def run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        sys.exit(f"command failed (exit {result.returncode}): {' '.join(cmd)}\n"
                 f"{result.stderr[-800:]}")
    return result


def first_video(movie: Path) -> dict:
    """ffprobe's record of the first video stream."""
    return json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                           "-show_streams", "-of", "json", str(movie)]).stdout)["streams"][0]


def has_audio_streams(movie: Path) -> bool:
    return bool(json.loads(run(["ffprobe", "-v", "error", "-select_streams", "a",
                                "-show_streams", "-of", "json", str(movie)]).stdout)["streams"])


def packet_sizes(encoded: Path) -> list[float]:
    """Video packet sizes of an encode, in presentation order."""
    packets: list[tuple[float, float]] = []
    for line in run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "packet=pts_time,size", "-of", "csv=p=0",
                     str(encoded)]).stdout.splitlines():
        if line.strip():
            pts_time, size = line.strip().split(",")[:2]
            packets.append((float(pts_time), float(size)))
    return [size for _, size in sorted(packets)]


def clock(seconds: float) -> str:
    return f"{int(seconds // 60):02d}:{seconds % 60:06.3f}"


# --------------------------------------------------------------------------
# stage 1 — the probe's traces
# --------------------------------------------------------------------------

def parse_metric_log(path: Path, key: str) -> list[float]:
    """Per-frame values of an ffmpeg psnr (``psnr_avg``) or ssim (``All``) log."""
    values: list[float] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            fields = dict(part.split(":", 1) for part in line.split() if ":" in part)
            if "n" in fields and key in fields:
                values.append(float(fields[key]))
            elif not values:
                break
    return values


def make_traces(movie: Path, work: Path) -> Path:
    """Probe-encode the movie once and leave ``traces.csv`` in ``work``."""
    fps = float(Fraction(first_video(movie)["avg_frame_rate"]))
    work.mkdir(parents=True, exist_ok=True)
    encoded = work / "probe.mkv"
    if not encoded.exists():
        print("probe encode (h265 ultrafast, CRF 23) ...", flush=True)
        run(["ffmpeg", "-y", "-hide_banner", "-nostdin", "-i", str(movie),
             "-map", "0:v:0", "-c:v", "libx265", "-preset", "ultrafast",
             "-crf", "23", "-pix_fmt", "yuv420p10le",
             "-x265-params", "log-level=error", str(encoded)])
    for metric in ("psnr", "ssim"):
        final = work / f"probe.{metric}.log"
        if final.exists():
            continue
        print(f"probe measurement ({metric}) ...", flush=True)
        # one common time base first: the probe is Matroska, the movie may not be
        graph = ("[0:v]settb=AVTB,setpts=N/(FRAME_RATE*TB)[main];[1:v]settb=AVTB,setpts=N/(FRAME_RATE*TB)[ref];"
                 f"[main][ref]{metric}=stats_file=probe.{metric}.part.log")
        # The stats file name is relative to the working directory.
        run(["ffmpeg", "-hide_banner", "-nostats", "-y", "-i", str(encoded),
             "-i", str(movie), "-lavfi", graph, "-f", "null", "-"], cwd=work)
        # only a complete log ever carries the final name
        (work / f"probe.{metric}.part.log").rename(final)
    sizes = packet_sizes(encoded)

    psnr = [100.0 if math.isinf(value) else value
            for value in parse_metric_log(work / "probe.psnr.log", "psnr_avg")]
    ssim = parse_metric_log(work / "probe.ssim.log", "All")
    if not (len(psnr) == len(ssim) == len(sizes)):
        sys.exit(f"the probe's traces disagree on the frame count: psnr {len(psnr)}, "
                 f"ssim {len(ssim)}, packets {len(sizes)}")
    target = work / "traces.csv"
    with open(target, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["frame", "pts_seconds", "content_val", "psnr", "ssim", "size"])
        for frame, size in enumerate(sizes):
            writer.writerow([frame, f"{frame / fps:.6f}", 0.0,
                             f"{psnr[frame]:.6f}", f"{ssim[frame]:.6f}", f"{size:.3f}"])
    return target


def load_traces(path: Path) -> dict[str, np.ndarray]:
    """The traces as arrays, keyed by column.

    ``content_val`` is included only when the file carries real content
    scores: the pipeline's slow scoring writes them, this script's own probe
    writes zeros (it does not decode for content).
    """
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    traces = {key: np.array([float(row[key]) for row in rows])
              for key in ("size", "psnr", "ssim")}
    if rows and "content_val" in rows[0]:
        content = np.array([float(row["content_val"]) for row in rows])
        if content.any():
            traces["content_val"] = content
    return traces


# --------------------------------------------------------------------------
# the probe's shift significance (shown in the labels and as faint ticks)
# --------------------------------------------------------------------------

def shift_significance(values: np.ndarray, window: int) -> np.ndarray:
    """Per frame: |mean(window after) - mean(window before)| in units of the
    typical difference between two adjacent disjoint windows of that length.

    The frame itself opens the window after; the window before ends one
    frame earlier (a boundary's frame is the first of the next chunk).
    """
    n = len(values)
    out = np.zeros(n)
    if n < 2 * window:
        return out
    prefix = np.concatenate(([0.0], np.cumsum(values)))
    count = n // window
    means = (prefix[window:count * window + 1:window]
             - prefix[0:count * window:window]) / window
    scale = max(float(np.median(np.abs(np.diff(means)))) / 0.6745, 1e-9)
    left = (prefix[window:n - window + 1] - prefix[0:n - 2 * window + 1]) / window
    right = (prefix[2 * window:n + 1] - prefix[window:n - window + 1]) / window
    out[window:n - window + 1] = np.abs(right - left) / scale
    return out


def window_difference(values: np.ndarray, window: int) -> np.ndarray:
    """Per frame: mean(window after) - mean(window before) in the trace's
    own units (0 where a window does not fit) — the plain value behind
    ``shift_significance``.  As there, the frame itself belongs to the
    window after.
    """
    n = len(values)
    out = np.zeros(n)
    if n < 2 * window:
        return out
    prefix = np.concatenate(([0.0], np.cumsum(values)))
    left = (prefix[window:n - window + 1] - prefix[0:n - 2 * window + 1]) / window
    right = (prefix[2 * window:n + 1] - prefix[window:n - window + 1]) / window
    out[window:n - window + 1] = right - left
    return out


def moving_average(values: np.ndarray, width: int) -> np.ndarray:
    """Centred moving average — for the strip only: the raw traces are a
    sawtooth from frame to frame, which hides the level."""
    head = width // 2
    padded = np.concatenate((np.full(head, values[0]), values,
                             np.full(width - 1 - head, values[-1])))
    return np.convolve(padded, np.ones(width) / width, mode="valid")


def isolated_peaks(score: np.ndarray, floor: float, spacing: int) -> np.ndarray:
    """Frames where ``score`` reaches ``floor``; among candidates closer
    together than ``spacing`` only the highest is kept."""
    candidates = np.flatnonzero((score >= floor) & (score >= np.roll(score, 1))
                                & (score > np.roll(score, -1)))
    kept: list[int] = []
    for frame in candidates[np.argsort(-score[candidates], kind="stable")]:
        if all(abs(frame - other) >= spacing for other in kept):
            kept.append(int(frame))
    return np.array(sorted(kept), dtype=np.int64)


def bitrate_ratio(log_bits: np.ndarray, window: int) -> np.ndarray:
    """Per frame: the bitrate of the window after over the window before.

    Both are geometric means (means of the log values).  The window shrinks
    at the movie's ends; the ratio is NaN where no window fits.  The frame
    itself belongs to the window after.
    """
    n = len(log_bits)
    index = np.arange(n)
    side = np.minimum(window, np.minimum(index, n - index))
    prefix = np.concatenate(([0.0], np.cumsum(log_bits)))
    before = (prefix[index] - prefix[index - side]) / np.maximum(side, 1)
    after = (prefix[index + side] - prefix[index]) / np.maximum(side, 1)
    with np.errstate(over="ignore", invalid="ignore"):
        ratio = np.exp(after - before)
    return np.where(side >= 1, ratio, np.nan)


def causal_hampel_z(values: np.ndarray, lookback: int = HAMPEL_LOOKBACK) -> np.ndarray:
    """Per-frame Hampel z against the ``lookback`` frames strictly before it.

    One of the pipeline splitter's two statistics for the content score:
    the departure from the window's median over ``HAMPEL_SCALE`` times the
    window's median absolute deviation.  The first frames have shorter
    windows; a frame with fewer than two predecessors scores 0.
    """
    n = len(values)
    out = np.zeros(n)
    for frame in range(min(lookback, n)):           # the start: shorter windows
        window = np.sort(values[:frame])
        if frame >= 2:
            median = window[frame // 2]
            devs = np.sort(np.abs(window - median))
            scale = max(HAMPEL_SCALE * devs[frame // 2], SCALE_FLOOR)
            out[frame] = abs(values[frame] - median) / scale
    if n > lookback:
        windows = np.lib.stride_tricks.sliding_window_view(values, lookback)[:n - lookback]
        ordered = np.sort(windows, axis=1)
        median = ordered[:, lookback // 2]
        devs = np.sort(np.abs(windows - median[:, None]), axis=1)
        scale = np.maximum(HAMPEL_SCALE * devs[:, lookback // 2], SCALE_FLOOR)
        out[lookback:] = np.abs(values[lookback:] - median) / scale
    return out


def forward_hampel_z(values: np.ndarray, lookback: int = HAMPEL_LOOKBACK) -> np.ndarray:
    """Per-frame Hampel z against the ``lookback`` frames strictly after it.

    The pipeline splitter's second statistic for the content score: the
    same computation as :func:`causal_hampel_z`, on the reversed trace.
    The last frames have shorter windows; a frame with fewer than two
    followers scores 0.
    """
    return causal_hampel_z(values[::-1], lookback)[::-1]


def centered_jump(values: np.ndarray, half: int = JUMP_HALF_WIDTH) -> np.ndarray:
    """Per-frame |value - mean of the ``half`` frames on each side|, the
    window clipped at the ends: the pipeline splitter's guard against pans
    and ramps, mirrored for the table."""
    n = len(values)
    index = np.arange(n)
    low = np.maximum(0, index - half)
    high = np.minimum(n, index + half + 1)
    prefix = np.concatenate(([0.0], np.cumsum(values)))
    return np.abs(values - (prefix[high] - prefix[low]) / (high - low))


# --------------------------------------------------------------------------
# cut lists
# --------------------------------------------------------------------------

def read_csv_lines(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """A CSV's header and rows, whichever of ``;`` and ``,`` it uses."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    reader = csv.DictReader(lines, delimiter=";" if lines and ";" in lines[0] else ",")
    return list(reader.fieldnames or []), list(reader)


def column_name(header: list[str], name: str) -> str | None:
    """The header's spelling of column ``name`` (case-insensitive), or None."""
    return next((key for key in header if key.lower() == name.lower()), None)


def read_list(path: Path, min_significance: float | None) -> list[tuple[int, str, str]]:
    """(frame, label, note) entries from a CSV, a ``frame: N`` text, or a
    number list.

    A CSV may carry a ``label`` column, which replaces the running number on
    screen and in the table, and a ``note`` column, which is appended to the
    reason the table composes for the boundary.
    """
    header, rows = read_csv_lines(path)
    frame_column = column_name(header, "frame")
    if frame_column is not None:
        return [(int(float(row[frame_column])), (row.get("label") or "").strip(),
                 (row.get("note") or "").strip())
                for row in rows
                if row.get(frame_column)
                and (min_significance is None
                     or float(row.get("significance") or 0.0) >= min_significance)]
    text = path.read_text(encoding="utf-8-sig")
    if FRAME_RECORD.search(text):
        return [(int(value), "", "") for value in FRAME_RECORD.findall(text) if int(value) != 0]
    return [(int(float(value)), "", "") for value in NUMBER.findall(text)]


def load_cuts(spec: str, fps: float) -> list[dict]:
    """One cut list from ``NAME=FILE[:MIN]`` (a file) or ``NAME=SEC,SEC`` (seconds)."""
    name, separator, source = spec.partition("=")
    if not separator:
        sys.exit(f"--cuts / --at needs NAME=SOURCE, got {spec!r}")
    head, colon, tail = source.rpartition(":")
    minimum = float(tail) if colon and NUMBER.fullmatch(tail) else None
    path = Path(source if minimum is None else head)
    entries = (read_list(path, minimum) if path.is_file()
               else [(round(float(value) * fps), "", "")
                     for value in source.split(",") if value.strip()])
    return [{"frame": frame, "label": label or f"#{number}", "note": note, "list": name}
            for number, (frame, label, note) in enumerate(entries, 1)]


# --------------------------------------------------------------------------
# stage 2 — the review encode
# --------------------------------------------------------------------------

def put_label(image: np.ndarray, text: str, x: int, y: int, colour, scale: float = 0.8) -> None:
    """Text on a dark box; (x, y) is the baseline of the text."""
    (width, height), base = cv2.getTextSize(text, FONT, scale, 2)
    cv2.rectangle(image, (x - 6, y - height - 8), (x + width + 6, y + base + 4), (0, 0, 0), -1)
    cv2.putText(image, text, (x, y), FONT, scale, colour, 2, cv2.LINE_AA)


def read_join(path: Path) -> tuple[list[str], dict[int, dict[str, str]]]:
    """A previous per-frame review: its header and its rows by frame number.

    Raises:
        SystemExit: When the file has no ``frame`` column.
    """
    header, rows = read_csv_lines(path)
    frame_column = column_name(header, "frame")
    if frame_column is None:
        sys.exit(f"--join needs a CSV with a `frame` column, got {path}")
    return header, {int(float(row[frame_column])): row for row in rows if row.get(frame_column)}


def frame_table(
    traces: dict[str, np.ndarray],
    fps: float,
    ratio: np.ndarray,
    change: dict[str, np.ndarray],
    significance: dict[str, np.ndarray],
    content_stats: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None,
    names: list[str],
    listed: list[dict],
    joined: tuple[list[str], dict[int, dict[str, str]]] | None,
) -> list[tuple[str, list[str]]]:
    """The per-frame table's columns: one row per frame of the movie.

    Every row carries the frame and its time, the raw inputs (the content
    score; packet size, PSNR, SSIM), the calculated values on every frame
    (the content score's backward and forward Hampel z and its jump; the
    bitrate across the frame; the PSNR / SSIM / bitrate level changes and
    their significances), the columns of a previous review when one is
    joined, for every boundary list a yes / no column and — for a list that
    carries notes — a reason column, and the review's own ``Visual`` and
    ``Reason`` columns (pre-filled from the joined review where it had
    them).
    """
    index = list(range(len(traces["size"])))
    columns: list[tuple[str, list[str]]] = [
        ("frame", [str(i) for i in index]),
        ("time", [clock(i / fps) for i in index]),
    ]
    if content_stats is not None:
        _, hampel, forward, jump = content_stats
        columns += [
            ("content_val", [f"{v:.2f}" for v in traces["content_val"]]),
            ("content_hampel_z", [f"{v:.1f}" for v in hampel]),
            ("content_hampel_z_forward", [f"{v:.1f}" for v in forward]),
            ("content_jump", [f"{v:.1f}" for v in jump]),
        ]
    columns += [
        ("size", [str(int(v)) for v in traces["size"]]),
        ("psnr", [f"{v:.2f}" for v in traces["psnr"]]),
        ("ssim", [f"{v:.4f}" for v in traces["ssim"]]),
    ]
    # Level changes on every frame: the window means' difference in the
    # trace's own units, and the same as a significance.
    columns += [
        ("bitrate_step", [f"{v:.2f}" if not math.isnan(v) else "" for v in ratio]),
        ("psnr_step", [f"{v:.2f}" for v in change["psnr"]]),
        ("ssim_step", [f"{v:.4f}" for v in change["ssim"]]),
        ("bits_shift", [f"{v:.1f}" for v in significance["size"]]),
        ("psnr_shift", [f"{v:.1f}" for v in significance["psnr"]]),
        ("ssim_shift", [f"{v:.1f}" for v in significance["ssim"]]),
    ]

    header, rows = joined if joined is not None else ([], {})
    taken = {name for name, _ in columns}
    for name in header:
        redundant = name.lower() in ("frame", "pts_seconds", "timestamp", "content_val",
                                     "visual", "reason")
        if not redundant and name not in taken:
            columns.append((name, [rows.get(i, {}).get(name, "") for i in index]))
    for name in names:
        of_list = [cut for cut in listed if cut["list"] == name]
        breaks = {cut["frame"] for cut in of_list}
        columns.append((name, ["yes" if i in breaks else "no" for i in index]))
        if any(cut["note"] for cut in of_list):      # only a list that says why
            notes = {cut["frame"]: cut["note"] for cut in of_list}
            columns.append((f"{name}_reason", [notes.get(i, "") for i in index]))
    columns.append(("Visual", [rows.get(i, {}).get("Visual", "") for i in index]))
    columns.append(("Reason", [rows.get(i, {}).get("Reason", "") for i in index]))
    return columns


def write_csv(path: Path, columns: list[tuple[str, list[str]]]) -> None:
    """Write named columns of equal length as a semicolon CSV — the layout
    Excel opens directly — atomically (``.tmp`` then rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".tmp")
    with open(partial, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh, delimiter=";")
        writer.writerow([name for name, _ in columns])
        writer.writerows(zip(*[values for _, values in columns]))
    partial.replace(path)
    print(f"table: {len(columns[0][1])} frames, {len(columns)} columns -> {path}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("movie")
    parser.add_argument("--work", help="cache for the probe and its traces "
                        "(default: <movie dir>/_review/<stem>)")
    parser.add_argument("--out", help="output file (default: <work>/review.mp4)")
    parser.add_argument("--table", help="per-frame table (default: <out stem>.frames.csv)")
    parser.add_argument("--table-only", action="store_true",
                        help="write the per-frame table and skip the review encode")
    parser.add_argument("--join", metavar="CSV",
                        help="a previous per-frame review (a CSV with a `frame` column): "
                             "its other columns join the table and its Visual / Reason "
                             "values pre-fill yours")
    parser.add_argument("--traces", help="an existing traces.csv (skips the probe)")
    parser.add_argument("--cuts", action="append", default=[], metavar="NAME=FILE[:MIN]")
    parser.add_argument("--at", action="append", default=[], metavar="NAME=SEC,SEC")
    parser.add_argument("--crop", help="W:H:X:Y, applied before anything is drawn")
    parser.add_argument("--crf", default="20")
    parser.add_argument("--preset", default="ultrafast")
    parser.add_argument("--from", dest="start", type=float, default=0.0,
                        help="excerpt start, seconds")
    parser.add_argument("--to", dest="stop", type=float, help="excerpt end, seconds")
    parser.add_argument("--window", type=int, default=15,
                        help="frames per side for the significance shown in labels and ticks")
    parser.add_argument("--weak", type=float, default=4.0,
                        help="faint ticks: bitrate shifts of at least this significance "
                             "with no listed boundary within a window on either side "
                             "(0 = off)")
    parser.add_argument("--no-chart", action="store_true")
    parser.add_argument("--no-audio", action="store_true")
    args = parser.parse_args()

    movie = Path(args.movie)
    work = Path(args.work) if args.work else movie.parent / "_review" / movie.stem
    traces_path = Path(args.traces) if args.traces else work / "traces.csv"
    if not traces_path.is_file():
        traces_path = make_traces(movie, work)
    traces = load_traces(traces_path)
    joined = read_join(Path(args.join)) if args.join else None
    count = len(traces["size"])

    video = first_video(movie)
    fps_fraction = Fraction(video["avg_frame_rate"])
    fps = float(fps_fraction)
    source_width, source_height = int(video["width"]), int(video["height"])
    if args.crop:
        crop_w, crop_h, crop_x, crop_y = (int(value) for value in args.crop.split(":"))
        crop = f",crop={crop_w}:{crop_h}:{crop_x}:{crop_y}"
        source_width, source_height = crop_w, crop_h
    else:
        crop = ""
    width = source_width - source_width % 2
    height = source_height - source_height % 2
    has_audio = not args.no_audio and has_audio_streams(movie)

    first = int(args.start * fps)
    last = min(count, int(args.stop * fps)) if args.stop is not None else count

    # What the probe says at every frame and at every listed cut.
    log_bits = np.log1p(traces["size"])
    values = {"size": log_bits, "psnr": traces["psnr"], "ssim": traces["ssim"]}
    significance = {key: shift_significance(value, args.window) for key, value in values.items()}
    change = {key: window_difference(value, args.window) for key, value in values.items()}

    ratio = bitrate_ratio(log_bits, args.window)
    content = traces.get("content_val")
    content_stats = ((content, causal_hampel_z(content), forward_hampel_z(content),
                      centered_jump(content)) if content is not None else None)

    # Every listed boundary, numbered per list exactly as the labels show it.
    listed: list[dict] = []
    for index, spec in enumerate([*args.cuts, *args.at]):
        for cut in load_cuts(spec, fps):
            at = cut["frame"]
            if not 0 <= at < count:
                print(f"{cut['list']} {cut['label']}: frame {at} lies outside the "
                      f"{count}-frame movie — skipped", flush=True)
                continue
            number = cut["label"]
            measure = max(significance, key=lambda key: significance[key][at])
            cut["number"] = number
            cut["ratio"] = "-" if math.isnan(ratio[at]) else f"x{ratio[at]:.2f}"
            cut["strongest"] = KEY_NAME[measure]
            cut["color"] = PALETTE[index % len(PALETTE)]
            cut["label"] = (f"{number}  {clock(at / fps)}  "
                            f"bits {cut['ratio']}  "
                            f"{KEY_NAME[measure]} {significance[measure][at]:.1f}")
            listed.append(cut)
    listed.sort(key=lambda cut: cut["frame"])
    cuts = [cut for cut in listed if first <= cut["frame"] < last]
    cut_frames = np.array([cut["frame"] for cut in cuts], dtype=np.int64)
    listed_frames = np.array([cut["frame"] for cut in listed], dtype=np.int64)
    # The strip's faint ticks: the strongest bitrate shifts with no listed
    # boundary within a window on either side (--weak 0 turns them off).
    weak = (isolated_peaks(significance["size"], args.weak, args.window)
            if args.weak > 0 else np.array([], dtype=np.int64))
    if len(listed_frames) and len(weak):
        weak = weak[np.abs(weak[:, None] - listed_frames[None, :]).min(axis=1) >= args.window]

    out = Path(args.out) if args.out else work / "review.mp4"
    table = Path(args.table) if args.table else out.with_name(f"{out.stem}.frames.csv")
    names = list(dict.fromkeys(spec.partition("=")[0] for spec in [*args.cuts, *args.at]))
    write_csv(table, frame_table(traces, fps, ratio, change, significance, content_stats,
                                 names, listed, joined))
    if args.table_only:
        return

    band = 0 if args.no_chart else len(TRACKS) * (TRACK_HEIGHT + 2) + RULER
    canvas = np.zeros((height + band, width, 3), dtype=np.uint8)

    # The scrolling strip: one pre-computed pixel row per frame per trace.
    half = round(CHART_SECONDS * fps)
    step = width / (2 * half + 1)
    rows: list[np.ndarray] = []
    for index, (_, _, key) in enumerate(TRACKS):
        top = height + 2 + index * (TRACK_HEIGHT + 2)
        smooth = moving_average(values[key], SMOOTH)
        low, high = np.percentile(smooth, [2, 98])
        scaled = np.clip((smooth - low) / max(high - low, 1e-9), 0.0, 1.0)
        rows.append((top + (TRACK_HEIGHT - 1) - scaled * (TRACK_HEIGHT - 1)).astype(np.int32))
    ruler_top = height + band - RULER

    # Frames keep their own timestamps (passthrough drops nothing).  The pipe
    # takes them in microseconds, so a source with millisecond-quantized
    # timestamps never hands the raw muxer two frames with one timestamp.
    decode = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(movie), "-map", "0:v:0",
         "-vf", f"select='between(n,{first},{last - 1})'{crop}", "-fps_mode", "passthrough",
         "-enc_time_base", "1:1000000",
         "-frames:v", str(last - first), "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"],
        stdout=subprocess.PIPE)
    out.parent.mkdir(parents=True, exist_ok=True)
    command = ["ffmpeg", "-y", "-nostdin", "-v", "error",
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{width}x{height + band}",
               "-r", f"{fps_fraction.numerator}/{fps_fraction.denominator}", "-i", "pipe:0"]
    if has_audio:
        command += ["-ss", f"{first / fps:.3f}", "-i", str(movie)]
    command += ["-map", "0:v:0"]
    if has_audio:
        command += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "160k", "-shortest"]
    command += ["-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
                "-pix_fmt", "yuv420p", str(out)]
    encode = subprocess.Popen(command, stdin=subprocess.PIPE)
    assert encode.stdin is not None and decode.stdout is not None, "both pipes were requested"

    frame_size = source_width * source_height * 3
    border_frames = int(BORDER_SECONDS * fps)
    label_frames = int(LABEL_SECONDS * fps)
    active_from = 0
    done = 0
    try:
        for offset in range(last - first):
            raw = decode.stdout.read(frame_size) if decode.stdout else b""
            while len(raw) < frame_size:
                more = decode.stdout.read(frame_size - len(raw)) if decode.stdout else None
                if not more:
                    break
                raw += more
            if len(raw) < frame_size:
                break
            frame = first + offset
            done = offset + 1
            picture = np.frombuffer(raw, np.uint8).reshape(source_height, source_width, 3)
            canvas[:height, :width] = picture[:height, :width]
            if band:
                canvas[height:] = 0      # the strip is redrawn on every frame

            stamp = f"{clock(frame / fps)}  frame {frame}"
            text_width = cv2.getTextSize(stamp, FONT, 0.8, 2)[0][0]
            put_label(canvas, stamp, width - text_width - 14, LABEL_Y, (255, 255, 255))

            while active_from < len(cuts) and frame - cuts[active_from]["frame"] >= label_frames:
                active_from += 1
            for shown, cut in enumerate(cuts[active_from:active_from + LABEL_ROWS]):
                if cut["frame"] > frame:
                    break
                if frame - cut["frame"] < border_frames:
                    cv2.rectangle(canvas, (0, 0), (width - 1, height + band - 1), cut["color"], 10)
                put_label(canvas, f"{cut['list']} {cut['label']}",
                          LABEL_X, LABEL_Y + LABEL_ROW_HEIGHT * shown, cut["color"])

            if band:
                lo, hi = max(0, frame - half), min(count, frame + half + 1)
                xs = (np.arange(lo, hi) - (frame - half)) * step
                for (_, colour, _), row in zip(TRACKS, rows):
                    points = np.column_stack((xs, row[lo:hi])).astype(np.int32)
                    cv2.polylines(canvas, [points], False, colour, 1, cv2.LINE_AA)
                for cut in cuts[np.searchsorted(cut_frames, lo):np.searchsorted(cut_frames, hi)]:
                    x = round((cut["frame"] - (frame - half)) * step)
                    cv2.line(canvas, (x, height), (x, ruler_top - 1), cut["color"], 2)
                for tick in weak[np.searchsorted(weak, lo):np.searchsorted(weak, hi)].tolist():
                    x = round((tick - (frame - half)) * step)
                    cv2.line(canvas, (x, height + 2), (x, height + 12), (255, 255, 255), 2)
                for second in range(math.ceil(lo / fps), int(hi / fps) + 1):
                    x = round((second * fps - (frame - half)) * step)
                    cv2.line(canvas, (x, ruler_top), (x, ruler_top + 8), (200, 200, 200), 1)
                    cv2.putText(canvas, str(second), (x + 4, ruler_top + 24), FONT, 0.55,
                                (200, 200, 200), 1, cv2.LINE_AA)
                for index, (name, _, _) in enumerate(TRACKS):
                    put_label(canvas, name, 12, height + 22 + index * (TRACK_HEIGHT + 2),
                              (230, 230, 230), scale=0.55)
                centre = round(half * step)
                cv2.line(canvas, (centre, height), (centre, height + band - 1), (255, 255, 255), 2)

            encode.stdin.write(canvas.tobytes())
            if offset % 1000 == 0:
                print(f"frame {frame} / {last}", flush=True)
    finally:
        if encode.stdin:
            encode.stdin.close()
        if decode.stdout:
            decode.stdout.close()
    if decode.wait() != 0 or encode.wait() != 0:
        sys.exit("ffmpeg failed while writing the review encode")
    print(f"{done} frames -> {out}", flush=True)


if __name__ == "__main__":
    main()
