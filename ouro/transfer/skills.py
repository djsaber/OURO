from __future__ import annotations

import os
import shutil
from collections.abc import Collection, Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ConfigDict, ValidationError

from ouro.config.file import JsonConfigFile
from ouro.serialization import OuroModel
from ouro.skills.loader import IGNORED_SKILL_DIRECTORIES
from ouro.skills.models import SkillMetadata, skill_document_path
from ouro.skills.parser import read_skill_metadata, read_skill_name
from ouro.transfer.archive import (
    MAX_ARCHIVE_BYTES,
    MAX_ARCHIVE_FILES,
    ArchiveManifest,
    DataArchive,
    DataTransferError,
    portable_path,
)

_PREFIX = ".ouro-skill-"
_OWNER = ".ouro-skill-transaction"


def is_package_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def is_package_target(path: Path) -> bool:
    """A package can be published at an absent path or an existing plain directory."""
    return not is_package_link(path) and (not path.exists() or path.is_dir())


def is_skill_workspace(path: Path) -> bool:
    return (
        path.name.startswith(_PREFIX)
        and (path / _OWNER).is_file()
        and not (path / "SKILL.md").is_file()
    )


@contextmanager
def skill_workspace(root: Path) -> Generator[Path]:
    root.mkdir(parents=True, exist_ok=True)
    temporary = TemporaryDirectory(prefix=_PREFIX, dir=root, delete=False)
    container = Path(temporary.name)
    work = container / "packages"
    retain = False
    try:
        (container / _OWNER).touch()
        work.mkdir()
        yield work
    except BaseException as exc:
        backups = work / "backups"
        retain = backups.is_dir() and any(backups.iterdir())
        if retain:
            raise DataTransferError(
                f"skill rollback failed; original backups retained at {work}"
            ) from exc
        raise
    finally:
        if not retain:
            if work.is_dir():
                shutil.rmtree(work)
            temporary.cleanup()


def publish_packages(work: Path, replacements: Iterable[tuple[Path, Path]]) -> None:
    """Publish a batch of staged directories, restoring originals if a rename fails."""
    backups: list[tuple[Path, Path]] = []
    placed: list[tuple[Path, Path]] = []
    try:
        for target, staged in replacements:
            if target.exists():
                backup = work / "backups" / target.name
                backup.parent.mkdir(exist_ok=True)
                target.rename(backup)
                backups.append((target, backup))
            staged.rename(target)
            placed.append((target, staged))
    except BaseException:
        for target, staged in reversed(placed):
            target.rename(staged)
        for target, backup in reversed(backups):
            backup.rename(target)
        raise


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

    if not root.is_dir() or is_skill_workspace(root):
        return []
    if (root / "SKILL.md").is_file():
        return [root / "SKILL.md"]
    # Existing archives also cover nested packages and stop at each package boundary.
    documents = []
    pending = [(root, 0)]
    scanned = 0
    while pending:
        directory, depth = pending.pop()
        scanned += 1
        if scanned > 2000:
            raise DataTransferError(f"{root}: stopped after scanning 2000 directories")
        for child in sorted(directory.iterdir()):
            if (
                not child.info.is_dir()
                or child.name in IGNORED_SKILL_DIRECTORIES
                or not include(child)
                or is_skill_workspace(child)
            ):
                continue
            document = child / "SKILL.md"
            if document.is_file():
                documents.append(document)
            elif depth < 6:
                pending.append((child, depth + 1))
    return sorted(documents)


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
            matches = [entry for entry in catalog if entry.name == name]
            if len(matches) > 1:
                locations = ", ".join(entry.location for entry in matches)
                raise DataTransferError(f"ambiguous skill {name!r}; choose a SKILL.md: {locations}")
            if not matches:
                raise DataTransferError(f"native skill not found: {name}")
            paths[name] = Path(matches[0].location)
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
    return DataArchive(
        ArchiveManifest(
            format="ouro-data", version=1, kind="skills", data=data.model_dump(mode="json")
        ),
        files,
    )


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
    with skill_workspace(root) as staging:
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
            for name in names:
                target = root / name
                if not is_package_target(target):
                    raise DataTransferError(f"unsafe skill destination: {name}")
                if target.exists() and not replace:
                    raise DataTransferError(f"skill exists: {name}; use --replace")
            publish_packages(staging, ((root / name, staging / "skills" / name) for name in names))
    return len(names)
