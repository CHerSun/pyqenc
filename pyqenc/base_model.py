"""The base every pyqenc model derives from.

This module imports nothing from pyqenc, so any module that defines a model
can import the base without an import cycle.
"""

from typing import Self

from pydantic import BaseModel, ConfigDict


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
