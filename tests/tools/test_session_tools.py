from dataclasses import replace

import pytest

from ouro.kernel.authorization import CallAuthorization
from ouro.kernel.tool import ToolCallRecord, use_ptc
from ouro.tools.builtin.sessions import builtin_session_tools


@pytest.mark.parametrize("name", ["ListSessions", "ReadSession"])
def test_session_tools_are_static_read_only_and_exempt_from_approval(name):
    definition = builtin_session_tools()[name]
    assert definition.effect == "read_only" and use_ptc(definition, True, {})
    call = ToolCallRecord("batch", "call", 0, name)
    auth = CallAuthorization.begin(call, definition, None)
    assert not auth.apply_guard_hook({"permission": "ask"})
    for requirement in ("allow", "ask", "review"):
        assert auth.evaluate(requirement) == "allow"
    assert auth.evaluate("deny") == "deny"
    assert not replace(definition, source="plugin").approval_exempt
    assert not replace(definition, identity="other").approval_exempt
    assert auth.apply_guard_hook({"permission": "deny"}).status == "failed"
