import importlib.util
import os
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from ouro.kernel.errors import ConfigError
from ouro.sdk.plugins import PluginContext, PluginRegistration

from .sources import freeze_configuration
from .store import Package


class InProcessPythonLoader:
    def load(
        self,
        package: Package,
        data_dir: Path,
        invalidate: Callable[[], None],
        instructions: Callable[[str | None], str],
        required_slots: tuple[str, ...],
    ) -> tuple[str, PluginRegistration]:
        name = f"_ouro_extension_{uuid4().hex}"
        spec = importlib.util.spec_from_file_location(
            name, package.path / "plugin.py", submodule_search_locations=[str(package.path)]
        )
        if spec is None or spec.loader is None:
            raise ImportError(str(package.path))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:

            def credential(slot: str) -> str | None:
                binding = package.credentials.get(slot)
                if isinstance(binding, str):
                    return os.environ.get(binding.removeprefix("env:"))
                if isinstance(binding, dict) and isinstance(value := binding.get("value"), str):
                    return value
                return None

            for slot in required_slots:
                if not credential(slot):
                    raise ConfigError(f"Required credential slot cannot be resolved: {slot}")
            spec.loader.exec_module(module)
            data_dir.mkdir(parents=True, exist_ok=True)
            context = PluginContext(
                package.owner_id,
                package.path,
                data_dir,
                freeze_configuration(package.config),
                invalidate,
                instructions,
                credential,
            )
            registration = module.register(context)
            if not isinstance(registration, PluginRegistration):
                raise TypeError("register must return PluginRegistration")
            return name, registration
        except BaseException:
            self.unload(name)
            raise

    @staticmethod
    def unload(name: str) -> None:
        for key in tuple(sys.modules):
            if key == name or key.startswith(name + "."):
                sys.modules.pop(key, None)
