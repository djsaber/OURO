"""Machine-readable output shared by OURO commands."""

import json


def print_json(value: object, *, indent: int | None = None) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=indent))
