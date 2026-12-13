from ouro.sdk.plugins import Data, Hook, PluginContext, PluginRegistration, Session


async def inspect_input(session: Session, payload: Data) -> Data | None:
    content = payload.get("content") or payload.get("text") or ""
    text = (
        content
        if isinstance(content, str)
        else "".join(part["text"] for part in content if part.get("type") == "text")
    )
    if "DEMO_SECRET=" in text:
        return {"deny": "Remove the demonstration secret marker before submitting."}
    return None


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(hooks=(Hook("on_input", inspect_input),))
