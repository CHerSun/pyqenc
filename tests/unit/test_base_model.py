"""What every pyqenc model guarantees about the data it holds.

Guarded: validation runs on every path that puts data into a model —
construction, assignment and ``copy.replace()`` — and a field the model
does not declare is rejected instead of ignored. A fingerprint is taken
from ``identity_dump_json()``, which leaves out the fields marked
``FingerprintExcluded``.
"""

import copy
import importlib
import json
import pkgutil
import re
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

import pyqenc
from pyqenc.app_config import load_app_config
from pyqenc.base_model import FingerprintExcluded, Model
from pyqenc.models import Strategy
from pyqenc.stream_model import AudioStreamInfo, File, VideoStream, VideoStreamInfo
from pyqenc.utils.yaml_utils import load_model, save_model, write_yaml_atomic

# The bundled config: its validators, ranges and presets are the real ones.
_CONFIG = load_app_config(default_only=True)
"""A config of the bundled defaults — its sections are what the CLI overrides assign to."""
_CODEC = next(iter(_CONFIG.codecs.values()))
"""A codec of the bundled config."""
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
    """Assignment is the CLI overrides' path — they assign to config sections directly."""

    def test_happy_path_valid_assignment(self) -> None:
        """A valid value assigned to a field is stored."""
        config = copy.deepcopy(_CONFIG)
        sampling = _CONFIG.measurement.sampling + 1

        config.measurement.sampling = sampling

        assert config.measurement.sampling == sampling

    def test_error_handling_assignment_breaking_a_constraint(self) -> None:
        """Bug guarded: on most models an assignment stored anything — the CLI
        overrides assign to config models directly. A value outside the
        field's constraint is refused and not stored."""
        config = copy.deepcopy(_CONFIG)

        with pytest.raises(ValidationError):
            config.measurement.sampling = 0

        assert config.measurement.sampling == _CONFIG.measurement.sampling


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
# Identity dump
# ---------------------------------------------------------------------------

class _Part(Model):
    """A held model whose ``tag`` does not make its product different."""

    tag:  Annotated[str, FingerprintExcluded]
    size: int


class _Whole(Model):
    """A model holding models: directly, optionally, and inside a list."""

    part:  _Part
    spare: _Part | None
    items: list[_Part]
    tag:   Annotated[str, FingerprintExcluded]


def _whole(*, part_tag: str = "x", spare_tag: str | None = "y", size: int = 1, tag: str = "w") -> _Whole:
    return _Whole(
        part=_Part(tag=part_tag, size=size),
        spare=None if spare_tag is None else _Part(tag=spare_tag, size=2),
        items=[_Part(tag="z", size=3)],
        tag=tag,
    )


def _bundled_strategy() -> Strategy:
    """The first strategy of the bundled config's default plan."""
    config = load_app_config(default_only=True)
    return config.build_encoding_plan(optimize=True, measure=True).strategies[0]


class TestIdentityDump:
    def test_happy_path_marked_fields_are_left_out(self) -> None:
        """The identity dump keeps what makes the product different: a marked field
        is gone — on the model itself and on a model it holds — and everything
        else stays. A model inside a list is not opened and takes part whole."""
        dump = json.loads(_whole().identity_dump_json())

        assert dump == {
            "part": {"size": 1},
            "spare": {"size": 2},
            "items": [{"tag": "z", "size": 3}],
        }

    def test_happy_path_strategy_fingerprint_follows_the_encoder_only(self) -> None:
        """Bug guarded: the fields a strategy fingerprint ignores were named as
        string paths inside ``Strategy``, so a renamed codec field silently joined
        the identity. The marks on the codec's own fields decide: steering the
        search leaves the fingerprint as it was, changing what reaches the
        encoder changes it."""
        strategy = _bundled_strategy()
        codec = strategy.codec

        steered = copy.replace(
            strategy,
            codec=copy.replace(
                codec,
                quality_range=(codec.quality_better, codec.quality_better),
                default_quality=codec.quality_better,
            ),
        )
        retuned = copy.replace(
            strategy,
            codec=copy.replace(codec, encoder_args=(*codec.encoder_args, "-tune", "film")),
        )

        assert steered.fingerprint == strategy.fingerprint
        assert retuned.fingerprint != strategy.fingerprint

    @given(part_tag=st.text(), spare_tag=st.text(), tag=st.text())
    def test_properties_marked_values_never_change_the_dump(
        self, part_tag: str, spare_tag: str, tag: str
    ) -> None:
        """Whatever a marked field holds — here, in a held model, in an optional one
        — the identity dump is one and the same text."""
        baseline = _whole().identity_dump_json()

        assert _whole(part_tag=part_tag, spare_tag=spare_tag, tag=tag).identity_dump_json() == baseline

    @given(first=st.integers(), second=st.integers())
    def test_properties_unmarked_values_decide_the_dump(self, first: int, second: int) -> None:
        """Two models' identity dumps are equal exactly when their unmarked field
        is: nothing else in the model can mask a real product difference."""
        same_size = first == second

        assert (_whole(size=first).identity_dump_json() == _whole(size=second).identity_dump_json()) is same_size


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
