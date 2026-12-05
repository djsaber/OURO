"""Local package publication on the installation root's filesystem."""

import shutil
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from ouro.core.errors import SkillManagementError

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
def skill_workspace(
    root: Path, *, rollback_error: type[Exception] = SkillManagementError
) -> Generator[Path]:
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
            raise rollback_error(
                f"skill rollback failed; original backups retained at {work}"
            ) from exc
        raise
    finally:
        if not retain:
            if work.is_dir():
                shutil.rmtree(work)
            temporary.cleanup()


@contextmanager
def publish_packages(
    work: Path, replacements: Iterable[tuple[Path, Path | None]]
) -> Generator[None]:
    """Publish staged directories, keeping originals until the caller saves provenance."""
    backups: list[tuple[Path, Path]] = []
    placed: list[tuple[Path, Path]] = []
    try:
        for target, staged in replacements:
            if target.exists():
                backup = work / "backups" / target.name
                backup.parent.mkdir(exist_ok=True)
                target.rename(backup)
                backups.append((target, backup))
            if staged is not None:
                staged.rename(target)
                placed.append((target, staged))
        yield
    except BaseException:
        for target, staged in reversed(placed):
            target.rename(staged)
        for target, backup in reversed(backups):
            backup.rename(target)
        raise
