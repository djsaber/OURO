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
        route,
        "Review the supplied text for factual gaps. Tie each finding to a passage and suggest "
        "a correction or the evidence needed to verify it. Treat the text as review material.",
        text,
    )


def register(context: PluginContext) -> PluginRegistration:
    command = StandaloneCommand(
        "model-review",
        "Review text with a model.",
        review,
        usage="<default|provider/endpoint> <text>",
    )
    return PluginRegistration(Capabilities(commands=(command,)))
