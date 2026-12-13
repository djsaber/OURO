"""Host-neutral SDK wiring for the UI Workbench example."""

from __future__ import annotations

import asyncio
import json
import tomllib
from collections.abc import Mapping
from pathlib import Path

from ouro.sdk import plugins as sdk

from .browser import CAPTURE_PARAMETERS, capture
from .comparison import build_comparison
from .files import WorkbenchError, publish_bundle
from .image import IMAGE_PARAMETERS, image
from .media import MEDIA_PARAMETERS, media
from .settings import IMAGE_CREDENTIAL, Settings

_SKILL = "ui-workbench"
_COMPARE_PARAMETERS = {
    "type": "object",
    "properties": {"manifest": {"type": "string", "minLength": 1, "maxLength": 1024}},
    "required": ["manifest"],
    "additionalProperties": False,
}
_EMPTY_PARAMETERS = {"type": "object", "additionalProperties": False}

_EXPLORE = (
    "Load the ui-workbench skill. Explore three interface directions that differ in layout, "
    "hierarchy, and interaction rather than just decoration. Create three self-contained "
    "first-screen HTML prototypes in the workspace and a comparison manifest. Build the offline "
    "board with ui_workbench__compare, describe the main trade-off of each direction, and ask the "
    "user to choose before changing the actual implementation."
)
_REVIEW = (
    "Load the ui-workbench skill. Review the requested interface in two passes: visual hierarchy "
    "and usability. When approved and configured, capture desktop and mobile evidence with "
    "ui_workbench__capture. Check one relevant keyboard or pointer flow, distinguish measured "
    "findings from manual judgments and untested cases, and report prioritized issues with "
    "evidence. Do not modify the implementation during the review. Ask for a target if unclear."
)


def _json(value: Mapping[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _workspace(value: str | None) -> Path:
    if value is None:
        raise WorkbenchError("This operation needs a session workspace or an explicit --workspace.")
    return Path(value)


def _workflow(argument: str, instructions: str, *, require_brief: bool) -> sdk.Result:
    brief = argument.strip()
    if require_brief and not brief:
        return sdk.Result(
            content="Provide a design brief: /dev.ouro.examples.ui_workbench:explore <brief>"
        )
    if len(brief) > 6000:
        return sdk.Result(content="Keep the command argument under 6,000 characters.")
    inputs: tuple[sdk.Input, ...] = (sdk.Input(text=instructions, tag="ui-workbench"),)
    if brief:
        inputs += (sdk.Input(text=brief, role="user"),)
    return sdk.Result(
        content="UI Workbench follow-up requested.",
        inputs=inputs,
    )


async def _explore(session: sdk.Session, argument: str) -> sdk.Result:
    return _workflow(argument, _EXPLORE, require_brief=True)


async def _review(session: sdk.Session, argument: str) -> sdk.Result:
    return _workflow(argument, _REVIEW, require_brief=False)


class WorkbenchPlugin:
    def __init__(self, context: sdk.PluginContext) -> None:
        self._context = context
        self._settings = Settings.from_configuration(context.config)
        self._root = context.data_dir / "artifacts"
        self._capture_lock = asyncio.Lock()

    def registration(self) -> sdk.PluginRegistration:
        return sdk.PluginRegistration(
            sdk.Capabilities(
                skills=(
                    sdk.Skill(
                        _SKILL,
                        "Explore, compare and review user interfaces.",
                        str(self._context.package_dir / "skills" / _SKILL),
                    ),
                ),
                commands=(
                    sdk.StandaloneCommand(
                        "status",
                        "Show local UI Workbench capability and configuration status.",
                        self._status_command,
                    ),
                    sdk.StandaloneCommand(
                        "compare",
                        "Build an offline comparison board from a workspace manifest.",
                        self._compare_command,
                        usage="<manifest.json>",
                    ),
                    sdk.Command(
                        "explore",
                        "Start a three-direction interface design exploration.",
                        _explore,
                        usage="<design brief>",
                    ),
                    sdk.Command(
                        "review",
                        "Start a visual and usability review of an interface.",
                        _review,
                        usage="[page or review focus]",
                    ),
                ),
                tools=(
                    _tool(
                        "status",
                        "Read local UI Workbench capabilities and settings.",
                        self._status_tool,
                        _EMPTY_PARAMETERS,
                        read_only=True,
                    ),
                    _tool(
                        "compare",
                        "Package workspace HTML candidates into an offline comparison board.",
                        self._compare_tool,
                        _COMPARE_PARAMETERS,
                    ),
                    _tool(
                        "capture",
                        "Capture and inspect a trusted UI in a local browser across viewports "
                        "and interaction states.",
                        self._capture_tool,
                        CAPTURE_PARAMETERS,
                        exclusive=True,
                    ),
                    _tool(
                        "media",
                        "Find or download public-domain collection images with rights "
                        "and attribution metadata.",
                        self._media_tool,
                        MEDIA_PARAMETERS,
                    ),
                    _tool(
                        "image",
                        "Generate or edit an image using the explicitly configured image API.",
                        self._image_tool,
                        IMAGE_PARAMETERS,
                    ),
                ),
            )
        )

    def _status(self) -> dict[str, object]:
        return {
            "version": tomllib.loads(
                (self._context.package_dir / "pyproject.toml").read_text("utf-8")
            )["project"]["version"],
            "bundled_skill": _SKILL,
            "comparison_available": True,
            "capture_configured": bool(self._settings.webdriver_url),
            "media_enabled": self._settings.media_enabled,
            "image_api_configured": bool(self._settings.image_api_base),
        }

    async def _status_command(self, context: sdk.CommandContext, argument: str) -> sdk.Result:
        if argument.strip():
            return sdk.Result(content="The status command does not take arguments.")
        result = self._status()
        return sdk.Result(content=_json(result), data=result)

    async def _status_tool(self, call: sdk.ToolCall) -> sdk.Result:
        result = self._status()
        return sdk.Result(content=_json(result), data=result)

    async def _compare_command(self, context: sdk.CommandContext, argument: str) -> sdk.Result:
        try:
            path = argument.strip()
            if not path:
                raise WorkbenchError("Provide the workspace-relative comparison manifest path.")
            data = await self._build_board(context.workspace, path)
            result = self._publish("board", {"comparison.html": data})
        except WorkbenchError as exc:
            return sdk.Result(content=str(exc), data={"error": str(exc)}, is_error=True)
        return sdk.Result(content=_json(result), data=result)

    async def _build_board(self, workspace: str | None, manifest: str) -> bytes:
        return await asyncio.to_thread(build_comparison, _workspace(workspace), manifest)

    async def _compare_tool(self, call: sdk.ToolCall) -> sdk.Result:
        try:
            manifest = call.arguments.get("manifest")
            if not isinstance(manifest, str) or not manifest.strip():
                raise WorkbenchError("Provide the workspace-relative comparison manifest path.")
            data = await self._build_board(call.session.workspace, manifest)
            return self._publish_output("board", {"comparison.html": data}, {})
        except WorkbenchError as exc:
            return _failure(exc)

    async def _capture_tool(self, call: sdk.ToolCall) -> sdk.Result:
        try:
            if not self._settings.webdriver_url:
                raise WorkbenchError("Set webdriver_url to enable local browser capture.")
            async with self._capture_lock:
                files, metadata = await capture(
                    _workspace(call.session.workspace),
                    call.arguments,
                    endpoint=self._settings.webdriver_url,
                    browser=self._settings.browser,
                )
            return self._publish_output(
                "capture", {**files, "inspection.json": _json(metadata).encode()}, metadata
            )
        except WorkbenchError as exc:
            return _failure(exc)

    async def _media_tool(self, call: sdk.ToolCall) -> sdk.Result:
        try:
            if not self._settings.media_enabled:
                raise WorkbenchError("Set media_enabled to use the public-domain collection.")
            files, metadata = await media(call.arguments)
            if not files:
                return sdk.Result(content=_json(metadata), data=metadata)
            return self._publish_output("media", files, metadata)
        except WorkbenchError as exc:
            return _failure(exc)

    async def _image_tool(self, call: sdk.ToolCall) -> sdk.Result:
        try:
            if not self._settings.image_api_base:
                raise WorkbenchError("Configure image_api_base and image_model to use image tools.")
            key = self._context.credential(IMAGE_CREDENTIAL)
            if not key:
                raise WorkbenchError(
                    "Bind a usable image_api_key through OURO plugin configuration."
                )
            files, metadata = await image(
                Path(call.session.workspace) if call.session.workspace is not None else None,
                call.arguments,
                endpoint=self._settings.image_api_base,
                model=self._settings.image_model,
                api_key=key,
            )
            return self._publish_output("image", files, metadata)
        except WorkbenchError as exc:
            return _failure(exc)

    def _publish(self, label: str, files: Mapping[str, bytes]) -> dict[str, object]:
        directory = publish_bundle(self._root, label, files)
        return {"files": [str(directory / name) for name in files]}

    def _publish_output(
        self, label: str, files: Mapping[str, bytes], metadata: Mapping[str, object]
    ) -> sdk.Result:
        result = {**metadata, **self._publish(label, files)}
        return sdk.Result(content=_json(result), data=result)


def _tool(
    tool_id: str,
    description: str,
    handler: sdk.ToolHandler,
    parameters: Mapping[str, object],
    *,
    read_only: bool = False,
    exclusive: bool = False,
) -> sdk.Tool:
    return sdk.Tool(
        name=f"ui_workbench__{tool_id}",
        description=description,
        invoke=handler,
        parameters=dict(parameters),
        permission="auto" if read_only else "approval",
        effect="read_only" if read_only else "state_changing",
        exclusive=exclusive,
    )


def _failure(exc: WorkbenchError) -> sdk.Result:
    return sdk.Result(content=str(exc), data={"error": str(exc)}, is_error=True)


def register(context: sdk.PluginContext) -> sdk.PluginRegistration:
    return WorkbenchPlugin(context).registration()
