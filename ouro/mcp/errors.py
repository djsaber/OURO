from __future__ import annotations

from ouro.kernel.errors import OuroError


class MCPError(OuroError):
    """Base error exposed by OURO's MCP boundary."""


class MCPConfigurationError(MCPError):
    pass


class MCPStateError(MCPError):
    pass


class MCPConnectionError(MCPError):
    pass


class MCPProtocolError(MCPError):
    pass


class MCPRequestRejected(MCPProtocolError):
    """The server rejected the request before tool execution."""


class MCPTimeoutError(MCPError):
    pass


class MCPDisconnectedError(MCPConnectionError):
    pass


class MCPToolCallError(MCPError):
    pass
