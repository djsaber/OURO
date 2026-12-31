"""Workspace instructions and runtime facts for model requests."""

import asyncio
import locale
import os
import platform
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib.metadata import version
from pathlib import Path

from ouro.sdk.plugins import Data, Hook, PluginContext, PluginRegistration, Session

from .instructions import AgentInstructionLoader


@dataclass(frozen=True, slots=True)
class RuntimeFacts:
    platform: str
    architecture: str
    runtime: str
    shell: str
    preferred_encoding: str
    path_style: str

    @classmethod
    def collect(cls) -> RuntimeFacts:
        system = platform.system() or sys.platform
        release = platform.release()
        return cls(
            platform=" ".join(value for value in (system, release) if value),
            architecture=platform.machine() or "unknown",
            runtime=(
                f"OURO {version('ouro-agent')}; {platform.python_implementation()} "
                f"{platform.python_version()}"
            ),
            shell=os.environ.get("COMSPEC") or os.environ.get("SHELL") or "unknown",
            preferred_encoding=locale.getpreferredencoding(False),
            path_style=("Windows" if os.name == "nt" else "POSIX"),
        )


def system_information(facts: RuntimeFacts, working_directory: str, current: datetime) -> str:
    timezone = _timezone_description(current)
    values = (
        ("System platform", facts.platform),
        ("Architecture", facts.architecture),
        ("Runtime environment", facts.runtime),
        ("Current date", current.date().isoformat()),
        ("Time zone", timezone),
        ("Workspace", working_directory),
        ("Environment default shell", facts.shell),
        ("Path style", facts.path_style),
        ("System preferred encoding", facts.preferred_encoding),
    )
    return "\n".join(f"{label}: {value}" for label, value in values) + (
        "\nCommand tools may use a different shell or encoding; follow their descriptions."
    )


def _timezone_description(current: datetime) -> str:
    name = current.tzname() or "local"
    offset = current.utcoffset()
    if offset is None:
        return name
    sign = "+" if offset >= timedelta() else "-"
    total_minutes = abs(int(offset.total_seconds() // 60))
    hours, minutes = divmod(total_minutes, 60)
    return f"{name} (UTC{sign}{hours:02d}:{minutes:02d})"


def register(context: PluginContext) -> PluginRegistration:
    facts = RuntimeFacts.collect()
    loader = AgentInstructionLoader(ouro_home=context.home)

    async def prefix(session: Session, event: Data) -> Data:
        instructions = await asyncio.to_thread(loader.render, session.workspace)
        information = system_information(
            facts, session.workspace or str(Path.cwd()), datetime.now().astimezone()
        )
        sections = []
        if instructions:
            sections.append(f"<agent-instructions>\n{instructions}\n</agent-instructions>")
        sections.append(f"<environment>\n{information}\n</environment>")
        return {"prefix": "\n\n".join(sections)}

    return PluginRegistration(hooks=(Hook("before_model_request", prefix, priority=9000),))
