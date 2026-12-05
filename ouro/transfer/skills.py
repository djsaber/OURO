from __future__ import annotations

import os
from collections.abc import Collection
from pathlib import Path

from pydantic import ConfigDict, ValidationError

from ouro.config.file import JsonConfigFile
from ouro.config.skills import SkillConfigManager
from ouro.core.base import OuroModel
from ouro.core.errors import SkillManagementError
from ouro.skills.loader import IGNORED_SKILL_DIRECTORIES, SkillLoader
from ouro.skills.models import SkillMetadata, select_skill_by_name, skill_document_path
from ouro.skills.parser import read_skill_metadata, read_skill_name
from ouro.skills.storage import (
    is_package_link,
    is_package_target,
    publish_packages,
    skill_workspace,
)
from ouro.transfer.archive import (
    MAX_ARCHIVE_BYTES,
    MAX_ARCHIVE_FILES,
    ArchiveManifest,
    DataArchive,
    DataTransferError,
    portable_path,
)


class SkillArchiveData(OuroModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    names: tuple[str, ...]
    executable_files: tuple[str, ...] = ()


def export_skills(home: Path, identities: tuple[str, ...]) -> DataArchive:
    with JsonConfigFile(home).mutation():
        return _export_skills(home, identities)


def _native_documents(root: Path, selected: Collection[Path] = ()) -> list[Path]:
    if is_package_link(root):
        raise DataTransferError("native skill root cannot be a symbolic link or junction")
    parents = {parent for path in selected for parent in path.parents}

    def include(directory: Path) -> bool:
        return (not parents or directory in parents) and not is_package_link(directory)

    documents, diagnostics = SkillLoader(root).document_paths(include_directory=include)
    if diagnostics:
        raise DataTransferError("\n".join(f"{item.path}: {item.message}" for item in diagnostics))
    return documents


def skill_export_items(home: Path) -> list[tuple[Path, str]]:
    return [
        (path, read_skill_name(path) or path.parent.name)
        for path in _native_documents(home / "skills")
    ]


def _export_directories(root: Path, identities: tuple[str, ...]) -> list[Path]:
    paths: dict[str, Path] = {}
    names: list[str] = []
    for selector in identities:
        document = skill_document_path(selector)
        if document is None:
            names.append(selector)
        else:
            paths[selector] = Path(os.path.abspath(document))
    documents = _native_documents(root, () if names else paths.values())
    if not identities:
        return [document.parent for document in documents]
    missing = set(paths.values()).difference(documents)
    if missing:
        raise DataTransferError(f"skill not found in the native skills directory: {min(missing)}")
    if names:
        catalog = []
        for path in documents:
            entry = read_skill_metadata(path)
            if isinstance(entry, SkillMetadata):
                catalog.append(entry)
        for name in names:
            try:
                match = select_skill_by_name(catalog, name)
            except SkillManagementError as exc:
                raise DataTransferError(str(exc)) from exc
            if match is None:
                raise DataTransferError(f"native skill not found: {name}")
            paths[name] = Path(match.location)
    return list(dict.fromkeys(paths[selector].parent for selector in identities))


def _export_skills(home: Path, identities: tuple[str, ...]) -> DataArchive:
    root = home / "skills"
    directories = _export_directories(root, identities)
    folder_names = tuple(directory.name for directory in directories)
    if len({name.casefold() for name in folder_names}) != len(folder_names):
        raise DataTransferError("multiple packages target the same archive directory")
    files: dict[str, bytes] = {}
    executables: list[str] = []
    size = 0

    def fail_read(error: OSError) -> None:
        raise error

    for directory in directories:
        if not directory.resolve().is_relative_to(root.resolve()):
            raise DataTransferError("skill source escapes the native skills directory")
        for current, dirs, names in os.walk(directory, onerror=fail_read, followlinks=False):
            parent = Path(current)
            dirs[:] = [name for name in dirs if name not in IGNORED_SKILL_DIRECTORIES]
            if is_package_link(parent) or any(
                is_package_link(parent / name) for name in [*dirs, *names]
            ):
                raise DataTransferError("skill export does not follow symbolic links")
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
            if not (staging / "skills" / name / "SKILL.md").is_file():
                raise DataTransferError(f"missing SKILL.md in archived package: {name}")
        with JsonConfigFile(home).mutation():
            policy = SkillConfigManager(home)
            for name in names:
                target = root / name
                if not is_package_target(target):
                    raise DataTransferError(f"unsafe skill destination: {name}")
                if target.exists() and not replace:
                    raise DataTransferError(f"skill exists: {name}; use --replace")
            with publish_packages(
                staging, ((root / name, staging / "skills" / name) for name in names)
            ):
                policy.forget_installs(tuple(str(root / name) for name in names))
    return len(names)
