"""Built-in program entry executed by the turn pipeline."""

from ouro.kernel.program import RUN_CODE_TOOL_NAME
from ouro.tools.base import ToolDefinition
from ouro.tools.builtin.common import BuiltinArguments, tool_parameters


class _RunCodeArguments(BuiltinArguments):
    code: str


def builtin_run_code_definition() -> ToolDefinition:
    """Only a turn with an admitted program directory can offer this tool."""
    return ToolDefinition(
        name=RUN_CODE_TOOL_NAME,
        identity=f"ouro.host/tools/{RUN_CODE_TOOL_NAME}",
        description=(
            "Submit a restricted Python function body. You can use early returns, loops, "
            "containers, local functions, lambdas, iterators and selected libraries including "
            "json, math and re. No persistent state, concurrency, direct I/O, clock, sleep or "
            "randomness. Use call(name, arguments) sequentially "
            'with a JSON object. Check is_error. Return {"value": ...} with optional "resources". '
            "Tools can wait for input. Committed actions survive later errors."
        ),
        parameters_schema=tool_parameters(_RunCodeArguments),
        batch_behavior="exclusive",
        ptc_by_default=False,
    )
