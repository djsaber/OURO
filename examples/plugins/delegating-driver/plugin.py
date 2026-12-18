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
    if resume is None:
        brief = await context.request_model(
            prompt=(
                "Write a self-contained brief for two independent readers. Include the goal, "
                "constraints, available sources and what would support the requested conclusion."
            ),
            tools=(),
        )
        calls = tuple(
            Call(
                "SpawnAgent",
                {"agent_id": "general", "execution_mode": "sync", "task": f"{task}\n{brief.text}"},
                label,
            )
            for label, task in (
                (
                    "evidence",
                    "Find supporting evidence and identify its sources. Leave files unchanged.",
                ),
                ("review", "Check for risks and counterexamples. Leave files unchanged."),
            )
        )
        if (await context.execute_tools(calls, checkpoint="review")).suspended:
            return Suspended()
    while True:
        review = await context.request_model(
            prompt=(
                "Assess the readers' findings against the brief. Resolve discrepancies with "
                "available evidence and deliver the answer, identifying any material gaps."
            )
        )
        if not review.has_tools:
            return Finished(review.text, review.response_id)
        batch = await context.execute_model_tools(review.response_id, checkpoint="review")
        if batch.suspended:
            return Suspended()


def register(context: PluginContext) -> PluginRegistration:
    return PluginRegistration(extensions=EngineExtensions(drivers={"delegate": delegate}))
