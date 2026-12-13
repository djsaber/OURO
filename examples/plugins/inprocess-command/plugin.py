from ouro.sdk.plugins import (
    Capabilities,
    Command,
    PluginContext,
    PluginRegistration,
    Result,
    Session,
)


async def hello(session: Session, argument: str) -> Result:
    return Result(f"Hello, {argument.strip() or 'OURO'}!")


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(
        Capabilities(commands=(Command("hello", "Return a greeting.", hello),))
    )
