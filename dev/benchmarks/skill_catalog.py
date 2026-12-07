"""Measure management and two consecutive model requests with an offline provider."""

import argparse
import asyncio
import json
import math
from contextlib import chdir
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from ouro.application.runtime.service import RuntimeService
from ouro.core.adapter import RuntimeAdapter
from ouro.core.input_content import InputSkillReference, SkillPackageId
from ouro.core.provider import ModelMetadata
from ouro.local_application import LocalApplication
from ouro.local_configuration import build_local_configuration
from ouro.providers import FauxProvider
from ouro.sessions.backends.files.store import LocalSessionStore
from ouro.tools import ToolRegistry

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/plugins/declarative-skill"


class TimedProvider(FauxProvider):
    async def stream(self, **kwargs):
        self.received_at = perf_counter()
        async for event in super().stream(**kwargs):
            yield event


async def measure(root: Path, packages: int, plugin: bool, repeat: int) -> dict:
    home = root / "home"
    native = home / "skills"
    refs = []
    for index in range(packages):
        folder = native / f"skill-{index}"
        folder.mkdir(parents=True)
        doc = folder / "SKILL.md"
        name = "review" if index < 2 else folder.name
        body = "x" * (64 if packages == 2 else 16_384)
        doc.write_text(
            f"---\nname: {name}\ndescription: {folder.name}\n---\n{body}", encoding="utf-8"
        )
        if index < 2:
            refs.append(
                InputSkillReference(
                    name=name,
                    package=SkillPackageId(scope="ouro.user", folder=doc.parent.name),
                    order=index,
                )
            )
    configuration = build_local_configuration(home)
    provider = TimedProvider()
    store = LocalSessionStore(home / "sessions")
    store.initialize()
    runtime = RuntimeService(
        store=store,
        adapter=RuntimeAdapter(provider, ModelMetadata(model_id="faux", provider_id="faux")),
        tools=ToolRegistry(),
        skill_directory=configuration.skills.directory,
    )
    samples: dict[str, list[float]] = {
        "management": [],
        "natural": [],
        "follow_up_with_two_skills": [],
    }
    async with LocalApplication.from_runtime(runtime, home=home, task_backend="files") as app:
        app.plugins.install(EXAMPLE)
        if plugin:
            await app.plugins.enable("dev.ouro.examples.declarative_skill")
        management = app.configuration_changes(configuration)
        for _ in range(repeat + 1):
            started = perf_counter()
            catalog = await management.skill_catalog()
            samples["management"].append((perf_counter() - started) * 1000)
            assert len(catalog.skills) == packages + int(plugin)
            started = perf_counter()
            first = await runtime.run("Review.")
            samples["natural"].append((provider.received_at - started) * 1000)
            started = perf_counter()
            await runtime.run(
                "", session_id=first.session.session_id, skill_invocations=tuple(refs)
            )
            samples["follow_up_with_two_skills"].append((provider.received_at - started) * 1000)
    return {
        key: {
            "first_ms": times[0],
            "median_ms": median(times[1:]),
            "p95_ms": sorted(times[1:])[math.ceil(0.95 * repeat) - 1],
        }
        for key, times in samples.items()
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", type=int, choices=(2, 18), default=2)
    parser.add_argument("--plugin", action="store_true")
    parser.add_argument("--repeat", type=int, default=30)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    with TemporaryDirectory() as scratch:
        root = Path(scratch).resolve()
        with chdir(root), patch.object(Path, "home", return_value=root / "profile"):
            print(
                json.dumps(
                    asyncio.run(measure(root, args.packages, args.plugin, args.repeat)), indent=2
                )
            )
