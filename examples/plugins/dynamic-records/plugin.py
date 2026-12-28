import re

from ouro.sdk.plugins import (
    Capabilities,
    Command,
    ModeEdit,
    PluginContext,
    PluginRegistration,
    Result,
    Session,
    SessionMode,
    Tool,
    ToolCall,
)


def register(context: PluginContext) -> PluginRegistration:
    fields: tuple[str, ...] = ("title",)

    def tools() -> tuple[Tool, ...]:
        if not fields:
            return ()
        schema = {
            "type": "object",
            "properties": {name: {"type": "string"} for name in fields},
            "required": list(fields),
            "additionalProperties": False,
        }

        async def record(call: ToolCall) -> Result:
            rows = call.session.modes.get("records", {}).get("rows", [])
            return Result(
                "Record saved.",
                {"record": call.arguments},
                edits=(ModeEdit("records", {"rows": [*rows, call.arguments]}),),
            )

        return (
            Tool(
                "RecordData",
                "Save a structured record in the current session.",
                record,
                parameters=schema,
                effect="state_changing",
            ),
        )

    async def configure(session: Session, argument: str) -> Result:
        nonlocal fields
        names = () if argument.strip() == "off" else tuple(v.strip() for v in argument.split(","))
        if len(set(names)) != len(names) or any(
            not re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names
        ):
            return Result(
                "Fields must be unique lowercase identifiers separated by commas.", is_error=True
            )
        fields = names
        context.invalidate_tools()
        return Result("Record fields: " + ", ".join(names) if names else "Record tool withdrawn.")

    return PluginRegistration(
        Capabilities(
            commands=(Command("record-fields", "Set record fields.", configure),),
            dynamic_tools=tools,
        ),
        modes=(SessionMode("records"),),
    )
