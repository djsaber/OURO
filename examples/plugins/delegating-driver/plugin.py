from ouro.sdk.plugins import (
    Call,
    DriverContext,
    EngineExtensions,
    Finished,
    PluginContext,
    PluginRegistration,
    Resume,
    Suspended,
)


async def delegate(context: DriverContext, resume: Resume | None) -> Finished | Suspended:
    if resume and resume.checkpoint == "finish":
        return Finished("\n".join(str(item["result"]) for item in resume.results))
    if resume is None:
        brief = await context.request_model(
            prompt="Write a self-contained task brief for two independent readers.", tools=()
        )
        calls = tuple(
            Call("SpawnAgent", {"agent_id": "general", "task": f"{task}\n{brief.text}"}, label)
            for label, task in (
                ("evidence", "Find supporting evidence."),
                ("review", "Identify risks and counterexamples."),
            )
        )
        if (await context.execute_tools(calls, checkpoint="review")).suspended:
            return Suspended()
    review = await context.request_model(prompt="Review both results and give the final answer.")
    if not review.has_tools:
        return Finished(review.text, review.response_id)
    result = await context.execute_model_tools(review.response_id, checkpoint="finish")
    return (
        Suspended()
        if result.suspended
        else Finished("\n".join(str(item["result"]) for item in result.results))
    )


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(extensions=EngineExtensions(drivers={"delegate": delegate}))
