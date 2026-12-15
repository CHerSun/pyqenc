"""Chain resolution and the generic combined-``-af`` execution loop.

This module ties the filter palette (config-side :data:`FilterInstance`) to the
runnable filter classes (:mod:`pyqenc.audio.filters`) and drives them through
their passes as a single combined ffmpeg ``-af`` invocation, split only where a
filter genuinely needs a measurement pass.

Three concerns live here:

- **Resolution** — :func:`resolve_chain` inlines every referenced filter's
  params into a :class:`ResolvedChain` (used for both execution and the sidecar)
  and computes the chain's effective terminal output format ``encode``: the last
  ``encode`` filter's format, or :data:`FLAC_DEFAULT` when the chain declares
  none. No synthetic FLAC filter is added to ``filters`` — the default lives only
  as the resolved ``encode`` value.

- **Execution** — :func:`execute_chain` runs one (track, chain) job. The loop is
  fully generic: it holds the accumulating invariant ``-af`` chain, the current
  layout, the effective output format, and the current filter's most recent
  measurement result, and drives each filter's ``resolve``.
  It contains **zero** filter-type-specific logic. A filter finishes
  the instant it returns ``needs_pass=False``; at that moment its fragment is
  frozen and ``last_output`` is cleared so it can never leak to the next filter.

- **The output** — :class:`AudioOutput`, the audio phase's payload for one
  (track, chain) job: the source stream composed with the chain that produced
  it. It is defined here rather than in :mod:`pyqenc.stream_model` beside the
  other artifact payloads, because this module imports from there (for
  :class:`~pyqenc.stream_model.AudioStream`) and the reverse import would be
  circular. :func:`chain_output_path` names it on disk.

The ffmpeg run callable is **injectable** (``runner`` parameter, defaulting to
:func:`~pyqenc.utils.ffmpeg_runner.run_ffmpeg_async`) so tests drive the loop
with a spy that records invocations and inspects the ``-af`` strings without
launching a real ffmpeg.

``EncodeParams`` is imported from :mod:`pyqenc.audio.filters` (its canonical
home) rather than redefined here, avoiding a circular import — ``chain.py``
imports from ``filters.py``, never the reverse.
"""
# CHerSun 2026

import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

from pydantic import ConfigDict

from pyqenc.app_config import ChainSpec
from pyqenc.audio.filters import (
    EncodeInstance,
    EncodeParams,
    FilterInstance,
)
from pyqenc.audio.layout import ChannelLayout
from pyqenc.base_model import Model
from pyqenc.constants import (
    AF_CHAIN_SEPARATOR,
    CHAIN_FILENAME_SUFFIX,
    FFMPEG_ARG_AF,
    FFMPEG_ARG_BITRATE_A,
    FFMPEG_ARG_CODEC_A,
    FLAC_BOUND_BYTES_PER_SAMPLE,
    FLAC_BOUND_RATE_HZ,
    FLAC_CODEC,
    FLAC_EXTENSION,
    OUTPUT_FORMAT_MUXERS,
)
from pyqenc.models import Fingerprint, fingerprinter
from pyqenc.stream_model import AudioStream, LongPathYaml
from pyqenc.utils.ffmpeg_runner import (
    FFmpegRequest,
    FFmpegRunResult,
    run_ffmpeg_async,
)
from pyqenc.utils.naming import sanitize_filesystem_text

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default terminal output format
# ---------------------------------------------------------------------------

FLAC_DEFAULT: EncodeParams = EncodeParams(
    codec               = FLAC_CODEC,
    bitrate_per_channel = "0k",
    extension           = FLAC_EXTENSION,
)
"""The terminal output format for a chain that declares no ``encode`` filter.

FLAC is lossless and bitrate-agnostic, so ``bitrate_per_channel`` is a documented
**unused placeholder** for the FLAC default — the executor emits ``-c:a flac``
with **no** ``-b:a`` (FLAC ignores bitrate). It is realised as the executor's
initial ``output_format`` rather than a synthetic filter injected into the chain."""


# ---------------------------------------------------------------------------
# The injectable ffmpeg run callable
# ---------------------------------------------------------------------------

FFmpegRunner = Callable[[FFmpegRequest], Awaitable[FFmpegRunResult]]
"""Signature-compatible with :func:`run_ffmpeg_async`.

Injected into :func:`execute_chain` so tests supply a spy runner that records
each invocation's :class:`FFmpegRequest` and returns a canned
:class:`FFmpegRunResult` — no real ffmpeg."""


# ---------------------------------------------------------------------------
# Resolved chain
# ---------------------------------------------------------------------------

class ResolvedChain(Model):
    """A chain with every referenced filter's params inlined and encode resolved.

    Used both to execute the chain and as the sidecar record whose identity
    drives invalidation (:attr:`fingerprint`). ``encode`` is **always
    populated** (the last ``encode`` filter, else :data:`FLAC_DEFAULT`) so the
    sidecar captures the concrete output format and a change to it
    invalidates correctly.

    Attributes:
        name:    The chain's configured, filesystem-safe name (the
                 ``chain=<name>`` output-filename suffix).
        filters: The referenced filters as concrete, param-inlined
                 :data:`FilterInstance` objects, in chain order. No synthetic
                 FLAC filter is present.
        encode:  The effective terminal output format (last ``encode``
                 filter's format, or :data:`FLAC_DEFAULT`).
    """

    model_config = ConfigDict(frozen=True)

    name:    str
    filters: list[FilterInstance]
    encode:  EncodeParams

    @property
    def fingerprint(self) -> Fingerprint:
        """The chain's identity fingerprint: hash of the canonical dump.

        The former chain signature, now opaque — the canonical JSON itself is
        never persisted (``audio.yaml`` stores the token; debug diffs the
        config, not the sidecar), and comparisons are token equality only
        (spec 2026-10-07, Req 10b). No ``size`` belt — a chain has no
        meaningful pre-check magnitude. Unset filter params fold out
        (``exclude_none``), mirroring how ``resolve`` omits them from the
        emitted ``-af`` fragment.
        """
        return fingerprinter.of_text(self.model_dump_json(exclude_none=True))


def resolve_chain(spec: ChainSpec, palette: Mapping[str, FilterInstance]) -> ResolvedChain:
    """Resolve a :class:`ChainSpec` against the palette into a :class:`ResolvedChain`.

    Inlines each referenced filter's params (by palette lookup) and computes the
    effective ``encode``: the **last** ``encode`` filter's format (last-encode-
    wins), or :data:`FLAC_DEFAULT` when the chain declares none. No synthetic
    FLAC filter is appended to ``filters``.

    Args:
        spec:    The config-side chain definition (name + ordered filter names).
        palette: The ``audio.filters`` palette (name → validated
                 :data:`FilterInstance`). All names in ``spec.filters`` are
                 guaranteed present by config validation.

    Returns:
        The fully-resolved chain.
    """
    filters = [palette[name] for name in spec.filters]

    encode = FLAC_DEFAULT
    for inst in filters:
        if isinstance(inst, EncodeInstance):
            # Last-encode-wins: keep overwriting so the final encode filter stands.
            encode = _encode_params_from(inst)

    return ResolvedChain(name=spec.name, filters=filters, encode=encode)


def _encode_params_from(inst: EncodeInstance) -> EncodeParams:
    """Build the terminal :class:`EncodeParams` from an ``encode`` filter instance.

    Args:
        inst: An :class:`~pyqenc.audio.filters.EncodeInstance` palette entry
              (codec, bitrate_per_channel, extension).

    Returns:
        The equivalent :class:`EncodeParams` terminal target.
    """
    return EncodeParams(
        codec               = inst.codec,
        bitrate_per_channel = inst.bitrate_per_channel,
        extension           = inst.extension,
    )


# ---------------------------------------------------------------------------
# Bitrate scaling
# ---------------------------------------------------------------------------

def _parse_bitrate_bps(per_channel: str) -> int | None:
    """Parse a per-channel bitrate string into bits per second.

    Args:
        per_channel: The per-channel bitrate string (``64k``, ``0.5m``).

    Returns:
        The bitrate in bits per second, or ``None`` when unparsable.
    """
    raw = per_channel.strip().lower()
    try:
        if raw.endswith("k"):
            return int(raw[:-1]) * 1000
        if raw.endswith("m"):
            return int(float(raw[:-1]) * 1_000_000)
    except ValueError:
        pass
    return None


def _scale_bitrate(per_channel: str, channels: int) -> str:
    """Scale a per-channel bitrate string by the output channel count.

    Parses a bitrate like ``64k`` / ``0.5m``, multiplies by ``channels``, and
    re-renders in ``k`` (e.g. ``64k`` × 2 → ``128k``). A value that cannot be
    parsed is returned unchanged (a defensive fallback; config values are simple).

    Args:
        per_channel: The per-channel bitrate string (``encode`` filter's
                     ``bitrate_per_channel``), e.g. ``64k`` or ``0.5m``.
        channels:    The final layout's channel count.

    Returns:
        The total bitrate string (e.g. ``128k``).
    """
    bps = _parse_bitrate_bps(per_channel)
    if bps is None:
        logger.warning("Cannot parse bitrate_per_channel %r; using as-is", per_channel)
        return per_channel
    return f"{bps * channels // 1000}k"


def estimate_output_bytes(resolved: ResolvedChain, stream: AudioStream) -> int:
    """Bound one (track, chain) output's size, for the free-space floor.

    Lossy chains: the effective bitrate times the track's duration — the
    per-channel bitrate scaled by the SOURCE channel count, which is never
    below the downmixed output's, so the bound holds for every chain.

    FLAC (the no-``encode`` default): the PCM worst case. xiph documents
    FLAC as uncontrollable in bitrate — from around 100% of the input PCM
    rate (noise) down to almost 0 (silence) — so the bound is the decoded
    PCM size: the studio-standard 48 kHz rate (a chain hands the stream back
    at its source rate) times 4 bytes per sample, the widest depth ffmpeg's
    flac encoder takes.

    A track without a container duration (rare tag-less streams) or an
    unparsable bitrate returns ``0`` — the caller degrades to a plain
    floor check rather than blocking on a guess.

    Args:
        resolved: The chain about to run (its effective ``encode`` decides
                  the bound's shape).
        stream:   The source audio stream (channels, duration).

    Returns:
        The output's size bound in bytes.
    """
    duration = stream.info.duration_seconds
    if duration is None:
        return 0
    assert stream.info.layout is not None, "layout guaranteed by ExtractionPhase"
    channels = stream.info.layout.channels
    if resolved.encode.codec == FLAC_CODEC:
        return int(FLAC_BOUND_RATE_HZ * FLAC_BOUND_BYTES_PER_SAMPLE * channels * duration)
    bps = _parse_bitrate_bps(resolved.encode.bitrate_per_channel)
    if bps is None:
        return 0
    return int(bps * channels * duration / 8)


# ---------------------------------------------------------------------------
# Output naming
# ---------------------------------------------------------------------------

class AudioOutput(Model):
    """One processed (track, chain) output — the audio phase's payload.

    Composes the source audio stream with the chain that produces it; the
    resolved output facts are reachable through the composition (layout via
    ``stream.info.layout``, codec and extension via ``chain.encode``). Its
    name has two spellings, both derived here: :meth:`display_name` for logs
    and tables, and :func:`chain_output_path` for the disk.

    Attributes:
        stream:      The source audio stream the output is produced from.
        chain:       The chain that produces the output.
        output_path: The output's materialized location (the chain-output
                     name at the audio dir — a pure function of identity).
    """

    model_config = ConfigDict(frozen=True)

    stream:      AudioStream
    chain:       ResolvedChain
    output_path: LongPathYaml

    def display_name(self) -> str:
        """Display name — the stream's display name plus the chain token."""
        return f"{self.stream.display_name()}{CHAIN_FILENAME_SUFFIX}{self.chain.name}"

    def safe_name(self) -> str:
        """Filesystem-safe name — the sanitized display form (no extension)."""
        return sanitize_filesystem_text(self.display_name())


def chain_output_path(
    stream:    AudioStream,
    chain:     ResolvedChain,
    output_dir: Path,
) -> Path:
    """Build the output path for a (track, chain) job.

    The name is ``<stream safe name> chain=<chain-name>.<ext>`` — the
    stream's display name made filesystem-safe, carrying the full per-track
    identity (track id, codec, lang, title,
    channels) so outputs never collide across tracks — closed by the chain's
    configured name and the extension of its effective ``encode``. The
    output **directory** is supplied by the caller (the phase owns its
    dedicated audio dir) rather than derived from the source's parent, so
    chain outputs never land next to the source tracks (Phase Contract:
    each phase owns its own folder).
    Composition-only: the parsing half of the former inverse pair was
    deleted with its last consumer — recovery classifies by composed
    expected names, never by parsing found ones (Req 8 amended 2026-10-10).

    Args:
        stream:    The source audio stream (its safe name names the output).
        chain:     The chain the output is produced by — its ``name`` and
                   its effective ``encode`` (the extension) complete the name.
        output_dir: The dedicated directory chain outputs are written to.

    Returns:
        The final output path (a :class:`LongPath`).
    """
    name = f"{stream.safe_name()}{CHAIN_FILENAME_SUFFIX}{chain.name}.{chain.encode.extension}"
    return output_dir / name


# ---------------------------------------------------------------------------
# Command builders
# ---------------------------------------------------------------------------

def _build_measurement_request(stream: AudioStream, af: str) -> FFmpegRequest:
    """Build a measurement-pass request: apply ``af`` and write to the null muxer.

    No file is produced (null output), and the filter reads its measured value
    from the result's ``stderr_lines``. The input is the stream itself
    (``stream.as_input()`` — the source file + the track's ``-map`` selector),
    so the pass operates on exactly that audio stream.

    Args:
        stream: The source audio stream.
        af:     The comma-joined ``-af`` chain to measure with (never empty — a
                measurement pass always has at least the measuring filter's ``af``).

    Returns:
        The structured ffmpeg request.
    """
    return FFmpegRequest(
        inputs      = [stream.as_input()],
        output_args = (FFMPEG_ARG_AF, af),
    )


def _build_application_request(
    stream:  AudioStream,
    output:  Path,
    af:      str,
    encode:  EncodeParams,
    channels: int,
) -> FFmpegRequest:
    """Build the final application-pass request producing the output file.

    The input is the stream itself (``stream.as_input()`` — the source file +
    the track's ``-map`` selector), so the produced file contains ONLY that
    audio stream; the single-stream map never resamples or retimes the audio.

    Emits ``-af`` only when ``af`` is non-empty (an all-empty chain omits it). Emits ``-c:a <codec>``; for lossy codecs also ``-b:a <scaled>``
    (bitrate scaled by the final layout's channel count). FLAC emits **no**
    ``-b:a`` (it ignores bitrate). The output goes through the runner's
    ``.tmp`` protocol with the target container's muxer (``flac`` → ``flac``,
    ``m4a`` → ``ipod``; unmapped extensions fall back to the Matroska default).

    Args:
        stream:   The source audio stream.
        output:   The final output path.
        af:       The comma-joined ``-af`` chain (may be empty).
        encode:   The effective terminal output format.
        channels: The final layout's channel count (for bitrate scaling).

    Returns:
        The structured ffmpeg request.
    """
    output_args: tuple[str, ...] = ()
    if af:
        output_args += (FFMPEG_ARG_AF, af)
    output_args += (FFMPEG_ARG_CODEC_A, encode.codec)
    if encode.codec != FLAC_CODEC:
        output_args += (FFMPEG_ARG_BITRATE_A, _scale_bitrate(encode.bitrate_per_channel, channels))
    return FFmpegRequest(
        inputs       = [stream.as_input()],
        output_args  = output_args,
        output       = output,
        output_format = OUTPUT_FORMAT_MUXERS.get(encode.extension),
    )


# ---------------------------------------------------------------------------
# The generic executor loop
# ---------------------------------------------------------------------------

class ChainExecutionError(RuntimeError):
    """Raised when a (track, chain) job fails (a measurement or application pass)."""


async def execute_chain(
    resolved:   ResolvedChain,
    stream:     AudioStream,
    output_dir: Path,
    runner:     FFmpegRunner = run_ffmpeg_async,
) -> Path:
    """Execute one (track, chain) job as a combined ``-af`` chain, split at passes.

    The loop is fully generic: it drives each filter's ``resolve``,
    comma-joining non-empty fragments, running a
    measurement pass whenever a filter reports ``needs_pass`` and feeding only
    that single latest result back to the same filter. When a filter finishes it
    freezes its fragment into the invariant chain, adopts its ``out_layout``, and
    clears ``last_output``. With K measuring filters the loop issues
    exactly K measurement passes + 1 final application pass.

    The application pass closes with the stream restore — after the last filter
    the track's sample rate comes back, and for the FLAC output its sample
    format too (:meth:`~pyqenc.stream_model.AudioStreamInfo.restore_fragment`),
    so the stream leaves the chain as it entered it. A chosen codec takes the
    format it negotiates. A chain without filters gets no restore and keeps its
    plain command.

    Args:
        resolved:   The resolved chain (inlined filters + effective ``encode``).
        stream:     The source audio stream — read from the source file through
                    its own ``-map`` selector.
        output_dir: The dedicated directory the output file (and its ``.tmp``
                    sibling) is written to.
        runner:       The ffmpeg run callable (injectable for tests; defaults to
                      :func:`run_ffmpeg_async`).

    Returns:
        The produced output path.

    Raises:
        ChainExecutionError:  When a measurement or the application pass fails.
        NotImplementedError:  When the chain contains a ``passthrough`` filter
                              (surfaced from the filter's ``resolve``).
    """
    runnable: deque[FilterInstance] = deque(resolved.filters)

    af_parts:      list[str]              = []            # frozen fragments (invariant)
    output_format: EncodeParams           = resolved.encode  # authoritative effective target
    assert stream.info.layout is not None, "layout guaranteed by ExtractionPhase"
    layout: ChannelLayout = stream.info.layout
    last_output:   FFmpegRunResult | None = None         # only the CURRENT filter's latest pass

    while runnable:
        step = runnable[0].resolve(layout, last_output)
        # Belt-and-suspenders: honour a filter that overrides the format. The
        # resolved.encode is already the effective target (last-encode-wins), so
        # a real encode filter's output_format matches it; keeping this keeps the
        # loop consistent with the FilterStep contract without a type branch.
        if step.output_format is not None:
            output_format = step.output_format

        trial = af_parts + ([step.af] if step.af else [])   # drop empty fragments

        if step.needs_pass:
            last_output = await _run_measurement(runner, stream, trial, resolved)
        else:
            last_output = None                              # filter finished — never leak onward
            af_parts    = trial                             # freeze fragment
            layout      = step.out_layout
            runnable.popleft()

    # The stream leaves the chain as it entered it: its sample rate comes back
    # after the last filter, whatever the filters moved (loudnorm's dynamic mode
    # runs at 192 kHz), and the FLAC output also keeps the source's sample format
    # (the filter steps run in float). A chain without filters touched nothing and
    # keeps its plain command. A chosen codec takes the format it negotiates.
    restore = stream.info.restore_fragment(with_format=output_format.codec == FLAC_CODEC)
    if af_parts and restore is not None:
        af_parts.append(restore)

    af      = AF_CHAIN_SEPARATOR.join(af_parts)
    output  = chain_output_path(stream, resolved, output_dir)
    # The request carries the target container's muxer for the `.tmp` output
    # (flac -> flac, m4a -> ipod); an unmapped extension falls back to the
    # runner's Matroska default.
    muxer  = OUTPUT_FORMAT_MUXERS.get(output_format.extension)
    request = _build_application_request(stream, output, af, output_format, layout.channels)
    logger.debug("[%s] apply → %s (-af %r, -f %s)", resolved.name, output.name, af, muxer)
    result = await runner(request)
    if not result.success:
        raise ChainExecutionError(
            f"chain {resolved.name!r} application pass failed for {stream.file.path.name!r} "
            f"(ffmpeg exit code {result.returncode})"
        )
    return output


async def _run_measurement(
    runner:   FFmpegRunner,
    stream:   AudioStream,
    trial:    list[str],
    resolved: ResolvedChain,
) -> FFmpegRunResult:
    """Run one measurement pass with the joined ``trial`` filters (writes no file).

    Args:
        runner:   The injectable ffmpeg run callable.
        stream:   The source audio stream.
        trial:    The invariant fragments plus the measuring filter's ``af``.
        resolved: The chain being executed (its name gives context to the
                  error message).

    Returns:
        The measurement result; the owning filter scrapes its value from
        ``stderr_lines`` on the next ``resolve`` call.

    Raises:
        ChainExecutionError: When the measurement pass exits non-zero.
    """
    af      = AF_CHAIN_SEPARATOR.join(trial)
    request = _build_measurement_request(stream, af)
    logger.debug("[%s] measure (-af %r)", resolved.name, af)
    result  = await runner(request)
    if not result.success:
        raise ChainExecutionError(
            f"chain {resolved.name!r} measurement pass failed for {stream.file.path.name!r} "
            f"(ffmpeg exit code {result.returncode})"
        )
    return result
