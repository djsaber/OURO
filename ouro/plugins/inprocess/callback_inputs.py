"""Project host callback inputs onto their public SDK dataclasses."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from functools import cache
from typing import cast


@cache
def _sdk_fields(record_type: type) -> tuple[str, ...]:
    if not is_dataclass(record_type):
        raise TypeError("SDK callback values must be dataclasses")
    return tuple(
        item.name for item in fields(record_type) if item.init and item.name != "session_state"
    )


def sdk_value[T](record_type: type[T], source: object, **converted: object) -> T:
    """Copy public SDK inputs. Callback capabilities are bound at invocation."""
    values = {
        name: getattr(source, name)
        for name in _sdk_fields(cast(type, record_type))
        if name not in converted
    }
    return record_type(**values, **converted)
