from __future__ import annotations

from collections.abc import Awaitable, Callable

from ouro.core.run_drivers import (
    DriverFinished,
    DriverResume,
    DriverSuspended,
    ModelOutputRejected,
    RunDriverContext,
)


class InnerAgentLoop:
    """The default Driver algorithm; native ports own execution and settlement."""

    def __init__(self, may_finish: Callable[[str], Awaitable[bool]]) -> None:
        self.may_finish = may_finish

    async def __call__(
        self, context: RunDriverContext, resume: DriverResume | None
    ) -> DriverFinished | DriverSuspended:
        while True:
            try:
                response = await context.request_model()
            except ModelOutputRejected:
                continue
            if response.tool_calls:
                result = await context.execute_model_tools(response.response_id, checkpoint="turn")
                if result.suspended:
                    return DriverSuspended()
                continue
            if await self.may_finish(response.response_id):
                return DriverFinished(response.text, response_id=response.response_id)
