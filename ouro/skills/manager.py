from __future__ import annotations

import shutil
import subprocess
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit, urlunsplit

from ouro.config.file import JsonConfigFile
from ouro.config.skills import (
    ManagedSkillRecord,
    SkillConfigManager,
    SkillInstallScope,
)
from ouro.core.errors import SkillManagementError
from ouro.skills.context import (
    SkillDirectory,
    discover_skill_catalog,
    native_skill_roots,
)
from ouro.skills.loader import SkillLoader
from ouro.skills.models import (
    SkillCatalog,
    SkillDiagnostic,
    SkillMetadata,
    select_skill,
    select_skill_by_name,
    selected_location,
    skill_document_path,
    skill_locations,
)
from ouro.skills.parser import read_skill_metadata, read_skill_name
from ouro.skills.storage import (
    is_package_link,
    is_package_target,
    is_skill_workspace,
    publish_packages,
    skill_workspace,
)

_IGNORED_INSTALL_DIRECTORIES = {".git", ".hg", ".svn", "__pycache__"}
_MAX_INSTALL_FILES = 10_000
_MAX_INSTALL_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class ManagedSkillResult:
    name: str
    source: str
    target: Path
    scope: SkillInstallScope

    @property
    def location(self) -> str:
        return str(self.target / "SKILL.md")


@dataclass(frozen=True)
class SkillManagementResult:
    action: str
    skills: tuple[ManagedSkillResult, ...] = ()
    diagnostics: tuple[SkillDiagnostic, ...] = ()


@dataclass(frozen=True)
class _ResolvedSource:
    root: Path
    source: str


@dataclass(frozen=True)
class _Deployment:
    record: ManagedSkillRecord
    stage: Path

    @property
    def target(self) -> Path:
        return Path(self.record.target)


class SkillManager:
    """Manage Ouro-owned Agent Skills without mutating community skill documents."""

    def __init__(
        self,
        home: str | Path | None = None,
        *,
        cwd: str | Path | None = ".",
    ) -> None:
        self.config = SkillConfigManager(home)
        self.home = self.config.root.expanduser().resolve()
        self.cwd = Path(cwd).expanduser().resolve() if cwd is not None else None

        self.directory = SkillDirectory(self.home)
        self.install_roots = native_skill_roots(self.home, self.cwd)

    def catalog(
        self, *, include_disabled: bool = False, path: str | Path | None = None
    ) -> SkillCatalog:
        if path is not None:
            target = Path(path).expanduser().absolute()
            if target.is_file():
                if skill_document_path(target) is None:
                    raise SkillManagementError(f"expected SKILL.md, got: {target}")
                target = target.parent
            if not target.is_dir():
                raise SkillManagementError(f"skill path does not exist: {target}")
            return SkillLoader(target).load_catalog()
        return discover_skill_catalog(
            home=self.home, cwd=self.cwd, include_disabled=include_disabled
        )

    def install(
        self,
        source: str,
        *,
        scope: SkillInstallScope = "user",
        selector: str | None = None,
        install_all: bool = False,
        force: bool = False,
        ref: str | None = None,
    ) -> SkillManagementResult:
        if scope not in self.install_roots:
            raise SkillManagementError("select a workspace to install a project skill")
        if selector and install_all:
            raise SkillManagementError("--skill and --all cannot be used together")
        return self._install(
            source, scope=scope, selector=selector, install_all=install_all, force=force, ref=ref
        )

    def _install(
        self,
        source: str,
        *,
        scope: SkillInstallScope,
        selector: str | None,
        install_all: bool = False,
        force: bool,
        ref: str | None,
        updating: ManagedSkillRecord | None = None,
    ) -> SkillManagementResult:
        update_target = Path(updating.target) if updating is not None else None
        with self._resolve_source(source, ref=ref) as resolved:
            root = resolved.root
            manifest = skill_document_path(selector, relative_to=root) if selector else None
            if manifest is not None:
                package = manifest.parent.resolve()
                if not package.is_relative_to(root) or not manifest.is_file():
                    raise SkillManagementError(f"skill document not found in source: {selector}")
                root, selector = package, None
            catalog = SkillLoader(root).load_catalog()
            candidates = catalog.skills
            if not candidates:
                detail = "\n".join(f"{item.path}: {item.message}" for item in catalog.diagnostics)
                raise SkillManagementError(detail or f"no SKILL.md found in source: {source}")
            if (
                update_target is not None
                and root == resolved.root
                and not (root / "SKILL.md").is_file()
            ):
                # Older collection records only stored the display name and destination folder.
                candidates = [
                    skill
                    for skill in candidates
                    if Path(skill.location).parent.name == update_target.name
                ]
                if not candidates:
                    raise SkillManagementError(
                        f"no source package for recorded target: {update_target}"
                    )
            if update_target is not None and len(candidates) == 1:
                selector = None
            root = self.install_roots[scope].resolve()
            selected = self._select_skills(
                candidates, selector, install_all, resolved.root, root, force=force
            )
            with JsonConfigFile(self.home).mutation(), skill_workspace(root) as work:
                if updating is not None:
                    current = self.installed_at(Path(updating.target))
                    if current is None or current.provenance != updating.provenance:
                        raise SkillManagementError(
                            f"skill installation changed; select again: {updating.target}"
                        )
                deployments = self._prepare_deployments(
                    selected,
                    work=work,
                    root=root,
                    source=resolved,
                    scope=scope,
                    force=force,
                    ref=ref,
                    update_target=update_target,
                )
                with publish_packages(work, ((item.target, item.stage) for item in deployments)):
                    self.config.record_installs([item.record for item in deployments])
                return SkillManagementResult(
                    action="updated" if update_target is not None else "installed",
                    skills=tuple(
                        ManagedSkillResult(
                            name=item.record.name,
                            source=resolved.source,
                            target=item.target,
                            scope=scope,
                        )
                        for item in deployments
                    ),
                    diagnostics=tuple(catalog.diagnostics),
                )

    def update(self, name: str, *, force: bool = True) -> SkillManagementResult:
        _, _, record = self._installation(name)
        if record is None:
            raise SkillManagementError(f"skill is not managed by Ouro: {name}")
        return self._install(
            record.source,
            scope=record.scope,
            selector=record.selector or record.name,
            force=force,
            ref=record.ref,
            updating=record,
        )

    def installations(self) -> dict[Path, ManagedSkillRecord]:
        roots = {root.resolve() for root in self.install_roots.values()}
        return self.config.installs().installs_by_location(roots, read_skill_name)

    def installed_at(self, target: Path) -> ManagedSkillRecord | None:
        if target.parent not in (root.resolve() for root in self.install_roots.values()):
            return None
        return self.config.install_at(target, read_skill_name)

    def find(self, selector: str) -> SkillMetadata | None:
        _, catalog = self.directory.inspect(
            self.cwd, include_disabled=True, location=selected_location(selector)
        )
        return select_skill(catalog.skills, selector)

    def _installation(
        self, selector: str, *, removing: bool = False, force: bool = False
    ) -> tuple[Path, SkillInstallScope, ManagedSkillRecord | None]:
        document = skill_document_path(selector)
        if document is not None:
            target = self._checked_target(document.parent)
            return target, self._scope_for_target(target), self.installed_at(target)
        installed = self.installations()
        documents = set(installed)
        if force:
            for root in self.install_roots.values():
                documents.update(root.resolve().glob("*/SKILL.md"))
        candidates: dict[Path, SkillMetadata | ManagedSkillRecord] = dict(installed)
        for path in sorted(documents):
            entry = read_skill_metadata(path)
            if isinstance(entry, SkillMetadata):
                candidates[path] = entry
        package = select_skill_by_name(
            (
                item
                for path, item in candidates.items()
                if item.name == selector and is_package_target(path.parent)
            ),
            selector,
        )
        if package is None:
            if removing and not force:
                raise SkillManagementError(
                    f"skill has no Ouro install record: {selector}; "
                    "use --force for native directories"
                )
            raise SkillManagementError(f"skill is not managed by Ouro: {selector}")
        target = self._checked_target(Path(package.location).parent)
        return target, self._scope_for_target(target), installed.get(Path(package.location))

    def remove(self, name: str, *, force: bool = False) -> SkillManagementResult:
        with JsonConfigFile(self.home).mutation():
            target, scope, record = self._installation(name, removing=True, force=force)
            document = target / "SKILL.md"
            if record is None:
                if not document.is_file():
                    raise SkillManagementError(f"native skill not found: {document}")
                if not force:
                    raise SkillManagementError(
                        f"skill has no Ouro install record: {name}; "
                        "use --force for native directories"
                    )
            if not target.exists():
                self.config.forget_installs((str(target),))
                return SkillManagementResult(action="removed")

            label = name
            if skill_document_path(name) is not None:
                label = read_skill_name(document) or (record.name if record else target.name)
            with skill_workspace(target.parent) as work, publish_packages(work, [(target, None)]):
                self.config.forget_installs((str(target),))
            return SkillManagementResult(
                action="removed",
                skills=(
                    ManagedSkillResult(
                        name=label,
                        source=record.source if record else str(target),
                        target=target,
                        scope=scope,
                    ),
                ),
            )

    def set_enabled(self, selector: str, *, enabled: bool) -> SkillManagementResult:
        location = selected_location(selector)
        _, catalog = self.directory.inspect(self.cwd, include_disabled=True, location=location)
        action = "enabled" if enabled else "disabled"
        if location is None:
            matches = [skill for skill in catalog.skills if skill.name == selector]
            actionable = [skill for skill in matches if skill.enabled != enabled]
            if len(matches) > 1 and not actionable:
                return SkillManagementResult(action=action)
            selected = select_skill_by_name(actionable or matches, selector)
        else:
            selected = next(iter(catalog.skills), None)
            # Allow an explicit native package to be configured while discovery is off.
            if selected is None and location.parent.parent in self.install_roots.values():
                scope = self._scope_for_target(location.parent)
                entry = read_skill_metadata(location, source=scope, origin="ouro")
                if isinstance(entry, SkillMetadata):
                    selected = entry
        if selected is None:
            raise SkillManagementError(f"skill not found: {selector}")
        self.config.set_enabled_at(selected.location, name=selected.name, enabled=enabled)
        target = ManagedSkillResult(
            name=selected.name,
            source=selected.location,
            target=Path(selected.location).parent,
            scope="workspace" if selected.source == "workspace" else "user",
        )
        return SkillManagementResult(action=action, skills=(target,))

    def _select_skills(
        self,
        skills: Sequence[SkillMetadata],
        selector: str | None,
        install_all: bool,
        source_root: Path,
        install_root: Path,
        *,
        force: bool,
    ) -> list[SkillMetadata]:
        if install_all:
            return list(skills)
        if selector:
            matches = [skill for skill in skills if skill.name == selector]
            if len(matches) > 1:
                eligible = []
                for skill in matches:
                    target = install_root / Path(skill.location).parent.name
                    if is_package_target(target) and (force or not target.exists()):
                        eligible.append(skill)
                if not eligible:
                    raise SkillManagementError(
                        f"no available install target for {selector!r} in {install_root}"
                    )
                matches = eligible
            selected = select_skill_by_name(matches, selector, relative_to=source_root)
            if selected is not None:
                return [selected]
            available = skill_locations(skills, relative_to=source_root)
            raise SkillManagementError(
                f"skill {selector!r} not found in source; available: {available}"
            )
        if len(skills) == 1:
            return [skills[0]]
        available = skill_locations(skills, relative_to=source_root)
        raise SkillManagementError(
            f"source contains multiple skills ({available}); use --skill NAME_OR_PATH or --all"
        )

    def _prepare_deployments(
        self,
        skills: Sequence[SkillMetadata],
        *,
        work: Path,
        root: Path,
        source: _ResolvedSource,
        scope: SkillInstallScope,
        force: bool,
        ref: str | None,
        update_target: Path | None,
    ) -> list[_Deployment]:
        deployments: list[_Deployment] = []
        targets: set[Path] = set()
        for metadata in skills:
            manifest = Path(metadata.location)
            source_dir = manifest.parent
            if not source_dir.is_relative_to(source.root):
                raise SkillManagementError(f"skill directory is outside the source: {source_dir}")
            target = self._checked_target(update_target or root / source_dir.name)
            if target.parent != root:
                raise SkillManagementError(f"unsafe skill target: {target}")
            if target in targets:
                raise SkillManagementError(f"multiple skills resolve to target: {target}")
            if target.exists() and not force:
                raise SkillManagementError(f"skill target already exists: {target}")
            record = ManagedSkillRecord(
                name=metadata.name,
                source=source.source,
                scope=scope,
                target=str(target),
                selector=manifest.relative_to(source.root).as_posix(),
                ref=ref,
            )
            stage = work / "skills" / target.name
            self._copy_package(source_dir, stage, target)
            deployments.append(_Deployment(record=record, stage=stage))
            targets.add(target)
        return deployments

    @contextmanager
    def _resolve_source(self, source: str, *, ref: str | None) -> Generator[_ResolvedSource]:
        local = Path(source).expanduser()
        if self.cwd is not None and not local.is_absolute():
            local = self.cwd / local
        if local.exists():
            yield _ResolvedSource(root=local.resolve(), source=str(local.resolve()))
            return

        url, subdirectory = self._git_source(source)
        git = shutil.which("git")
        if git is None:
            raise SkillManagementError("git is required to install remote skill sources")
        with TemporaryDirectory(prefix="ouro-skill-") as temp:
            command = [git, "clone", "--depth", "1"]
            if ref:
                command.extend(["--branch", ref])
            command.extend(["--", url])
            completed = subprocess.run(
                command,
                cwd=temp,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if completed.returncode != 0:
                detail = completed.stderr.strip() or completed.stdout.strip()
                raise SkillManagementError(f"failed to clone skill source: {detail}")
            (clone,) = Path(temp).iterdir()
            root = (clone / subdirectory).resolve() if subdirectory else clone.resolve()
            if not root.is_relative_to(clone.resolve()) or not root.exists():
                raise SkillManagementError(f"invalid skill subdirectory: {subdirectory}")
            yield _ResolvedSource(root=root, source=source)

    def _git_source(self, source: str) -> tuple[str, str | None]:
        value = source[4:] if source.startswith("git+") else source
        if value.startswith("github:"):
            value = f"https://github.com/{value.removeprefix('github:')}.git"
        parsed = urlsplit(value)
        if parsed.scheme not in {"file", "http", "https", "ssh", "git"} and not value.startswith(
            "git@"
        ):
            raise SkillManagementError(
                f"skill source is neither a local path nor a git URL: {source}"
            )
        fragment = unquote(parsed.fragment).strip("/") or None
        if parsed.fragment:
            value = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        return value, fragment

    @staticmethod
    def _copy_package(source: Path, stage: Path, target: Path) -> None:
        file_count = 0
        total_bytes = 0
        root = target.parent

        def check_directory(directory: str, names: list[str]) -> set[str]:
            nonlocal file_count, total_bytes
            parent = Path(directory)
            ignored = _IGNORED_INSTALL_DIRECTORIES.intersection(names)
            if parent == root.parent:
                ignored.add(root.name)
            elif parent == root:
                ignored.add(target.name)
                ignored.update(name for name in names if is_skill_workspace(parent / name))
            for name in names:
                if name in ignored:
                    continue
                path = parent / name
                if is_package_link(path):
                    raise SkillManagementError(
                        f"skill sources may not contain symbolic links or junctions: {path}"
                    )
                if path.is_file():
                    file_count += 1
                    total_bytes += path.stat().st_size
                    if file_count > _MAX_INSTALL_FILES:
                        raise SkillManagementError(
                            f"skill source exceeds {_MAX_INSTALL_FILES} files: {source}"
                        )
                    if total_bytes > _MAX_INSTALL_BYTES:
                        raise SkillManagementError(
                            f"skill source exceeds {_MAX_INSTALL_BYTES} bytes: {source}"
                        )
            return ignored

        shutil.copytree(source, stage, ignore=check_directory)

    @staticmethod
    def _checked_target(target: Path) -> Path:
        if not is_package_target(target):
            raise SkillManagementError(f"unsafe skill target: {target}")
        return target.resolve()

    def _scope_for_target(self, target: Path) -> SkillInstallScope:
        for scope, root in self.install_roots.items():
            if target.parent == root.resolve():
                return scope
        raise SkillManagementError(f"skill is not managed by Ouro in this workspace: {target}")
