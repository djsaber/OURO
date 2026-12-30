"""Static read-only session capabilities. Availability is independent of lineage."""

from ouro.kernel.exchange import SESSION_PAGE_SIZE
from ouro.kernel.host_tools import LIST_SESSIONS, READ_SESSION, host_tool_identity
from ouro.kernel.tool import ToolDefinition
from ouro.kernel.values import JsonObject


def builtin_session_tools() -> dict[str, ToolDefinition]:
    def tool(name: str, description: str, properties: JsonObject, *required: str) -> ToolDefinition:
        return ToolDefinition(
            name,
            description,
            {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
            effect="read_only",
            identity=host_tool_identity(name),
        )

    limit: JsonObject = {
        "type": "integer",
        "minimum": 1,
        "maximum": 100,
        "default": SESSION_PAGE_SIZE,
    }
    sequence: JsonObject = {"type": "integer", "minimum": 1}
    return {
        LIST_SESSIONS: tool(
            LIST_SESSIONS,
            "Discover other sessions in this local home. Defaults to the related main and side "
            "conversations. Filter by title or session ID with query.",
            {
                "scope": {"enum": ["related", "workspace", "all"], "default": "related"},
                "query": {"type": "string"},
                "limit": limit,
                "offset": {"type": "integer", "minimum": 0},
            },
        ),
        READ_SESSION: tool(
            READ_SESSION,
            "Read committed public exchanges from a session by ID. Defaults to unread progress. "
            "Use inclusive start_seq/end_seq to revisit a range, next_seq for paging, and full "
            "detail for tool arguments and results.",
            {
                "session_id": {"type": "string", "minLength": 1},
                "start_seq": sequence,
                "end_seq": sequence,
                "detail": {"enum": ["brief", "full"], "default": "brief"},
                "limit": limit,
            },
            "session_id",
        ),
    }
