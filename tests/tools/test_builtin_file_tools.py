from typing import Any

import pytest

from ouro.tools import ToolExecutionContext, ToolInvocation, ToolRegistry, ToolResult, builtin_tools
from ouro.tools.builtin.search import registration
from ouro.tools.engine import invoke_native
from ouro.tools.schema import tool_argument_error


def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in builtin_tools():
        registry.register(tool)
    return registry


def _invocation(tool_name: str, arguments: dict[str, object]) -> ToolInvocation:
    return ToolInvocation(
        session_id="ses_1",
        run_id="run_1",
        tool_name=tool_name,
        arguments=arguments,
    )


def test_file_tool_schema_exposes_paging_and_mutation_options() -> None:
    definitions = {item.name: item for item in _registry().definitions()}
    read = definitions["Read"]
    write = definitions["Write"]
    edit = definitions["Edit"]

    read_fields: Any = read.parameters_schema["properties"]
    write_fields: Any = write.parameters_schema["properties"]
    edit_fields: Any = edit.parameters_schema["properties"]
    assert read_fields["offset"]["default"] == 1
    assert read_fields["limit"]["maximum"] == 1_000
    assert write_fields["mode"]["enum"] == [
        "overwrite",
        "append",
    ]
    assert edit_fields["replace_all"]["default"] is False


@pytest.mark.parametrize(
    "tool_name, arguments",
    [
        ("Read", {"path": "sample.txt", "offset": 1.0, "limit": 1.0}),
        (
            "Grep",
            {
                "pattern": "alpha",
                "path": "sample.txt",
                "offset": 0.0,
                "head_limit": 1.0,
                "-C": 0.0,
                "output_mode": "content",
            },
        ),
    ],
)
async def test_integer_arguments_have_the_same_meaning_in_schema_and_execution(
    tmp_path,
    tool_name,
    arguments,
    monkeypatch,
):
    if tool_name == "Grep":
        monkeypatch.setattr(registration, "detect_ripgrep", lambda: None)
    (tmp_path / "sample.txt").write_text("alpha\nbravo\n", encoding="utf-8")
    registry = _registry()
    tool = registry.get(tool_name)
    invocation = _invocation(tool_name, arguments)
    context = ToolExecutionContext(workspace=tmp_path)

    assert tool_argument_error(tool.definition, arguments) is None
    direct = await tool.execute(invocation, context=context)
    outcome = await invoke_native(registry, invocation, context=context)

    assert not direct.is_error and "alpha" in direct.content
    assert isinstance(outcome, ToolResult) and not outcome.is_error
    assert outcome.content == direct.content


@pytest.mark.parametrize("value", [True, "1", 1.5, 0, None])
async def test_read_rejects_invalid_integer_arguments_at_both_entry_points(tmp_path, value):
    tool = _registry().get("Read")
    invocation = _invocation("Read", {"path": "sample.txt", "offset": value})
    assert tool_argument_error(tool.definition, invocation.arguments) is not None
    with pytest.raises(ValueError, match="offset"):
        await tool.execute(invocation, context=ToolExecutionContext(workspace=tmp_path))


@pytest.mark.asyncio
async def test_read_returns_numbered_page_and_continuation_offset(tmp_path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("alpha\nbravo\ncharlie\ndelta\n", encoding="utf-8")

    outcome = await invoke_native(
        _registry(),
        _invocation(
            "Read",
            {"path": str(target), "offset": 2, "limit": 2},
        ),
    )

    assert isinstance(outcome, ToolResult)
    assert outcome.content == "2\tbravo\n3\tcharlie"
    assert outcome.structured == {
        "kind": "file",
        "path": str(target.resolve()),
        "offset": 2,
        "limit": 2,
        "line_count": 2,
        "output_bytes": 17,
        "next_offset": 4,
        "line_truncated": False,
        "truncated": True,
    }


@pytest.mark.asyncio
async def test_read_numbers_universal_text_line_endings(tmp_path) -> None:
    target = tmp_path / "line-endings.txt"
    target.write_bytes(b"alpha\rbravo\r\ncharlie\n")

    outcome = await invoke_native(_registry(), _invocation("Read", {"path": str(target)}))

    assert isinstance(outcome, ToolResult)
    assert outcome.content == "1\talpha\n2\tbravo\n3\tcharlie"
    assert outcome.structured["line_count"] == 3
    assert outcome.structured["truncated"] is False


@pytest.mark.asyncio
async def test_read_rejects_directory_instead_of_listing_it(tmp_path) -> None:
    (tmp_path / "hidden.txt").write_text("must not be listed", encoding="utf-8")

    outcome = await invoke_native(_registry(), _invocation("Read", {"path": str(tmp_path)}))

    assert isinstance(outcome, ToolResult)
    assert outcome.is_error is True
    assert outcome.structured["error_type"] == "IsADirectoryError"
    assert "not a text file" in outcome.content
    assert "hidden.txt" not in outcome.content


@pytest.mark.asyncio
async def test_read_default_page_never_exceeds_one_thousand_lines(tmp_path) -> None:
    target = tmp_path / "many-lines.txt"
    target.write_text("".join(f"line-{index}\n" for index in range(1, 1_002)), encoding="utf-8")

    outcome = await invoke_native(_registry(), _invocation("Read", {"path": str(target)}))

    assert isinstance(outcome, ToolResult)
    assert isinstance(outcome.content, str)
    rendered = outcome.content.splitlines()
    assert len(rendered) == 1_000
    assert rendered[0] == "1\tline-1"
    assert rendered[-1] == "1000\tline-1000"
    assert outcome.structured["next_offset"] == 1_001
    assert outcome.structured["truncated"] is True


@pytest.mark.asyncio
async def test_read_stops_before_next_line_when_page_reaches_byte_cap(tmp_path) -> None:
    target = tmp_path / "wide-lines.txt"
    target.write_text(f"{'a' * 60_000}\n{'b' * 60_000}\n", encoding="utf-8")

    outcome = await invoke_native(_registry(), _invocation("Read", {"path": str(target)}))

    assert isinstance(outcome, ToolResult)
    assert outcome.content == f"1\t{'a' * 60_000}"
    assert len(outcome.content.encode("utf-8")) <= 100_000
    assert outcome.structured["next_offset"] == 2
    assert outcome.structured["line_truncated"] is False


@pytest.mark.asyncio
async def test_read_clips_single_oversized_line_on_valid_utf8_boundary(tmp_path) -> None:
    target = tmp_path / "oversized-line.txt"
    target.write_text(f"{'你' * 40_000}\nnext", encoding="utf-8")
    registry = _registry()

    first = await invoke_native(registry, _invocation("Read", {"path": str(target)}))
    second = await invoke_native(registry, _invocation("Read", {"path": str(target), "offset": 2}))

    assert isinstance(first, ToolResult)
    assert isinstance(first.content, str)
    assert first.content.startswith("1\t你")
    assert len(first.content.encode("utf-8")) <= 100_000
    assert first.structured["line_truncated"] is True
    assert first.structured["next_offset"] == 2
    assert isinstance(second, ToolResult)
    assert second.content == "2\tnext"


@pytest.mark.asyncio
async def test_read_honors_smaller_host_output_cap_without_executor_reformatting(tmp_path) -> None:
    target = tmp_path / "host-limit.txt"
    target.write_text("abcdef\nghijkl\n", encoding="utf-8")

    outcome = await invoke_native(
        _registry(),
        _invocation("Read", {"path": str(target)}),
        context=ToolExecutionContext(max_output_chars=12),
    )

    assert isinstance(outcome, ToolResult)
    assert outcome.content == "1\tabcdef"
    assert outcome.structured["next_offset"] == 2
    assert outcome.metadata.get("output_truncated") is None


@pytest.mark.asyncio
async def test_read_reports_non_utf8_input_as_tool_error(tmp_path) -> None:
    target = tmp_path / "binary.dat"
    target.write_bytes(b"valid\n\xffinvalid")

    outcome = await invoke_native(_registry(), _invocation("Read", {"path": str(target)}))

    assert isinstance(outcome, ToolResult)
    assert outcome.is_error is True
    assert outcome.structured["error_type"] == "UnicodeDecodeError"


@pytest.mark.asyncio
async def test_read_schema_rejects_more_than_one_thousand_requested_lines(tmp_path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("text", encoding="utf-8")

    outcome = await invoke_native(
        _registry(), _invocation("Read", {"path": str(target), "limit": 1_001})
    )

    assert isinstance(outcome, ToolResult)
    assert outcome.is_error is True
    assert outcome.structured["error_type"] == "ToolArgumentValidationError"


@pytest.mark.asyncio
async def test_write_creates_parents_and_supports_overwrite_and_append(tmp_path) -> None:
    target = tmp_path / "missing" / "parents" / "note.txt"
    registry = _registry()

    overwritten = await invoke_native(
        registry,
        _invocation("Write", {"path": str(target), "content": "first\n"}),
    )
    appended = await invoke_native(
        registry,
        _invocation(
            "Write",
            {"path": str(target), "content": "second", "mode": "append"},
        ),
    )

    assert target.read_bytes() == b"first\nsecond"
    assert isinstance(overwritten, ToolResult)
    assert overwritten.structured["mode"] == "overwrite"
    assert isinstance(appended, ToolResult)
    assert appended.structured["mode"] == "append"
    assert appended.structured["bytes"] == 6


@pytest.mark.asyncio
async def test_write_rejects_unknown_mode_before_requesting_approval(tmp_path) -> None:
    import json

    from ouro.bootstrap import build_engine
    from ouro.kernel.ports.provider import StreamChunk
    from ouro.kernel.session import QueuedInput, SessionMeta, SessionUiMeta
    from tests.app.support import Script, reply

    target = tmp_path / "note.txt"

    outcome = await invoke_native(
        _registry(),
        _invocation(
            "Write",
            {"path": str(target), "content": "text", "mode": "merge"},
        ),
    )

    assert isinstance(outcome, ToolResult) and outcome.is_error
    assert outcome.structured["error_type"] == "ToolArgumentValidationError"
    provider = Script(
        [
            StreamChunk(
                "tool_call_delta",
                detail={
                    "index": 0,
                    "name_delta": "Write",
                    "id_delta": "write",
                    "arguments_delta": json.dumps(
                        {"path": str(target), "mode": "merge", "content": "text"}
                    ),
                },
            ),
            StreamChunk("done"),
        ],
        reply(),
    )
    async with build_engine(tmp_path, providers={"default": lambda _: provider}) as engine:
        session = await engine.sessions.create_with_input(
            SessionMeta(approval_mode="approval"),
            SessionUiMeta(),
            QueuedInput({"text": "Write the file"}),
        )
        run = await engine.serve_one()
        assert run is not None
        assert run.status == "completed", run.error
        [message] = [
            m
            for m in engine.sessions.query.list_messages(session.meta.session_id).messages
            if m.role == "tool_result"
        ]
        assert isinstance(message.content, list)
        result = message.content[0]["result"]
        assert isinstance(result, dict) and message.content[0]["is_error"]
        assert "mode" in str(result["error"])
    assert not target.exists()


@pytest.mark.asyncio
async def test_edit_replaces_first_occurrence_or_all_occurrences(tmp_path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("old old old", encoding="utf-8")
    registry = _registry()

    first = await invoke_native(
        registry,
        _invocation(
            "Edit",
            {"path": str(target), "old": "old", "new": "first"},
        ),
    )
    all_remaining = await invoke_native(
        registry,
        _invocation(
            "Edit",
            {
                "path": str(target),
                "old": "old",
                "new": "rest",
                "replace_all": True,
            },
        ),
    )

    assert target.read_text(encoding="utf-8") == "first rest rest"
    assert isinstance(first, ToolResult)
    assert first.structured["replacements"] == 1
    assert first.structured["replace_all"] is False
    assert isinstance(all_remaining, ToolResult)
    assert all_remaining.structured["replacements"] == 2
    assert all_remaining.structured["replace_all"] is True


@pytest.mark.asyncio
async def test_edit_missing_text_is_error_and_leaves_file_unchanged(tmp_path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("original", encoding="utf-8")

    outcome = await invoke_native(
        _registry(),
        _invocation(
            "Edit",
            {"path": str(target), "old": "missing", "new": "replacement"},
        ),
    )

    assert isinstance(outcome, ToolResult)
    assert outcome.is_error is True
    assert outcome.structured["replacements"] == 0
    assert target.read_text(encoding="utf-8") == "original"


@pytest.mark.asyncio
async def test_edit_matches_read_output_line_endings_in_crlf_file(tmp_path) -> None:
    target = tmp_path / "crlf-note.txt"
    target.write_bytes(b"alpha\r\nbravo\r\ncharlie\r\n")
    registry = _registry()

    read = await invoke_native(registry, _invocation("Read", {"path": str(target)}))
    assert isinstance(read, ToolResult)
    assert read.content == "1\talpha\n2\tbravo\n3\tcharlie"

    edited = await invoke_native(
        registry,
        _invocation(
            "Edit",
            {"path": str(target), "old": "bravo\ncharlie", "new": "BRAVO\nCHARLIE"},
        ),
    )

    assert isinstance(edited, ToolResult)
    assert edited.is_error is False
    assert edited.structured["replacements"] == 1
    assert target.read_bytes() == b"alpha\r\nBRAVO\r\nCHARLIE\r\n"


@pytest.mark.asyncio
async def test_edit_replaces_all_occurrences_in_crlf_file(tmp_path) -> None:
    target = tmp_path / "crlf-all.txt"
    target.write_bytes(b"old\r\nold\r\n")

    outcome = await invoke_native(
        _registry(),
        _invocation(
            "Edit",
            {"path": str(target), "old": "old\n", "new": "new\n", "replace_all": True},
        ),
    )

    assert isinstance(outcome, ToolResult)
    assert outcome.is_error is False
    assert outcome.structured["replacements"] == 2
    assert target.read_bytes() == b"new\r\nnew\r\n"


@pytest.mark.asyncio
async def test_edit_normalizes_crlf_line_endings_in_arguments(tmp_path) -> None:
    target = tmp_path / "lf-note.txt"
    target.write_bytes(b"alpha\nbravo\n")

    outcome = await invoke_native(
        _registry(),
        _invocation(
            "Edit",
            {"path": str(target), "old": "alpha\r\nbravo", "new": "ALPHA\r\nBRAVO"},
        ),
    )

    assert isinstance(outcome, ToolResult)
    assert outcome.is_error is False
    assert target.read_bytes() == b"ALPHA\nBRAVO\n"
