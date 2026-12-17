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
            "Run code in a fresh Monty sandbox that supports a subset of Python and its "
            "standard library, including json, math and re. Use the listed tools to access "
            "host files, processes, environment variables and system information. "
            "r = call(name, arguments) returns a Python dict. "
            'Check r["is_error"] and read r["content"] or r["structured"] with square brackets. '
            "Return a JSON value or finish with an expression. Tuples become arrays on return. "
            "Printed text is used when the result is None. The clock and random seed are fixed "
            "at submission for replay. Committed actions survive later errors."
        ),
        parameters_schema=tool_parameters(_RunCodeArguments),
        batch_behavior="exclusive",
        ptc_by_default=False,
    )
