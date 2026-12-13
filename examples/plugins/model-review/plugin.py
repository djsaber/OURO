from ouro.sdk.plugins import (
    Capabilities,
    CommandContext,
    PluginContext,
    PluginRegistration,
    StandaloneCommand,
)


async def review(context: CommandContext, argument: str) -> str:
    route, _, text = argument.strip().partition(" ")
    if not text.strip():
        raise ValueError("Use model-review <default|provider/endpoint> <text>")
    return await context.generate(
        route, "Review the text for factual gaps and suggest concise improvements.", text
    )


def register(context: PluginContext) -> PluginRegistration:
    command = StandaloneCommand(
        "model-review",
        "Review text with a model.",
        review,
        usage="<default|provider/endpoint> <text>",
    )
    return PluginRegistration(Capabilities(commands=(command,)))
