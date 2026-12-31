"""Reserved host tool names and identities shared by registration and policy."""

RUN_CODE_TOOL_NAME = "RunCode"
SPAWN_AGENT = "SpawnAgent"
SEND_AGENT_MESSAGE = "SendAgentMessage"
INTERRUPT_AGENT = "InterruptAgent"
AGENT_CONTROL_TOOL_NAMES = frozenset({SPAWN_AGENT, SEND_AGENT_MESSAGE, INTERRUPT_AGENT})

LIST_SESSIONS = "ListSessions"
READ_SESSION = "ReadSession"
SESSION_TOOLS = frozenset({LIST_SESSIONS, READ_SESSION})


def host_tool_identity(name: str) -> str:
    return f"ouro.host/tools/{name}"


APPROVAL_EXEMPT_IDENTITIES = frozenset(host_tool_identity(name) for name in SESSION_TOOLS)


def require_unreserved_tool_name(name: str) -> None:
    """Host tools cannot be shadowed by an extension or remote registry."""

    if name in SESSION_TOOLS or name == RUN_CODE_TOOL_NAME:
        raise ValueError(f"tool name is reserved for OURO: {name}")
    if name in AGENT_CONTROL_TOOL_NAMES:
        raise ValueError(f"tool name is reserved for OURO Agent control: {name}")
