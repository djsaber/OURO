"""Local paths, file access and process primitives."""

from .home import is_managed_data_path, resolve_home

__all__ = ["is_managed_data_path", "resolve_home"]
