"""CLI interface for the quality-based encoding pipeline."""
# CHerSun 2026

import argparse
import logging
import os
import shutil
import signal
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pyqenc
from pyqenc.api import (
    extract_streams,
    measure_quality,
    merge_final,
    process_audio,
    run_pipeline,
)
from pyqenc.app_config import AppConfig, load_app_config
from pyqenc.app_metrics import flush_all_metrics
from pyqenc.constants import (
    CONFIG_DIR_HOME,
    CONFIG_FILENAME_CWD,
    CONFIG_FILENAME_HOME,
    DEFAULT_SCREENSHOT_COUNT,
    FAILURE_SYMBOL_MAJOR,
    HAMPEL_LOOKBACK,
    SUCCESS_SYMBOL_MAJOR,
)
from pyqenc.models import (
    CleanupLevel,
    CropParams,
    EncodingPlan,
    ScaleMode,
    ScaleSpec,
)
from pyqenc.utils.ffmpeg_runner import kill_all_ffmpeg
from pyqenc.utils.log_format import fmt_key_value_table
from pyqenc.utils.logging import setup_logging
from pyqenc.utils.long_path import LongPath
from pyqenc.utils.process import lower_process_priority

logger = logging.getLogger(__name__)


def _parse_strategies(strategies_str: str | None) -> list[str] | None:
    """Parse comma-separated encoding strategies into a list of pattern strings.

    Returns ``None`` meaning "use defaults from config", or a non-empty list
    of pattern strings to pass to the strategy expander.

    Raises:
        ValueError: If the strategies string is empty or contains only whitespace
            (an empty profile part is invalid in the pattern syntax).
    """
    if strategies_str is None:
        return None
    stripped = strategies_str.strip()
    if not stripped:
        raise ValueError(
            "Empty --strategies value is not allowed. "
            "Omit --strategies to use the defaults from config, "
            "or use '*' to select all profiles with their default presets."
        )
    return [s.strip() for s in stripped.split(",") if s.strip()]


def _parse_cleanup_level(cleanup_value: str | None) -> CleanupLevel:
    """Parse the --cleanup flag value into a ``CleanupLevel``.

    Raises:
        argparse.ArgumentTypeError: If the value is not recognised.
    """
    if cleanup_value is None:
        return CleanupLevel.NONE
    if cleanup_value.lower() == "":
        return CleanupLevel.INTERMEDIATE
    if cleanup_value.lower() == "all":
        return CleanupLevel.ALL
    raise argparse.ArgumentTypeError(
        f"Invalid --cleanup value '{cleanup_value}'. Expected no argument or 'all'."
    )


_QUALITY_PAIR_SEPARATORS: tuple[str, ...] = (":", "..", "-")


def _parse_quality_override(quality_str: str | None) -> tuple[Decimal, Decimal] | None:
    """Parse the ``-q/--quality`` value into raw pair bounds.

    Accepts a single decimal value (``"18"`` → the fixed point ``[18, 18]``)
    or a pair separated by any of :data:`_QUALITY_PAIR_SEPARATORS`
    (``"18:24"``, ``"18-24"``, ``"18..24"``).  The pair is returned in input
    order — canonical ``(lower, upper)`` normalization is owned solely by
    :meth:`AppConfig.build_encoding_plan`, and the codec's direction
    convention is applied during its strategy expansion.

    Args:
        quality_str: Raw CLI value, or ``None`` when the flag was not given.

    Returns:
        The pair bounds in input order, or ``None`` when the flag was not
        given.

    Raises:
        ValueError: If the value is not a decimal value / pair.
    """
    if quality_str is None:
        return None
    text = quality_str.strip()
    try:
        value = Decimal(text)
        return (value, value)
    except InvalidOperation:
        pass
    for separator in _QUALITY_PAIR_SEPARATORS:
        if separator not in text:
            continue
        left, right = (part.strip() for part in text.split(separator, 1))
        try:
            return Decimal(left), Decimal(right)
        except InvalidOperation:
            break
    raise ValueError(
        f"Invalid --quality value '{quality_str}'. "
        f"Expected a single decimal value ('18') or a pair separated by "
        f"one of {', '.join(_QUALITY_PAIR_SEPARATORS)} ('18:24')."
    )


def _resolve_crop_params(args: argparse.Namespace) -> CropParams | None:
    """Parse crop parameters from CLI args into a ``CropParams`` instance.

    Returns:
        An explicit ``CropParams`` (including empty/no-op) if ``--crop`` was given.
        ``None`` as a sentinel meaning "auto-resolve from job.yaml".

    Raises:
        ValueError: On bad ``--crop`` format.
    """
    crop_str = getattr(args, "crop", None)
    if crop_str:
        return CropParams.parse(crop_str)
    return None


# ---------------------------------------------------------------------------
# Argument group helpers
# ---------------------------------------------------------------------------

def _add_base_arguments(parser: argparse.ArgumentParser) -> None:
    """Add arguments universal to ALL subcommands."""
    parser.add_argument(
        "-d", "--work-dir",
        type=LongPath,
        default=LongPath("."),
        help="Working directory (default: .)",
    )
    parser.add_argument(
        "--log-level",
        choices=["debug", "info", "warning", "critical"],
        default="info",
        help="Logging level (default: info)",
    )


def _add_pipeline_arguments(parser: argparse.ArgumentParser, *, cleanup: bool = True) -> None:
    """Add arguments common to all pipeline-phase subcommands (not used by measure/config).

    The ``cleanup`` keyword omits ``--cleanup`` for commands whose outputs are
    the product (``extract`` — materialized files must not be cleanable).
    """
    parser.add_argument(
        "-y", "--execute",
        action="store_true",
        default=False,
        help="Execute phases (default: dry-run). Without this flag only a dry-run is performed.",
    )
    if cleanup:
        parser.add_argument(
            "--cleanup",
            nargs="?",
            const="intermediate",
            metavar="all",
            help=(
                "Cleanup level for intermediate files. "
                "--cleanup (no argument): delete workspace files per artifact after completion. "
                "--cleanup all: also delete remaining intermediate directories after full pipeline success."
            ),
        )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Grant permission for destructive invalidation effects this run "
            "(e.g. wiping the attempt workspace when the source content "
            "changed). Without it such conditions stop the run with a fatal "
            "error; the flag alone wipes nothing."
        ),
    )
    parser.add_argument(
        "--no-metrics",
        action="store_true",
        default=False,
        help="Suppress process metrics.yaml output (pipeline run stats). Does not affect quality metrics measurements.",
    )


def _add_filter_arguments(parser: argparse.ArgumentParser) -> None:
    """Add stream filter arguments (used by subcommands that depend on ExtractionPhase)."""
    parser.add_argument(
        "-i", "--include",
        type=str,
        dest="include",
        help="Extraction RegEx pattern to include streams. Default: include all",
    )
    parser.add_argument(
        "-x", "--exclude",
        type=str,
        dest="exclude",
        help="Extraction RegEx pattern to exclude streams. Default: exclude none",
    )


def _add_crop_arguments(parser: argparse.ArgumentParser) -> None:
    """Add crop arguments (used by subcommands that depend on ExtractionPhase)."""
    parser.add_argument(
        "-c", "--crop",
        type=str,
        metavar="CROP",
        help=(
            "Manual crop parameters: 'top,bottom' or 'top,bottom,left,right'. "
            "Use '0,0' to disable automatic black border detection and cropping."
        ),
    )


def _add_chunking_arguments(parser: argparse.ArgumentParser) -> None:
    """Add chunking arguments (used by subcommands that depend on ChunkingPhase)."""
    parser.add_argument(
        "--min-scene-length",
        type=int,
        default=None,
        dest="min_scene_length",
        metavar="FRAMES",
        help="Hard minimum scene length in frames, more than "
             f"{HAMPEL_LOOKBACK} (default: from config). "
             "The only length ruler. The splitter stops at statistical "
             "uniformity.",
    )


_QUALITY_TARGET_HELP: str = (
    "Quality targets: a target profile name (e.g. 'high'; from config or comma-separated "
    "metric-statistic:value pairs (e.g. 'vmaf-min:95,ssim-med:98,vif-min:95'). "
    "All metrics are normalized to 0–100 where 100≈lossless. "
    "Landmarks: VMAF 95+ good, SSIM 98+ good, PSNR 40–60 typical, VIF 92+ good. "
    "Note: don't use 'vmaf-min' - has a first frame bias. "
    "Note: 'min' stat could be volatile, especially with sampling. "
)


def _add_concurrency_argument(parser: argparse.ArgumentParser) -> None:
    """Add the concurrency override (used by subcommands with a bounded-work domain)."""
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        metavar="N",
        dest="concurrency",
        help=(
            "Override concurrency defined in config for all modes (encoding, audio, measurement)."
        ),
    )


def _add_quality_arguments(parser: argparse.ArgumentParser) -> None:
    """Add quality/encoding arguments (used by subcommands that depend on EncodingPhase)."""
    parser.add_argument(
        "-t", "--targets",
        type=str,
        default=None,
        metavar="QUALITY_TARGETS",
        dest="targets",
        help=_QUALITY_TARGET_HELP,
    )
    parser.add_argument(
        "-s", "--strategies",
        type=str,
        default=None,
        dest="strategies",
        help=(
            "Encoding strategies as comma-separated profile[+preset] patterns "
            "(e.g. 'h265*', 'h265-aq+slow,h264+veryslow'). "
            "Profile part is required; preset part is optional — omit it to use "
            "each codec's default preset. Use '*' for all profiles with their "
            "default presets, or '*+*' for all profiles with all presets. "
            "If not specified, uses defaults from config file."
        ),
    )
    parser.add_argument(
        "-q", "--quality",
        type=str,
        default=None,
        metavar="V",
        dest="quality",
        help=(
            "Quality knob override applied to every matched strategy. "
            "A single value ('18') pins the knob — a fixed-quality run with the "
            "per-chunk search disabled. A pair ('18:24', '18-24', '18..24') "
            "constrains the search band; input order is free, each codec's own "
            "direction convention decides meaning. Replaces profile-level "
            "quality_range (precedence: CLI > profile > codec bounds)."
        ),
    )
    parser.add_argument(
        "-n", "--no-optimize",
        action="store_false",
        dest="optimize",
        default=True,
        help=(
            "Disable optimization phase and produce output for all strategies. "
            "Fixed runs skip attempt measurements too (no elimination, no "
            "anchor to judge them); the merged-output measurement stays."
        ),
    )
    parser.add_argument(
        "-N", "--no-measure",
        action="store_false",
        dest="measure",
        default=True,
        help=(
            "Skip quality measurements: always the merged-output measurement "
            "(its target verdicts and missed-target warnings are not produced "
            "either; run 'pyqenc measure <output>' afterwards for quality "
            "metrics), plus attempt measurement on fixed runs (a multi-"
            "strategy elimination still measures its own small test "
            "population). The per-chunk search itself always measures; "
            "it steers by the results."
        ),
    )
    parser.add_argument(
        "--sampling",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Frame sampling factor for quality metrics measurement: measure every N-th frame. "
            "Min: 1 (every frame measured). Default: from config. "
            "Directly affects reliability of metrics. Values above 20 are not recommended."
        ),
    )
    parser.add_argument(
        "--no-visual-hash",
        action="store_true",
        help="Disable emoji visual hash prefix on chunk log lines (default: enabled).",
    )
    _add_scale_arguments(parser)


def _add_scale_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the output-scale arguments (plan-coupled on encoding intents; the
    measuring scale on the measure intent — one flag, one meaning)."""
    parser.add_argument(
        "--scale",
        type=str,
        default=None,
        metavar="W[xH]",
        help=(
            "Scale the output to this resolution: W pins the width (height "
            "free), WxH a box (or the exact target under --scale-mode exact). "
            "Crop is applied first; the mapping mode decides how the target "
            "is reached. No upscaling (except a deliberate --scale-mode "
            "exact); a target the source already satisfies is a no-op. "
            "Omit for no scaling. On the measure intent both compared videos "
            "are scaled to the computed resolution for a common measuring "
            "scale (screenshots unaffected)."
        ),
    )
    parser.add_argument(
        "--scale-mode",
        type=str,
        default=ScaleMode.CONTAIN.value,
        choices=[m.value for m in ScaleMode if m != ScaleMode.OFF],
        help=(
            "How --scale maps onto the cropped source: contain (default) fits "
            "inside the box preserving aspect; cover scales down to the "
            "minimum size that reaches the box on both axes; exact uses the "
            "WxH target verbatim — aspect may change by design (the "
            "fix-distorted-aspect tool) and the output snaps to square pixels."
        ),
    )


# ---------------------------------------------------------------------------
# Config assembly helper
# ---------------------------------------------------------------------------

def _parse_targets(targets_str: str | None) -> list[str] | None:
    """Parse comma-separated quality targets into raw target strings.

    Returns ``None`` meaning "use the default target profile from config".

    Raises:
        ValueError: If the value contains no target tokens — targets are the
            search's acceptance bar; an empty value is not a valid bar.
    """
    if targets_str is None:
        return None
    tokens = [t.strip() for t in targets_str.split(",") if t.strip()]
    if not tokens:
        raise ValueError(
            "Empty --targets value is not allowed. "
            "Omit --targets to use default_target_profile from config, "
            "or pass a target profile name or metric-stat:value pairs."
        )
    return tokens


def _build_config(args: argparse.Namespace) -> AppConfig:
    """Load app config and apply the plain CLI overrides present in *args*.

    Plain overrides (extraction filters, chunking, measurement sampling, and
    the non-resolution encoding flags) are direct assignments; the config's
    raw fields are never written by anything resolution-coupled.

    Only attributes that are actually defined on *args* are applied, so the
    same helper works correctly for every subcommand regardless of which
    argument groups were added to its parser — including the audio
    subcommand, which must not depend on the video config being resolvable.

    Returns:
        The assembled ``AppConfig``.

    Raises:
        ValueError: If any plain override value is invalid.
    """
    config = load_app_config()

    # --- extraction ---
    if getattr(args, "include", None) is not None:
        config.extraction.include = args.include
    if getattr(args, "exclude", None) is not None:
        config.extraction.exclude = args.exclude

    # --- chunking ---
    if getattr(args, "min_scene_length", None) is not None:
        config.chunking.min_scene_length = args.min_scene_length

    # --- plain encoding flags (no resolution coupling) ---
    concurrency = getattr(args, "concurrency", None)
    if concurrency is not None:
        # One flag, every knob (Req 5): each phase consumes only its own
        # domain's field; per-domain control is the config file's job.
        config.encoding.concurrency    = concurrency
        config.audio.concurrency       = concurrency
        config.measurement.concurrency = concurrency

    sampling = getattr(args, "sampling", None)
    if sampling is not None:
        config.measurement.sampling = sampling

    no_visual_hash = getattr(args, "no_visual_hash", False)
    config.encoding.visual_hash = not no_visual_hash

    return config


def _build_plan(args: argparse.Namespace, config: AppConfig) -> EncodingPlan:
    """Build the run's encoding plan from quality args + the config's raws.

    The plan-coupled overrides — ``--strategies``, ``--targets``,
    ``-q``, ``--no-optimize``, ``--no-measure`` — are arguments to the single
    ``build_encoding_plan`` call. Called by the video subcommands only; the
    plan is video-work state.

    Raises:
        ValueError: If any override value is invalid (unknown profile, quality
            override outside a codec's range or off its granularity grid,
            mixed quality labels under ``-q``, a mixed fixed/searched strategy
            set, no strategies, targets naming one metric-statistic pair
            twice, or a searched run without targets).
    """
    return config.build_encoding_plan(
        optimize   = args.optimize,
        measure    = args.measure,
        strategies = _parse_strategies(getattr(args, "strategies", None)),
        targets    = _parse_targets(getattr(args, "targets", None)),
        quality    = _parse_quality_override(getattr(args, "quality", None)),
        scale_target = getattr(args, "scale", None),
        scale_mode   = ScaleMode(getattr(args, "scale_mode", ScaleMode.CONTAIN.value)),
    )


# ---------------------------------------------------------------------------
# Subcommand definitions
# ---------------------------------------------------------------------------

def _add_source_argument(p: argparse.ArgumentParser) -> None:
    """Add the source video positional that the pipeline and extract commands share."""
    p.add_argument("source", type=LongPath, help="Source MKV video file")


def _add_video_chain_arguments(p: argparse.ArgumentParser) -> None:
    """Add the arguments the video chain consumes on top of the pipeline ones.

    Shared by the `auto` and `video` subcommands: crop, chunking, concurrency
    and quality.
    """
    _add_pipeline_arguments(p)
    _add_filter_arguments(p)
    _add_crop_arguments(p)
    _add_chunking_arguments(p)
    _add_concurrency_argument(p)
    _add_quality_arguments(p)


def _create_auto_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Create the 'auto' subcommand (the complete pipeline)."""
    p = subparsers.add_parser(
        "auto",
        help="Execute the complete pipeline — audio processing and the video chain through the final merge",
    )
    _add_source_argument(p)
    _add_base_arguments(p)
    _add_video_chain_arguments(p)
    p.set_defaults(func=_cmd_auto)


def _create_video_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Create the 'video' subcommand (the video chain only)."""
    p = subparsers.add_parser(
        "video",
        help="Process the video chain only — probe, chunking, optimization, encoding and merge (no audio work)",
    )
    _add_source_argument(p)
    _add_base_arguments(p)
    _add_video_chain_arguments(p)
    p.set_defaults(func=_cmd_video)


def _create_audio_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Create the 'audio' subcommand (audio processing only)."""
    p = subparsers.add_parser(
        "audio",
        help="Process audio streams only (normalization chains; never touches the video stream)",
    )
    _add_source_argument(p)
    _add_base_arguments(p)
    _add_pipeline_arguments(p)
    _add_filter_arguments(p)
    _add_concurrency_argument(p)
    p.set_defaults(func=_cmd_audio)


def _create_extract_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Create the 'extract' subcommand (end-user stream materialization)."""
    p = subparsers.add_parser(
        "extract",
        help="Materialize streams from the source into standalone files (all kinds, incl. video and audio)",
    )
    _add_source_argument(p)
    _add_base_arguments(p)
    _add_pipeline_arguments(p, cleanup=False)
    _add_filter_arguments(p)
    p.set_defaults(func=_cmd_extract)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

@dataclass(frozen=True, kw_only=True)
class _VideoRun:
    """What the `auto` and `video` commands resolve before the video chain runs.

    Attributes:
        config:      The assembled application configuration.
        plan:        The run's resolved encoding plan.
        crop_params: Manual crop parameters, or ``None`` for automatic cropping.
        cleanup:     The requested cleanup level.
    """

    config:      AppConfig
    plan:        EncodingPlan
    crop_params: CropParams | None
    cleanup:     CleanupLevel


def _resolve_video_run(args: argparse.Namespace) -> _VideoRun | None:
    """Resolve what the video chain consumes from the parsed command line.

    Returns:
        The resolved inputs, or ``None`` when the crop parameters or the
        configuration are invalid — the reason is logged.
    """
    try:
        crop_params = _resolve_crop_params(args)
    except ValueError as e:
        logger.critical(f"Invalid crop parameters: {e}")
        return None
    try:
        config = _build_config(args)
        plan   = _build_plan(args, config)
    except ValueError as e:
        logger.critical(f"Invalid configuration: {e}")
        return None
    return _VideoRun(
        config      = config,
        plan        = plan,
        crop_params = crop_params,
        cleanup     = _parse_cleanup_level(args.cleanup),
    )


def _cmd_auto(args: argparse.Namespace) -> int:
    """Execute the 'auto' subcommand: audio processing and the video chain through the final merge."""
    logger.info("Starting automatic pipeline execution")
    logger.info("")

    run = _resolve_video_run(args)
    if run is None:
        return 1
    execute = args.execute
    strategies = _parse_strategies(getattr(args, "strategies", None))
    strategy_display = (
        "using defaults from config file" if strategies is None
        else ", ".join(s.display_name() for s in run.plan.strategies)
    )
    fmt_key_value_table({
        "Source:":         args.source,
        "Work directory:": args.work_dir,
        "Cropping:":       f"manual ({run.crop_params})" if run.crop_params else "automatic",
        "Scaling:":        (
            f"{run.plan.scale.mode.value} {run.plan.scale.width}"
            + (f"x{run.plan.scale.height}" if run.plan.scale.height is not None else "")
        ) if run.plan.scale is not None else "none",
        "Strategies:":     strategy_display,
        "Targets:":        ", ".join(t.display_name() for t in run.plan.targets),
        "Work mode:":      "DRY-RUN (no changes will be made)" if not execute else "EXECUTE",
    })

    try:
        result = run_pipeline(
            config      = run.config,
            plan        = run.plan,
            source      = args.source,
            work_dir    = args.work_dir,
            force       = args.force,
            cleanup     = run.cleanup,
            no_metrics  = args.no_metrics,
            dry_run     = not execute,
            crop_params = run.crop_params,
        )
        if result.success:
            logger.info(f"{SUCCESS_SYMBOL_MAJOR} Pipeline completed successfully")
            return 0
        logger.critical(f"{FAILURE_SYMBOL_MAJOR} Pipeline failed: {result.error}")
        return 1
    except Exception as e:
        logger.critical(f"{FAILURE_SYMBOL_MAJOR} Pipeline failed: {e}", exc_info=True)
        return 1


def _cmd_video(args: argparse.Namespace) -> int:
    """Execute the 'video' subcommand: the video chain only, through the final merge."""
    logger.info("Starting video processing")
    logger.info("")

    run = _resolve_video_run(args)
    if run is None:
        return 1
    try:
        result = merge_final(
            config      = run.config,
            plan        = run.plan,
            source      = args.source,
            work_dir    = args.work_dir,
            force       = args.force,
            cleanup     = run.cleanup,
            no_metrics  = args.no_metrics,
            dry_run     = not args.execute,
            crop_params = run.crop_params,
        )
        if not result.success:
            logger.critical(f"{FAILURE_SYMBOL_MAJOR} Video processing failed: {result.error}")
            return 1
        files = result.output_files
        if files:
            logger.info(f"{SUCCESS_SYMBOL_MAJOR} Video processing completed successfully: {len(files)} file(s)")
            for path in files:
                logger.info(f"  {path}")
        else:
            logger.info(f"{SUCCESS_SYMBOL_MAJOR} Video processing completed (no new files created)")
        return 0
    except Exception as e:
        logger.critical(f"{FAILURE_SYMBOL_MAJOR} Video processing failed: {e}", exc_info=True)
        return 1


def _cmd_audio(args: argparse.Namespace) -> int:
    """Execute the 'audio' subcommand: audio processing only."""
    logger.info("Starting audio processing")
    logger.info("")

    try:
        config = _build_config(args)
    except ValueError as e:
        logger.critical(f"Invalid configuration: {e}")
        return 1
    cleanup = _parse_cleanup_level(args.cleanup)
    try:
        result = process_audio(
            config     = config,
            source     = args.source,
            work_dir   = args.work_dir,
            force      = args.force,
            cleanup    = cleanup,
            no_metrics = args.no_metrics,
            dry_run    = not args.execute,
        )
        if result.success:
            logger.info(f"{SUCCESS_SYMBOL_MAJOR} Audio processing completed successfully")
            return 0
        logger.critical(f"{FAILURE_SYMBOL_MAJOR} Audio processing failed: {result.error}")
        return 1
    except Exception as e:
        logger.critical(f"{FAILURE_SYMBOL_MAJOR} Audio processing failed: {e}", exc_info=True)
        return 1


def _cmd_extract(args: argparse.Namespace) -> int:
    """Execute the 'extract' subcommand (end-user stream materialization)."""

    logger.info("Starting stream materialization (extract)")
    logger.info(f"Source: {args.source}")

    try:
        config = _build_config(args)
    except ValueError as e:
        logger.critical(f"Invalid configuration: {e}")
        return 1

    try:
        result = extract_streams(
            config      = config,
            source      = args.source,
            work_dir    = args.work_dir,
            force       = args.force,
            no_metrics  = args.no_metrics,
            dry_run     = not args.execute,
            materialize = True,
        )
        if result.success:
            logger.info("Materialization completed successfully")
            return 0
        logger.critical(f"Materialization failed: {result.error}")
        return 1
    except Exception as e:
        logger.critical(f"Materialization failed: {e}", exc_info=True)
        return 1


# ---------------------------------------------------------------------------
# Config subcommand
# ---------------------------------------------------------------------------

def _create_config_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Create the 'config' subcommand for copying configuration files."""
    p = subparsers.add_parser(
        "config",
        help="Copy the active config to a target location for customisation",
        description=(
            "Finds the active config (current dir > user home > built-in default) "
            "and copies it to the target location. "
            "Without -y only announces what would be done."
        ),
    )
    p.add_argument(
        "target_dir",
        nargs="?",
        type=Path,
        default=None,
        help=(
            "Target directory for the config copy. "
            "Omit to target user home (~/.config/pyqenc/config.yaml). "
            "Use '.' for the current working directory (pyqenc.yaml)."
        ),
    )
    p.add_argument(
        "-y", "--execute",
        action="store_true",
        default=False,
        help="Execute the copy (default: dry-run, only announce).",
    )
    p.add_argument(
        "-d", "--work-dir",
        type=LongPath,
        default=LongPath("."),
        help="Working directory (default: .)",
    )
    p.add_argument(
        "--log-level",
        choices=["debug", "info", "warning", "critical"],
        default="info",
        help="Logging level (default: info)",
    )
    p.set_defaults(func=_cmd_config)


def _cmd_config(args: argparse.Namespace) -> int:
    """Execute the 'config' subcommand."""

    if args.target_dir is None:
        target = Path.home() / CONFIG_DIR_HOME / CONFIG_FILENAME_HOME
    else:
        target_dir = args.target_dir.resolve()
        if target_dir == Path.cwd().resolve():
            target = Path.cwd() / CONFIG_FILENAME_CWD
        else:
            target = target_dir / CONFIG_FILENAME_HOME

    _config = load_app_config()
    source  = _config.source_paths[-1].resolve()
    target  = target.resolve()

    logger.debug("Config source resolved to: %s", source)
    logger.debug("Config target resolved to: %s", target)

    if source == target:
        logger.error("Source and target are the same file (%s) — nothing to do.", source)
        return 1

    if not args.execute:
        logger.info("DRY-RUN: would copy config")
        logger.info("  from: %s", source)
        logger.info("    to: %s", target)
        logger.info("Run with -y / --execute to apply.")
        return 0

    tmp = target.with_suffix(target.suffix + ".tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, tmp)
        tmp.rename(target)
    except Exception as e:  # noqa: BLE001
        logger.critical("Failed to copy config: %s", e)
        tmp.unlink(missing_ok=True)
        return 1

    logger.info("Config copied")
    logger.info("  from: %s", source)
    logger.info("    to: %s", target)
    return 0


# ---------------------------------------------------------------------------
# Measure subcommand
# ---------------------------------------------------------------------------

def _create_measure_subcommand(subparsers: argparse._SubParsersAction) -> None:
    """Create the 'measure' subcommand for standalone quality measurement."""
    p = subparsers.add_parser(
        "measure",
        help="Measure quality metrics between source and encoded video(s)",
    )
    p.add_argument(
        "source",
        type=LongPath,
        help=(
            "Reference (original/lossless) video file. "
            "ORDER MATTERS: swapping source and distorted produces incorrect metrics (VMAF is not symmetric)."
        ),
    )
    p.add_argument(
        "distorted",
        type=LongPath,
        nargs="*",
        default=[],
        help=(
            "Zero or more encoded/distorted video files to measure against the source. "
            "Omit all to run in screenshots-only mode (no metric computation)."
        ),
    )
    _add_base_arguments(p)
    _add_crop_arguments(p)
    _add_concurrency_argument(p)
    p.add_argument(
        "-N", "--no-measure",
        action="store_false",
        dest="measure",
        default=True,
        help=(
            "Skip quality measurement: take screenshots only for every listed "
            "video (no metrics, quality graphs, or sidecars)."
        ),
    )
    p.add_argument(
        "--sampling",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Frame sampling factor for quality metrics measurement: measure every N-th frame. "
            "Min: 1 (every frame measured). Default: from config. "
            "Directly affects reliability of metrics. A tradeoff between precision and speed."
        ),
    )
    _add_scale_arguments(p)
    p.add_argument(
        "--screenshots",
        type=int,
        default=DEFAULT_SCREENSHOT_COUNT,
        metavar="N",
        help=f"Screenshots to capture from each video (default: {DEFAULT_SCREENSHOT_COUNT}, min 1). In interval mode (--every), acts as a cap.",
    )
    p.add_argument(
        "--every",
        type=str,
        default=None,
        metavar="DURATION",
        help=(
            "Capture one screenshot per interval (e.g. 30, 30s, 5m, 1h30m). "
            "Can be combined with --screenshots to cap the total count."
        ),
    )
    p.add_argument(
        "--include-edges",
        action="store_true",
        default=False,
        dest="screenshot_include_edges",
        help="Include frame 0 and the last frame in screenshot positions (count mode only, default: off).",
    )
    p.set_defaults(func=_cmd_measure)


def _cmd_measure(args: argparse.Namespace) -> int:
    """Execute the 'measure' subcommand."""

    try:
        crop_params = _resolve_crop_params(args)
    except ValueError as e:
        logger.critical(f"Invalid crop parameters: {e}")
        return 1

    _config  = load_app_config()

    try:
        # One flag, every knob (Req 5) — validated assignments; the measure
        # run consumes only the measurement domain's values.
        cli_concurrency = getattr(args, "concurrency", None)
        if cli_concurrency is not None:
            _config.encoding.concurrency    = cli_concurrency
            _config.audio.concurrency       = cli_concurrency
            _config.measurement.concurrency = cli_concurrency
        cli_sampling = getattr(args, "sampling", None)
        if cli_sampling is not None:
            _config.measurement.sampling = cli_sampling

        scale_spec = None
        if args.scale is not None:
            scale_spec = ScaleSpec.parse(
                args.scale,
                mode     = ScaleMode(args.scale_mode),
                algorithm= _config.encoding.scale_algorithm,
            )

        measure_quality(
            source_video             = args.source,
            work_dir                 = args.work_dir,
            distorted_videos         = args.distorted,
            crop_params              = crop_params,
            sampling                 = _config.measurement.sampling,
            concurrency              = _config.measurement.concurrency,
            screenshot_count         = args.screenshots,
            screenshot_interval      = args.every,
            screenshot_include_edges = args.screenshot_include_edges,
            scale                    = scale_spec,
            measure                  = args.measure,
        )
        return 0
    except FileNotFoundError as e:
        logger.critical("%s", e)
        return 1
    except ValueError as e:
        logger.critical("Invalid arguments: %s", e)
        return 1
    except Exception as e:
        logger.critical("Measure failed: %s", e, exc_info=True)
        return 1


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def main() -> int:
    """Main CLI entry point.

    Returns:
        Exit code (0 for success, non-zero for failure)
    """
    parser = argparse.ArgumentParser(
        prog="pyqenc",
        description="Quality-based video encoding pipeline with automatic cropping",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Dry-run mode (default) - see what would be done
  pyqenc auto source.mkv

  # Execute all phases with default settings
  pyqenc auto source.mkv -y

  # Custom quality target and strategies
  pyqenc auto source.mkv --targets high --strategies h265-aq -y
  pyqenc auto source.mkv --targets vmaf-min:95 --strategies h265-aq -y

  # Fixed-quality run: pin the knob, skip the per-chunk search
  pyqenc auto source.mkv -q 18 -y

  # Use all profiles with their default presets
  pyqenc auto source.mkv --strategies "*" -y

  # Disable optimization (encode all strategies)
  pyqenc auto source.mkv --no-optimize -y

  # Disable automatic cropping
  pyqenc auto source.mkv --crop "0,0" -y

  # Manual crop specification
  pyqenc auto source.mkv --crop "140,140" -y

  # Multiple strategies
  pyqenc auto source.mkv --strategies h265-aq,h264 -y

  # Delete attempt files as each chunk completes
  pyqenc auto source.mkv -y --cleanup

  # Delete all intermediate directories after full pipeline success
  pyqenc auto source.mkv -y --cleanup all

  # Video chain only (no audio work)
  pyqenc video source.mkv -y

  # Audio processing only (never touches the video stream)
  pyqenc audio source.mkv -y

  # Materialize every stream as standalone files (video and audio included)
  pyqenc extract source.mkv -y

  # Materialize everything except video, with an exclusion filter
  pyqenc extract source.mkv --exclude "video-" -y
        """,
    )

    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {pyqenc.__version__}",
    )

    subparsers = parser.add_subparsers(
        title="subcommands",
        description="Available commands",
        dest="subcommand",
        required=True,
    )

    _create_auto_subcommand(subparsers)
    _create_video_subcommand(subparsers)
    _create_audio_subcommand(subparsers)
    _create_extract_subcommand(subparsers)
    _create_config_subcommand(subparsers)
    _create_measure_subcommand(subparsers)

    args = parser.parse_args()

    setup_logging(args.log_level)
    logger.info("Welcome to pyqenc v%s", pyqenc.__version__)

    lower_process_priority()


    def _sigint_handler(_signum: int, _frame: object) -> None:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        kill_all_ffmpeg()
        flush_all_metrics()
        logger.warning("Cancelled by user.")
        os._exit(130)

    signal.signal(signal.SIGINT, _sigint_handler)

    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
