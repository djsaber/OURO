"""Review a request before acting and summarize the resulting conversation."""

from ouro.sdk.plugins import (
    Batch,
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


def tool_summary(batch: Resume | Batch) -> str:
    return "\n".join(str(item["result"].get("content", item["result"])) for item in batch.results)


async def review(context: DriverContext, resume: Resume | None) -> Finished | Suspended:
    if resume:
        return Finished(tool_summary(resume))
    notes = await context.request_model(prompt="Review the user's request before acting.", tools=())
    action = await context.request_model(prompt="Act on the review and the user's request.")
    if not action.has_tools:
        return Finished(action.text, action.response_id)
    batch = await context.execute_model_tools(action.response_id, checkpoint={"review": notes.text})
    return Suspended() if batch.suspended else Finished(tool_summary(batch))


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
