from __future__ import annotations

import os
from pathlib import Path

from pydantic import ConfigDict, ValidationError

from ouro.config.file import JsonConfigFile
from ouro.config.skills import SkillConfigManager
from ouro.core.base import OuroModel
from ouro.core.errors import SkillManagementError
from ouro.skills.loader import SkillLoader
from ouro.skills.models import select_skill
from ouro.skills.parser import SkillDocumentParser
from ouro.skills.storage import is_package_link, publish_packages, skill_workspace
from ouro.transfer.archive import (
    MAX_ARCHIVE_BYTES,
    MAX_ARCHIVE_FILES,
    ArchiveManifest,
    DataArchive,
    DataTransferError,
    portable_path,
)

_SKIP_DIRECTORIES = {".git", ".hg", ".svn", "__pycache__", ".venv", "node_modules"}


class SkillArchiveData(OuroModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    names: tuple[str, ...]
    executable_files: tuple[str, ...] = ()


def export_skills(home: Path, identities: tuple[str, ...]) -> DataArchive:
    with JsonConfigFile(home).mutation():
        return _export_skills(home, identities)


def _export_skills(home: Path, identities: tuple[str, ...]) -> DataArchive:
    root = home / "skills"
    if is_package_link(root):
        raise DataTransferError("native skill root cannot be a symbolic link or junction")
    catalog = SkillLoader(root).load_catalog()
    if any(
        item.level == "error" or item.code in {"scan_failed", "scan_limit_reached"}
        for item in catalog.diagnostics
    ):
        raise DataTransferError("fix invalid or incomplete native skill discovery before exporting")
    selected = catalog.skills
    if identities:
        packages = {}
        for selector in identities:
            try:
                match = select_skill(catalog.skills, selector)
            except SkillManagementError as exc:
                raise DataTransferError(str(exc)) from exc
            if match is None:
                raise DataTransferError(f"native skill not found: {selector}")
            packages[match.location] = match
        selected = list(packages.values())
    directories = [Path(skill.location).parent for skill in selected]
    folder_names = tuple(directory.name for directory in directories)
    if len({name.casefold() for name in folder_names}) != len(folder_names):
        raise DataTransferError("multiple packages target the same archive directory")
    files: dict[str, bytes] = {}
    executables: list[str] = []
    size = 0
    for directory in directories:
        if not directory.resolve().is_relative_to(root.resolve()):
            raise DataTransferError("skill source escapes the native skills directory")
        for current, dirs, names in os.walk(directory, followlinks=False):
            parent = Path(current)
            if is_package_link(parent) or any(
                is_package_link(parent / name) for name in [*dirs, *names]
            ):
                raise DataTransferError("skill export does not follow symbolic links")
            dirs[:] = [name for name in dirs if name not in _SKIP_DIRECTORIES]
            for name in sorted(names):
                path = parent / name
                archive_path = f"skills/{directory.name}/{path.relative_to(directory).as_posix()}"
                portable_path(archive_path)
                size += path.stat().st_size
                if len(files) + 2 > MAX_ARCHIVE_FILES or size > MAX_ARCHIVE_BYTES:
                    raise DataTransferError("skills exceed the archive limits")
                files[archive_path] = path.read_bytes()
                if path.stat().st_mode & 0o111:
                    executables.append(archive_path)
    data = SkillArchiveData(names=folder_names, executable_files=tuple(executables))
    return DataArchive(ArchiveManifest(kind="skills", data=data.model_dump(mode="json")), files)


def import_skills(home: Path, archive: DataArchive, *, replace: bool) -> int:
    try:
        data = SkillArchiveData.model_validate(archive.manifest.data)
    except ValidationError as exc:
        raise DataTransferError("invalid skill archive manifest") from exc
    names = data.names
    if len({name.casefold() for name in names}) != len(names) or not set(
        data.executable_files
    ).issubset(archive.files):
        raise DataTransferError("invalid skill archive manifest")
    for name in names:
        if len(portable_path(name).parts) != 1:
            raise DataTransferError("invalid skill name")
    root = home / "skills"
    if is_package_link(root):
        raise DataTransferError("native skill root cannot be a symbolic link or junction")
    with skill_workspace(root, rollback_error=DataTransferError) as staging:
        for name, content in archive.files.items():
            parts = portable_path(name).parts
            if len(parts) < 3 or parts[0] != "skills" or parts[1] not in names:
                raise DataTransferError("skill archive contains undeclared files")
            target = staging.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            if name in data.executable_files:
                target.chmod(target.stat().st_mode | 0o111)
        for name in names:
            parsed = SkillDocumentParser().parse(staging / "skills" / name / "SKILL.md")
            if parsed.skill is None:
                raise DataTransferError(f"invalid skill document: {name}")
        with JsonConfigFile(home).mutation():
            policy = SkillConfigManager(home)
            policy.snapshot()
            for name in names:
                target = root / name
                if is_package_link(target) or (target.exists() and not target.is_dir()):
                    raise DataTransferError(f"unsafe skill destination: {name}")
                if target.exists() and not replace:
                    raise DataTransferError(f"skill exists: {name}; use --replace")
            with publish_packages(
                staging, ((root / name, staging / "skills" / name) for name in names)
            ):
                policy.forget_installs(tuple(str(root / name) for name in names))
    return len(names)
