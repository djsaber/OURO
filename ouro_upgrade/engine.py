"""Offline home upgrade orchestration, independent of the OURO application lifecycle."""

from __future__ import annotations

import sqlite3
from functools import partial
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from ouro.deployment import (
    SessionBackend,
    TaskBackend,
    resolve_session_backend,
    resolve_task_backend,
)
from ouro_upgrade import configuration, databases, files, plugins
from ouro_upgrade import sessions as session_upgrade
from ouro_upgrade.errors import UpgradeError, require
from ouro_upgrade.json_codec import loads
from ouro_upgrade.progress import ProgressCallback
from ouro_upgrade.skills import skills as upgrade_skill_preferences
from ouro_upgrade.units import UpgradeUnit, UpgradeUnits
from ouro_upgrade.workspace import Workspace


def pending_operation(home: Path) -> Literal["upgrade", "reset"] | None:
    """Identify which recovery action an interrupted maintenance attempt permits."""
    marker = home / ".upgrade" / "in-progress.json"
    if not marker.exists():
        return None
    try:
        return (
            "reset" if loads(marker.read_text("utf-8")).get("operation") == "reset" else "upgrade"
        )
    except OSError, UnicodeError, UpgradeError:
        return "upgrade"


def upgrade(
    home: str | Path,
    *,
    check: bool = False,
    restore: bool = False,
    session_backend: SessionBackend | None = None,
    task_backend: TaskBackend | None = None,
    progress: ProgressCallback | None = None,
    isolate_failures: bool = False,
    discard: frozenset[UpgradeUnit] = frozenset(),
) -> dict[str, object]:
    """Upgrade one stopped home in place; --check may write only .upgrade scratch files."""
    if check and restore:
        raise UpgradeError("check and restore are mutually exclusive")
    if discard and (not isolate_failures or check or restore):
        raise UpgradeError("discard requires an isolated upgrade, without check or restore")
    # absolute() deliberately does not resolve aliases before Workspace rejects links.
    root = Path(home).expanduser().absolute()
    try:
        with Workspace(root, progress=progress, check_only=check) as work:
            if restore:
                count = work.restore()
                work.progress("complete")
                return {"status": "restored", "files": count}
            sessions = resolve_session_backend(session_backend)
            tasks = resolve_task_backend(task_backend)
            work.start()
            units = UpgradeUnits(work, isolate=isolate_failures, discard=discard)
            for directory, pattern in (
                (root, ".session-import-*"),
                (root / "trash/sessions", ".*.staging"),
            ):
                require(
                    not files.children(directory, pattern),
                    pattern,
                    "unfinished publication; recover using original OURO version",
                )
            work.progress("configuration")
            for path, converter in (
                ("config/providers.json", configuration.providers),
                ("config/agents.json", configuration.agents),
                ("config/tui.json", configuration.tui),
                (plugins.PATH, plugins.state),
            ):
                units.run(
                    UpgradeUnit("configuration", path),
                    partial(converter, work),
                    remove=partial(work.stage, path, None),
                )
            skill_report = units.run(
                UpgradeUnit("configuration", "config/config.json"),
                partial(upgrade_skill_preferences, work, sessions),
            )
            work.progress("sessions")
            if sessions == "files":
                units.run(
                    UpgradeUnit("session_store", "files"),
                    partial(session_upgrade.files, work, units),
                    remove=partial(session_upgrade.remove_files, work),
                )
            else:
                units.run(
                    UpgradeUnit("session_store", "sqlite"),
                    partial(
                        databases.database,
                        work,
                        "sessions.sqlite3",
                        partial(session_upgrade.sqlite, units=units),
                        current=session_upgrade.current_sqlite,
                    ),
                    remove=partial(databases.remove_database, work, "sessions.sqlite3"),
                )
            work.progress("tasks")
            if tasks == "files":
                units.run(
                    UpgradeUnit("task_store", "files"),
                    partial(files.tasks, work, units),
                    remove=partial(work.remove_directory, "tasks"),
                )
            else:
                units.run(
                    UpgradeUnit("task_store", "sqlite"),
                    partial(
                        databases.database,
                        work,
                        "tasks.sqlite3",
                        databases.tasks,
                        current=databases.current_tasks,
                    ),
                    remove=partial(databases.remove_database, work, "tasks.sqlite3"),
                )
            work.progress("usage")
            units.run(
                UpgradeUnit("usage", "billing/usage.sqlite3"),
                partial(
                    databases.database,
                    work,
                    "billing/usage.sqlite3",
                    databases.usage,
                    current=databases.current_usage,
                ),
                remove=partial(databases.remove_database, work, "billing/usage.sqlite3"),
            )
            report: dict[str, object] = {
                "status": "upgrade_required" if work.changes else "current",
                "session_backend": sessions,
                "task_backend": tasks,
                "files": list(work.changes),
                "preserved_outside_scope": [
                    "unselected session/task backends",
                    "trash and maintenance backups",
                    "configuration other than config/providers.json, config/agents.json "
                    "and config/tui.json, and the skills section of config/config.json",
                    "credentials, plugin packages, audit and plugin-private data",
                ],
                **units.report(),
            }
            if skill_report is not None:
                report["skill_preferences"] = skill_report
            if units.failures:
                report["status"] = "partial"
            if work.changes and not check:
                report.update(
                    status="partial" if units.failures else "upgraded",
                    upgrade_id=work.identifier,
                    backup=f".upgrade/{work.identifier}/before",
                    manifest=f".upgrade/{work.identifier}/manifest.json",
                )
                work.publish(report)
            work.progress("complete")
            return report
    except UpgradeError:
        raise
    except ValidationError:
        raise UpgradeError("invalid record used for catalog projection") from None
    except (OSError, UnicodeError, sqlite3.Error) as exc:
        raise UpgradeError(
            f"upgrade I/O failed ({type(exc).__name__}); "
            "if .upgrade/in-progress.json exists, run --restore"
        ) from exc
