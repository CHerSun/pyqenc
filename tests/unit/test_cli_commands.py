"""CLI command-surface tests (2026-10-05 cli-intent-commands, Req 1, 9.4, 9.5).

The six-command set (removed subcommands absent), the pipeline commands'
parser shapes, and each handler's api call contract. The api boundaries are
patched; the config load is pinned to the bundled defaults so the tests never
read a developer's user config.
"""

# CHerSun 2026

import argparse
from unittest.mock import MagicMock, patch

import pytest

from pyqenc import cli
from pyqenc.app_config import load_app_config

_DEFAULT_CONFIG = load_app_config(default_only=True)


def _extract_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="subcommand", required=True)
    cli._create_extract_subcommand(subparsers)
    return parser


def _pipeline_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="subcommand", required=True)
    for create in (
        cli._create_auto_subcommand,
        cli._create_video_subcommand,
        cli._create_audio_subcommand,
    ):
        create(subparsers)
    return parser


class TestCommandSet:
    def test_intent_commands_present(self, tmp_path) -> None:
        for name in ("auto", "video", "audio"):
            args = _pipeline_parser().parse_args([name, str(tmp_path / "src.mkv")])
            assert args.subcommand == name

    def test_removed_commands_absent(self, tmp_path) -> None:
        """Req 1: chunk/encode/merge are removed with no compatibility path."""
        parser = _pipeline_parser()
        for name in ("chunk", "encode", "merge"):
            with pytest.raises(SystemExit):
                parser.parse_args([name, str(tmp_path / "src.mkv")])

    def test_video_carries_the_video_chain_groups(self, tmp_path) -> None:
        args = _pipeline_parser().parse_args(
            ["video", str(tmp_path / "src.mkv"), "--targets", "vmaf-med:97", "--crop", "0,0"],
        )
        assert args.targets == "vmaf-med:97"
        assert args.crop == "0,0"
        assert hasattr(args, "min_scene_length")  # chunking group present

    def test_audio_has_no_video_groups(self, tmp_path) -> None:
        args = _pipeline_parser().parse_args(["audio", str(tmp_path / "src.mkv")])
        for absent in ("crop", "targets", "strategies", "min_scene_length"):
            assert not hasattr(args, absent), absent


class TestPipelineHandlers:
    """Each pipeline command prepares its inputs and calls its own api entry point.

    The handlers call the api entry points the cli module imports, so those
    names are patched there and their keyword arguments are recorded. A
    command runs the way `main()` runs it: through the handler its parser
    attached.
    """

    @staticmethod
    def _run(name: str, tmp_path, run_success: bool = True,
             extra_args: list[str] | None = None):
        source = tmp_path / "src.mkv"
        source.write_bytes(b"\x00" * 16)
        args = _pipeline_parser().parse_args(
            [name, str(source), "-y", "--work-dir", str(tmp_path / "work")]
            + (extra_args or []),
        )
        recorded: dict[str, dict] = {}

        def fake(entry: str):
            def run(**kwargs: object) -> MagicMock:
                recorded[entry] = kwargs
                return MagicMock(
                    success=run_success,
                    error=None if run_success else "boom",
                    output_files=[tmp_path / "out.mkv"] if run_success and entry == "merge_final" else [],
                )

            return run

        with (
            patch.object(cli, "load_app_config", return_value=_DEFAULT_CONFIG),
            patch.object(cli, "run_pipeline", side_effect=fake("run_pipeline")),
            patch.object(cli, "merge_final", side_effect=fake("merge_final")),
            patch.object(cli, "process_audio", side_effect=fake("process_audio")),
        ):
            rc = args.func(args)
        return rc, recorded

    @pytest.mark.parametrize(
        ("name", "entry"),
        [("auto", "run_pipeline"), ("video", "merge_final"), ("audio", "process_audio")],
    )
    def test_each_command_calls_its_own_entry_point(self, tmp_path, name: str, entry: str) -> None:
        """Bug guarded: the commands reached the api through a dict of parameter
        names and a loosely typed runner, so a command could call the wrong
        entry point, or a renamed parameter, with no test noticing."""
        rc, recorded = self._run(name, tmp_path)

        assert rc == 0
        assert set(recorded) == {entry}

    def test_video_passes_plan_and_crop_to_its_entry_point(self, tmp_path) -> None:
        rc, recorded = self._run("video", tmp_path)

        assert rc == 0
        assert {"plan", "crop_params"} <= recorded["merge_final"].keys()

    def test_empty_targets_value_rejected_before_the_entry_point(self, tmp_path) -> None:
        """An empty --targets value fails the command before any entry point runs.

        Bug condition: ``--targets ''`` parses to an empty list that rides
        the plan as "no bar" — a user giving the flag must mean it; targets
        are the search's acceptance bar and an empty value is not one.
        """
        rc, recorded = self._run("video", tmp_path, extra_args=["--targets", ""])

        assert rc == 1
        assert recorded == {}

    def test_targets_naming_a_pair_twice_rejected_before_the_entry_point(self, tmp_path) -> None:
        """``--targets`` with two bars on one metric-statistic pair fails the
        command before any entry point runs.

        Bug guarded: the set loaded, and the second bar shadowed the first —
        a hard target sharing its pair with a soft one passed below its bar.
        """
        rc, recorded = self._run(
            "video", tmp_path, extra_args=["--targets", "vmaf-min:95,vmaf-min:~92.7"],
        )

        assert rc == 1
        assert recorded == {}

    def test_audio_passes_no_plan_or_crop(self, tmp_path) -> None:
        rc, recorded = self._run("audio", tmp_path)

        assert rc == 0
        assert "plan" not in recorded["process_audio"] and "crop_params" not in recorded["process_audio"]

    def test_failure_returns_nonzero(self, tmp_path) -> None:
        rc, _ = self._run("video", tmp_path, run_success=False)
        assert rc == 1


class TestExtractParserShape:
    def test_basic_defaults(self, tmp_path) -> None:
        args = _extract_parser().parse_args(["extract", str(tmp_path / "src.mkv")])
        assert args.execute is False
        assert args.force is False
        assert args.no_metrics is False
        assert args.include is None and args.exclude is None

    def test_no_cleanup_crop_or_plan_arguments(self, tmp_path) -> None:
        """Req 9.5: materialized files are the product — no `--cleanup`;
        no probe is reached — no crop; no plan — no quality args."""
        args = _extract_parser().parse_args(["extract", str(tmp_path / "src.mkv")])
        for absent in ("cleanup", "crop", "targets", "strategies", "quality", "min_scene_length"):
            assert not hasattr(args, absent), absent

    def test_cleanup_flag_rejected(self, tmp_path) -> None:
        with pytest.raises(SystemExit):
            _extract_parser().parse_args(["extract", str(tmp_path / "src.mkv"), "--cleanup"])


class TestExtractHandler:
    def _run(self, tmp_path, *, run_success: bool = True):
        source = tmp_path / "src.mkv"
        source.write_bytes(b"\x00" * 16)
        args = _extract_parser().parse_args(
            ["extract", str(source), "-y", "--exclude", "video-", "--work-dir", str(tmp_path / "work")],
        )
        captured: dict = {}

        def fake_extract_streams(**kwargs: object) -> MagicMock:
            captured.update(kwargs)
            return MagicMock(success=run_success, error=None if run_success else "boom")

        with (
            patch.object(cli, "load_app_config", return_value=_DEFAULT_CONFIG),
            patch.object(cli, "extract_streams", side_effect=fake_extract_streams),
        ):
            rc = cli._cmd_extract(args)
        return rc, captured

    def test_calls_materialize_run_without_cleanup_or_plan(self, tmp_path) -> None:
        rc, captured = self._run(tmp_path)

        assert rc == 0
        assert captured["materialize"] is True
        assert captured["dry_run"] is False
        assert captured["config"].extraction.exclude == "video-"
        assert "cleanup" not in captured
        assert "crop_params" not in captured
        assert "plan" not in captured

    def test_failure_returns_nonzero(self, tmp_path) -> None:
        rc, _ = self._run(tmp_path, run_success=False)
        assert rc == 1
