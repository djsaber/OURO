import base64
import json
import os
import re
import tomllib
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from shutil import copytree, ignore_patterns, rmtree
from tempfile import NamedTemporaryFile, mkdtemp
from typing import Any, TypedDict, cast

from ouro.kernel.errors import ConfigError, ConflictError, MissingRecordError, PersistenceError
from ouro.kernel.values import ConfigurationIssue, JsonObject, new_id

from .schema import ConfigurationSchema
from .sources import copy_configuration_values


def validate_owner(owner: str) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*", owner):
        raise ValueError("Invalid plugin_id")


def check_package(path: Path) -> JsonObject:
    entry = path / "plugin.py"
    if not entry.is_file():
        raise ValueError("package requires plugin.py")
    try:
        compile(entry.read_bytes(), str(entry), "exec")
    except SyntaxError as exc:
        raise ValueError(f"Invalid plugin.py at line {exc.lineno}: {exc.msg}") from exc
    if (schema := path / "configuration.schema.json").is_file():
        ConfigurationSchema(json.loads(schema.read_text("utf-8")))
    metadata = PluginStore.metadata(path)
    if (icon := metadata.get("icon")) is not None and not _icon_path(path, icon).is_file():
        raise ValueError("package icon must name a packaged file")
    return {"valid": True}


def _icon_path(root: Path, value: str) -> Path:
    if not isinstance(value, str) or not value.startswith("./"):
        raise ValueError("package icon requires a package-relative path starting with ./")
    path = (root / value).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("package icon is outside the package")
    return path


def _icon_url(root: Path, icon: str | None) -> str | None:
    if icon is None:
        return None
    try:
        with _icon_path(root, icon).open("rb") as source:
            content = source.read(512 * 1024 + 1)
    except (OSError, ValueError):
        return None
    if len(content) > 512 * 1024 or not content.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    return "data:image/png;base64," + base64.b64encode(content).decode("ascii")


class PluginStateFormatError(PersistenceError):
    """The installed package index cannot be decoded."""


class PackageSettings(TypedDict):
    directory: str | None
    credentials: JsonObject
    revision: str
    enabled: bool
    config: JsonObject


@dataclass(frozen=True, slots=True)
class Package:
    owner_id: str
    path: Path
    enabled: bool
    config: JsonObject
    revision: str = field(default_factory=new_id)
    credentials: JsonObject = field(default_factory=dict, repr=False)


class PluginStore:
    def __init__(
        self,
        home: Path,
        builtins: dict[str, Path],
        data_lock: Callable[[Path], AbstractContextManager],
        restrict_file: Callable[[Path], None],
    ) -> None:
        self.restrict_file = restrict_file
        self.data_lock = data_lock
        self.root = home / "extensions"
        self.packages = self.root / "packages"
        self.packages.mkdir(parents=True, exist_ok=True)
        self.builtins = builtins
        self.index = self.root / "settings.json"

    def _settings(self) -> dict[str, PackageSettings]:
        try:
            raw = json.loads(self.index.read_text("utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise PluginStateFormatError("Invalid extension settings") from exc
        if not isinstance(raw, dict) or not all(
            isinstance(row, dict)
            and isinstance(row.get("enabled"), bool)
            and isinstance(row.get("config"), dict)
            and isinstance(row.get("credentials"), dict)
            and isinstance(row.get("revision"), str)
            and (
                row.get("directory") is None
                or (
                    isinstance(row["directory"], str)
                    and re.fullmatch(r"[a-z0-9][a-z0-9._-]*", row["directory"])
                )
            )
            for row in raw.values()
        ):
            raise PluginStateFormatError("Invalid extension settings")
        return raw

    def recover_settings(self) -> tuple[JsonObject, ...]:
        try:
            self._settings()
        except PluginStateFormatError:
            backup = self.root / f"settings.invalid-{new_id()}.json"
            self.index.rename(backup)
            return (
                {
                    "code": "plugin_state_reset",
                    "component": "plugins",
                    "severity": "warning",
                    "recoverable": True,
                    "message": "Plugin state was unreadable and has been quarantined.",
                    "suggested_action": f"Inspect {backup} and restore the intended settings.",
                },
            )
        return ()

    def list(self) -> tuple[Package, ...]:
        settings = self._settings()
        paths = self.builtins | {
            owner: self.packages / row["directory"]
            for owner, row in settings.items()
            if row["directory"] and owner not in self.builtins
        }
        return tuple(
            Package(owner, path, row["enabled"], row["config"], row["revision"], row["credentials"])
            if (row := settings.get(owner))
            else Package(owner, path, True, {}, revision="builtin")
            for owner, path in sorted(paths.items())
        )

    def describe(self, package: Package) -> JsonObject:
        owner = package.owner_id
        metadata = self.metadata(package.path)
        return {
            "name": owner,
            "plugin_id": owner,
            "display_name": metadata.get("display_name") or owner,
            "version": metadata.get("version", ""),
            "icon": _icon_url(package.path, metadata.get("icon")),
            "description": metadata.get("description", ""),
            "authors": [a["name"] for a in metadata.get("authors", ()) if a.get("name")],
            "builtin": owner in self.builtins,
            "enabled": package.enabled,
            "status": "enabled" if package.enabled else "disabled",
            "configuration_supported": self.schema(package) is not None
            or owner not in self.builtins,
            "contributions": {},
        }

    def get(self, owner: str) -> Package:
        for package in self.list():
            if package.owner_id == owner:
                return package
        raise MissingRecordError(owner)

    def private_directory(self, owner: str) -> Path:
        validate_owner(owner)
        path = self.root / "data" / owner
        if path.resolve() != self.root.parent.resolve() / "extensions" / "data" / owner:
            raise ValueError("plugin data must belong to the installation")
        return path

    def prepare(self, path: Path, owner: str) -> Path:
        validate_owner(owner)
        if owner in self.builtins:
            raise ValueError("invalid or reserved package name")
        if self.packages.resolve().is_relative_to(path.resolve()):
            raise ValueError("the package source contains the installation directory")
        target = Path(mkdtemp(prefix=owner + ".", dir=self.packages))
        try:
            for directory, folders, files in path.walk():
                folders[:] = [n for n in folders if n not in {".git", "__pycache__"}]
                for name in (*folders, *files):
                    child = directory / name
                    if child.is_symlink() or child.is_junction():
                        raise ValueError(f"Package entry is a link: {child.relative_to(path)}")
            copytree(
                path,
                target,
                dirs_exist_ok=True,
                ignore=ignore_patterns("__pycache__", ".git", "*.pyc"),
            )
            check_package(target)
        except BaseException:
            self.discard(target)
            raise
        return target

    def discard(self, path: Path) -> None:
        if path.resolve().parent != self.packages.resolve():
            raise ValueError("package directory is outside the installation store")
        rmtree(path)

    def install(self, path: Path, owner: str) -> Package:
        if any(p.owner_id == owner for p in self.list()):
            raise ConflictError(f"Plugin already installed: {owner}")
        package = Package(owner, self.prepare(path, owner), False, {})
        try:
            values, _ = self.validate(package, {}, {})
            package = replace(package, config=values)
            self.save(package)
        except BaseException:
            self.discard(package.path)
            raise
        return package

    @staticmethod
    def metadata(path: Path) -> dict:
        project = path / "pyproject.toml"
        if not project.is_file():
            return {}
        with project.open("rb") as source:
            metadata = tomllib.load(source)
        project_info = metadata.get("project", {})
        authors = project_info.get("authors", [])
        if not isinstance(authors, list) or any(
            not isinstance(author, dict) or
            ("name" in author and not (isinstance(author["name"], str) and author["name"].strip()))
            for author in authors
        ):
            raise ValueError("project.authors requires author tables with nonblank names")
        options = metadata.get("tool", {}).get("ouro", {})
        return project_info | {
            "display_name": options.get("display-name") or project_info.get("name"),
            "icon": options.get("icon"),
        }

    def schema(self, package: Package) -> JsonObject | None:
        path = package.path / "configuration.schema.json"
        return json.loads(path.read_text("utf-8")) if path.is_file() else None

    def configuration(self, owner: str) -> JsonObject:
        package = self.get(owner)
        _, issues = self.validate(package, package.config, package.credentials)
        return {
            "issues": [asdict(issue) for issue in issues],
            "name": owner,
            "revision": package.revision,
            "values": package.config,
            "credential_refs": package.credentials,
            "enabled": package.enabled,
            "schema": self.schema(package),
        }

    def preview(
        self, owner: str, config: JsonObject, credentials: JsonObject, revision: str | None = None
    ) -> JsonObject:
        current = self.get(owner)
        values, issues = self.validate(current, config, credentials)
        if revision is not None and revision != current.revision:
            issues = (
                ConfigurationIssue(
                    "/revision", "configuration_conflict", "Settings changed while editing."
                ),
            )
        return {
            "valid": not issues,
            "issues": [asdict(i) for i in issues],
            "values": values,
            "changed": values != current.config or credentials != current.credentials,
            "enabled": current.enabled,
        }

    def configured(self, package: Package, config: JsonObject) -> Package:
        values, issues = self.validate(package, config, package.credentials)
        if issues:
            issue = issues[0]
            raise ConfigError(f"{issue.path}: {issue.message}")
        return replace(package, config=values)

    def validate(
        self, package: Package, config: JsonObject, credentials: JsonObject
    ) -> tuple[JsonObject, tuple[ConfigurationIssue, ...]]:
        document = self.schema(package)
        issues: list[ConfigurationIssue] = []
        if document is None:
            values = cast(JsonObject, copy_configuration_values(config))
        else:
            schema = ConfigurationSchema(document)
            values = cast(JsonObject, schema.normalize(config))
            issues.extend(schema.validate(values))
        slots = self.credential_slots(document)
        for slot, binding in credentials.items():
            if slot not in slots:
                issues.append(
                    ConfigurationIssue(f"/credentials/{slot}", "unknown", "Unknown credential slot")
                )
            elif not (
                isinstance(binding, str)
                and re.fullmatch(r"env:[A-Za-z_][A-Za-z0-9_]*", binding)
                or isinstance(binding, dict)
                and binding.get("type") == "inline"
                and isinstance(binding.get("value"), str)
                and binding["value"]
            ):
                issues.append(
                    ConfigurationIssue(
                        f"/credentials/{slot}", "invalid", "Invalid credential binding"
                    )
                )
        for slot, options in slots.items():
            if options.get("required") and slot not in credentials:
                issues.append(
                    ConfigurationIssue(
                        f"/credentials/{slot}", "required", "A credential binding is required"
                    )
                )
        return values, tuple(issues)

    @staticmethod
    def credential_slots(schema: JsonObject | None) -> dict[str, dict[str, Any]]:
        return cast(dict[str, dict[str, Any]], (schema or {}).get("x-ouro-credentials", {}))

    def save(self, package: Package) -> None:
        settings = self._settings()
        settings[package.owner_id] = {
            "credentials": package.credentials,
            "directory": None if package.owner_id in self.builtins else package.path.name,
            "enabled": package.enabled,
            "config": package.config,
            "revision": package.revision,
        }
        self._write(settings)

    def remove(self, package: Package) -> None:
        if package.owner_id in self.builtins:
            raise ValueError("Built-in plugins cannot be removed")
        settings = self._settings()
        del settings[package.owner_id]
        self._write(settings)

    def _write(self, settings: dict[str, PackageSettings]) -> None:
        with NamedTemporaryFile("w", encoding="utf-8", dir=self.root, delete=False) as output:
            temporary = Path(output.name)
            try:
                self.restrict_file(temporary)
                json.dump(settings, output)
            except BaseException:
                output.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, self.index)
        finally:
            temporary.unlink(missing_ok=True)
