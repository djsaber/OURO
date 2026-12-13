"""Read and edit model-backed optional sections of config.json."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import ValidationError

from ouro.config.file import JsonConfigFile
from ouro.kernel.errors import ConfigError
from ouro.serialization import OuroModel


def optional_section[T: OuroModel](name: str, value: object, model: type[T]) -> T:
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{name} config must be an object")
    try:
        return model.model_validate(value)
    except ValidationError as exc:
        raise ConfigError(f"invalid {name} config: {exc}") from exc


def update_options[T: OuroModel](
    file: JsonConfigFile, name: str, model: type[T], **changes: object
) -> T:
    with file.edit() as document:
        current = optional_section(name, document.get(name), model)
        values = current.model_dump()
        values.update({key: value for key, value in changes.items() if value is not None})
        updated = optional_section(name, values, model)
        document[name] = updated.model_dump(mode="json")
    return updated
