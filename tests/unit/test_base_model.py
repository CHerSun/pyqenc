"""What every pyqenc model guarantees about the data it holds.

Guarded: validation runs on every path that puts data into a model —
construction, assignment and ``copy.replace()`` — and a field the model
does not declare is rejected instead of ignored.
"""

import copy
import importlib
import pkgutil
import re
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

import pyqenc
from pyqenc.app_config import load_app_config
from pyqenc.base_model import Model
from pyqenc.stream_model import AudioStreamInfo, File, VideoStream, VideoStreamInfo
from pyqenc.utils.yaml_utils import load_model, save_model, write_yaml_atomic

# A codec of the bundled config: its validators, range and presets are the real ones.
_CODEC = next(iter(load_app_config(default_only=True).codecs.values()))
_QUALITY_RANGE = sorted(_CODEC.quality_range)

_MODEL_COPY_UPDATE: re.Pattern[str] = re.compile(r"\.model_copy\(\s*update\s*=")
"""Regex that matches the unvalidated ``model_copy(update=...)`` call."""


def _video_stream() -> VideoStream:
    return VideoStream(
        file=File(path=Path("source.mkv")),
        info=VideoStreamInfo(track_id=0, codec_name="hevc"),
    )


def _model_classes() -> list[type[BaseModel]]:
    """Every model class defined inside the ``pyqenc`` package."""
    classes: list[type[BaseModel]] = []
    for module_info in pkgutil.walk_packages(pyqenc.__path__, "pyqenc."):
        for attr in vars(importlib.import_module(module_info.name)).values():
            if (
                isinstance(attr, type)
                and issubclass(attr, BaseModel)
                and attr.__module__ == module_info.name
            ):
                classes.append(attr)
    return classes


# ---------------------------------------------------------------------------
# copy.replace()
# ---------------------------------------------------------------------------

class TestReplaceHappyPath:
    def test_happy_path_replace_changes_the_named_fields(self) -> None:
        """``copy.replace()`` returns an instance of the same class with the named
        fields changed; the source keeps its values."""
        quality = _CODEC.default_quality + _CODEC.quality_granularity

        replaced = copy.replace(_CODEC, default_quality=quality)

        assert type(replaced) is type(_CODEC)
        assert replaced.default_quality == quality
        assert _CODEC.default_quality != quality

    def test_happy_path_replace_reaches_a_nested_model(self) -> None:
        """A nested frozen model is replaced through its parent: the parent holds a
        new nested instance, and neither source is written to."""
        source = _video_stream()

        moved = copy.replace(source, info=copy.replace(source.info, extracted_path=Path("out.mkv")))

        assert isinstance(moved, VideoStream)
        assert moved.info.extracted_path == Path("out.mkv")
        assert moved.info is not source.info
        assert source.info.extracted_path is None


class TestReplaceProperties:
    @given(quality=st.decimals(min_value=_QUALITY_RANGE[0], max_value=_QUALITY_RANGE[1]))
    def test_properties_in_range_quality_survives_replace(self, quality: Decimal) -> None:
        """For every quality inside the codec's range, ``replace()`` stores it as the
        new ``default_quality`` and leaves the source as it was."""
        source_quality = _CODEC.default_quality

        replaced = copy.replace(_CODEC, default_quality=quality)

        assert replaced.default_quality == quality
        assert _CODEC.default_quality == source_quality

    @given(preset=st.text(max_size=16))
    def test_properties_replace_never_stores_a_rejected_value(self, preset: str) -> None:
        """Bug guarded: an override stored any value, validators notwithstanding.
        Whatever text is offered as ``default_preset``, ``replace()`` either raises
        ``ValidationError`` or returns a model whose preset is one the codec lists."""
        try:
            replaced = copy.replace(_CODEC, default_preset=preset)
        except ValidationError:
            return
        assert replaced.default_preset in replaced.presets


class TestReplaceRejects:
    def test_error_handling_validator_breaking_value(self) -> None:
        """A value the codec's own validator rejects is refused by ``replace()`` and
        leaves the source untouched."""
        with pytest.raises(ValidationError):
            copy.replace(_CODEC, default_preset="no-such-preset")
        assert _CODEC.default_preset in _CODEC.presets

    def test_error_handling_misspelled_field(self) -> None:
        """Bug guarded: a misspelled field name was dropped without a word, and the
        override silently did nothing. It is an error now."""
        source_range = _CODEC.quality_range

        with pytest.raises(ValidationError):
            copy.replace(_CODEC, quality_ragne=_CODEC.quality_range)  # ty: ignore[unknown-argument] — rejection is the test's subject
        assert _CODEC.quality_range == source_range

    def test_error_handling_wrong_nested_model(self) -> None:
        """A nested value of another model type than the field declares is refused."""
        with pytest.raises(ValidationError):
            copy.replace(_video_stream(), info=AudioStreamInfo(track_id=2))  # ty: ignore[invalid-argument-type] — rejection is the test's subject


# ---------------------------------------------------------------------------
# Assignment and construction
# ---------------------------------------------------------------------------

class TestAssignmentIsValidated:
    def test_happy_path_valid_assignment(self) -> None:
        """A valid value assigned to a field is stored."""
        codec = copy.deepcopy(_CODEC)
        quality = _CODEC.default_quality + _CODEC.quality_granularity

        codec.default_quality = quality

        assert codec.default_quality == quality

    def test_error_handling_assignment_breaking_a_validator(self) -> None:
        """Bug guarded: on most models an assignment stored anything — the CLI
        overrides assign to config models directly. A validator-breaking value is
        refused."""
        codec = copy.deepcopy(_CODEC)

        with pytest.raises(ValidationError):
            codec.default_preset = "no-such-preset"


class TestUnknownFieldIsRejected:
    def test_error_handling_unknown_keyword_at_construction(self) -> None:
        """Bug guarded: a misspelled field in a constructor call was ignored and the
        model came up with its default instead of the intended value."""
        with pytest.raises(ValidationError):
            File(path=Path("source.mkv"), patth=Path("other.mkv"))  # ty: ignore[unknown-argument] — rejection is the test's subject

    def test_error_handling_unknown_key_in_a_persisted_model(self, tmp_path: Path) -> None:
        """Bug guarded: an unknown key in a saved model was dropped on load, so a
        file from another format loaded with part of its content unverified. Such
        a file is treated as unreadable."""
        path = tmp_path / "file.yaml"
        saved = File(path=Path("source.mkv"))
        save_model(path, saved)
        assert load_model(path, File) == saved

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["unexpected"] = 1
        write_yaml_atomic(path, data)

        assert load_model(path, File) is None


# ---------------------------------------------------------------------------
# Package-wide invariants
# ---------------------------------------------------------------------------

class TestEveryModelCarriesTheRules:
    def test_no_model_is_defined_outside_the_base(self) -> None:
        """Bug guarded: a model defined on pydantic's ``BaseModel`` directly accepts
        unknown fields, stores unvalidated assignments and copies without
        validating — and nothing reports it. Every model derives from ``Model``."""
        offenders = [
            f"{cls.__module__}.{cls.__name__}"
            for cls in _model_classes()
            if not issubclass(cls, Model)
        ]

        assert offenders == [], f"models outside the validated base: {offenders}"

    def test_no_unvalidated_model_copy_update_in_production_code(self) -> None:
        """Bug guarded: ``model_copy(update=...)`` stores values without validating
        and names the fields with string literals the type checker cannot
        verify — a rename left the override silently doing nothing."""
        package_root = Path(pyqenc.__file__).parent

        offenders = [
            path.relative_to(package_root.parent).as_posix()
            for path in sorted(package_root.rglob("*.py"))
            if _MODEL_COPY_UPDATE.search(path.read_text(encoding="utf-8"))
        ]

        assert offenders == [], f"model_copy(update=...) used in: {offenders}"
