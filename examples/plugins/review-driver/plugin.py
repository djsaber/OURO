"""Review a request before acting and summarize the resulting conversation."""

from ouro.sdk.plugins import (
    Capabilities,
    Command,
    DriverContext,
    EngineExtensions,
    Finished,
    Input,
    ModelRequest,
    PluginContext,
    PluginRegistration,
    Result,
    Resume,
    Session,
    Suspended,
)


async def request_review(session: Session, argument: str) -> Result:
    return Result("Review queued.", inputs=(Input(argument, role="user", driver_id="review"),))


async def review(context: DriverContext, resume: Resume | None) -> Finished | Suspended:
    if resume is None:
        await context.request_model(
            prompt="Identify the requested deliverables and how to check each one.",
            tools=(),
        )
    while True:
        action = await context.request_model(
            prompt=(
                "Deliver the requested work. Check the results against the review, "
                "correct gaps and report verified outcomes or remaining blockers."
            )
        )
        if not action.has_tools:
            return Finished(action.text, action.response_id)
        batch = await context.execute_model_tools(action.response_id, checkpoint="review")
        if batch.suspended:
            return Suspended()


async def summarize(request: ModelRequest) -> str:
    return "\n".join(
        f"{m['role']}: {m['content']}"
        for m in request.messages
        if m["role"] in {"user", "assistant"}
    )


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(
        Capabilities(
            commands=(Command("review", "Review the request before acting.", request_review),)
        ),
        extensions=EngineExtensions(
            drivers={"review": review}, compactions={"review-notes": summarize}
        ),
    )
