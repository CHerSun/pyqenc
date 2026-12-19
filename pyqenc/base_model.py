"""The base every pyqenc model derives from.

This module imports nothing from pyqenc, so any module that defines a model
can import the base without an import cycle.
"""

from typing import Self

from pydantic import BaseModel, ConfigDict


class FingerprintExcluded:
    """Annotation marker: the field does not make the model's product different.

    Used as ``Annotated[<type>, FingerprintExcluded]`` on a model field.
    :meth:`Model.identity_dump_json` leaves every marked field out, so a
    fingerprint taken from that dump ignores it.
    """


class Model(BaseModel):
    """Base of every pyqenc model: validated on every path that puts data in.

    Construction, attribute assignment and ``copy.replace()`` all run the
    model's validators, and a field the model does not declare is rejected
    instead of ignored — in constructor keywords and in YAML alike. A typo in
    a field name therefore fails at the first run instead of silently doing
    nothing.

    Models change an instance only through ``copy.replace()``
    (``from copy import replace``); the keyword names are the field names, so
    the type checker verifies them.
    """

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    def __replace__(self, **changes: object) -> Self:
        """Build a new instance from this one's field values with *changes* applied.

        Pydantic's own ``replace()`` copies without validating and silently
        drops a misspelled field; rebuilding through the constructor runs the
        full validation, and a rejected change leaves this instance untouched.

        Args:
            **changes: Values that replace the current ones, by field name.

        Returns:
            A new validated instance of the same class.

        Raises:
            ValidationError: If a change names no field of the model or
                violates a validator.
        """
        return type(self)(**{**self.__dict__, **changes})

    def identity_dump_json(self) -> str:
        """Canonical JSON of the fields that make this model's product different.

        Leaves out every field marked :class:`FingerprintExcluded` — on this
        model and on a model it holds directly. Every other field takes part,
        including one added later, until it is marked. A fingerprint is taken
        from this dump: ``fingerprinter.of_text(model.identity_dump_json())``.

        Returns:
            The JSON text; equal products give equal text.
        """
        return self.model_dump_json(exclude=self._fingerprint_excludes())

    def _fingerprint_excludes(self) -> dict[str, bool | set[str]]:
        """What :meth:`identity_dump_json` leaves out, in pydantic's exclude form.

        The model's own marked fields go whole; a field holding a model loses
        that model's marked fields. A model inside a list or a dict is not
        opened: it takes part whole, marked fields included.

        Returns:
            The ``exclude`` argument of :meth:`identity_dump_json`; empty when
            nothing is marked.
        """
        excludes: dict[str, bool | set[str]] = {
            name: True for name in type(self)._fingerprint_excluded_fields()
        }
        for name, value in self.__dict__.items():
            if isinstance(value, Model) and (marked := type(value)._fingerprint_excluded_fields()):
                excludes[name] = marked
        return excludes

    @classmethod
    def _fingerprint_excluded_fields(cls) -> set[str]:
        """Names of this model's fields that carry :class:`FingerprintExcluded`."""
        return {
            name
            for name, field in cls.model_fields.items()
            if any(mark is FingerprintExcluded for mark in field.metadata)
        }
