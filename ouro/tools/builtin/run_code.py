"""Built-in program entry executed by the turn pipeline."""

from ouro.kernel.host_tools import host_tool_identity
from ouro.kernel.program import RUN_CODE_TOOL_NAME
from ouro.tools.base import ToolDefinition
from ouro.tools.builtin.common import BuiltinArguments, tool_parameters


class _RunCodeArguments(BuiltinArguments):
    code: str


def builtin_run_code_definition() -> ToolDefinition:
    """Only a turn with an admitted program directory can offer this tool."""
    return ToolDefinition(
        name=RUN_CODE_TOOL_NAME,
        identity=host_tool_identity(RUN_CODE_TOOL_NAME),
        description=(
            "Run code in a fresh Monty sandbox that supports a subset of Python and its "
            "standard library, including json, math and re. Host access requires listed tools. "
            'For each call() result dict r, check r["is_error"] and read r["content"] '
            'or r["structured"]. '
            "Return a JSON value or finish with an expression. Tuples become arrays on return. "
            "Printed text is used when the result is None. The clock and random seed are fixed "
            "at submission for replay. Committed actions survive later errors."
        ),
        parameters_schema=tool_parameters(_RunCodeArguments),
        effect="control",
        batch_behavior="exclusive",
        ptc_by_default=False,
    )
