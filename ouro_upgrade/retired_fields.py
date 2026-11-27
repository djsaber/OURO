"""Retire redundant fields only at explicitly owned persistence paths."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ouro_upgrade.agents import upgrade_definition, upgrade_spawn_policy
from ouro_upgrade.errors import require

_TOOL_SOURCES = {
    "official_plugin": "builtin_plugin",
    "third_party_plugin": "user_plugin",
    "ai_generated_plugin": "user_plugin",
}
# Digests written by the host Shell definitions before the dialect was persisted separately.
_SHELL_VARIANTS = {
    "sha256:d51bff26cb2cb50fbba89bcba22b914585e3be3a5e4e87f06cf51cf6f013b2cd": "bash",
    "sha256:766e386dacc10445fcb376564e6ab417d3d8534a32fb08965f2a3bb1b98cc1c5": "sh",
    "sha256:d65fdb4ae21428422f2e4b8b1ab054bd1a7682e267c3fbec5c8ee09b70f4263d": "cmd",
    "sha256:006881447fddd3518bd72aac1687086e585066bb0406b83064934b39c3dee193": "powershell",
    "sha256:a08c1d00f4e3f403c7c431f0d5163b99821e7ea65d3597ba3390f3e141af57e8": "windows_powershell",
}
_TOOL_SOURCE_PATHS = {
    "agent_catalog": "entries.*.effective_tools.*.source",
    "delegation": "effective_tools.*.source",
    "tool_state": "prepared_binding.source",
    "tool_start": "binding.source",
}


def _upgrade_tool_source(tool: dict[str, Any]) -> None:
    source = tool.get("source")
    if source in _TOOL_SOURCES:
        tool["source"] = _TOOL_SOURCES[source]


def upgrade_tool_binding(binding: dict[str, Any]) -> None:
    _upgrade_tool_source(binding)
    definition_hash = binding.pop("definition_contract_hash", None)
    contract_hash = binding.pop("contract_hash", None)
    if binding.get("execution_variant") is None and binding.get("source", "builtin") == "builtin":
        dialect = _SHELL_VARIANTS.get(definition_hash or contract_hash)
        if dialect is not None:
            binding["execution_variant"] = dialect


_CONTROL_FIELDS = ("phase", "revision", "updated_at", "error")


def _controls(prefix: str) -> tuple[str, ...]:
    return tuple(f"{prefix}.activations.*.{field}" for field in _CONTROL_FIELDS)


PATHS = {
    "agent_definition": ("can_spawn", "contract_hash"),
    "agent_catalog": (
        "spawn_policy.allowed_lifecycle_bindings",
        "contract_hash",
        "entries.*.effective_tools.*.execution_contract_hash",
    ),
    "input": ("item.skill_activations.*.content_digest", "item.driver.contract_hash"),
    "message": ("content.*.content_digest",),
    "context": ("provider_context.messages.*.content.*.content_digest",),
    "session": ("title_locked", *_controls("controls")),
    "harness": _controls("state.controls"),
    "run": (
        "metadata.agent_definition_contract_hash",
        "driver.contract_hash",
        "continuation.controllers.*.builtin_contract_hash",
        "continuation.controllers.*.contract_hash",
        "continuation.settlement_plan.contract_hash",
        *_controls("continuation.settlement_plan.harness.state.controls"),
        "continuation.settlement_plan.session_control_transitions.*.expected_activation_revision",
    ),
    "delegation": (
        "agent_id",
        "delivery_policy",
        "depth",
        "lifecycle_binding",
        "effective_tools.*.execution_contract_hash",
    ),
    "tool_start": (
        "binding.definition_contract_hash",
        "binding.contract_hash",
        "binding.builtin_contract_hash",
    ),
    "tool_state": (
        "prepared_binding.definition_contract_hash",
        "prepared_binding.contract_hash",
        "prepared_binding.builtin_contract_hash",
        "agent_wait.state",
        "agent_wait.resolution.resolved_delegation_id",
        "agent_wait.resolution.resolved_child_run_id",
        *_controls("proposals.harness_change.controls"),
        *_controls("input_request.harness_change.controls"),
        "proposals.session_control_transitions.*.expected_activation_revision",
    ),
}


def members_at(value: Any, path: list[str]) -> Iterator[tuple[dict[str, Any], str]]:
    if value is None:
        return
    part, *rest = path
    if part == "*":
        for child in value:
            yield from members_at(child, rest)
    elif part in value:
        if rest:
            yield from members_at(value[part], rest)
        else:
            yield value, part


def members(kind: str, value: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    for path in PATHS.get(kind, ()):
        yield from members_at(value, path.split("."))


def _source_members(kind: str, value: dict[str, Any]) -> Iterator[dict[str, Any]]:
    path = _TOOL_SOURCE_PATHS.get(kind)
    if path:
        for owner, field in members_at(value, path.split(".")):
            if owner[field] in _TOOL_SOURCES:
                yield owner


def needs_conversion(kind: str, value: dict[str, Any]) -> bool:
    return (
        next(members(kind, value), None) is not None
        or next(_source_members(kind, value), None) is not None
    )


def sql_predicate(kind: str, *, column: str = "payload", prefix: str = "$") -> str:
    def exists(
        path: str, value: str, root: str, depth: int = 0, *, legacy_source: bool = False
    ) -> str:
        parent, wildcard, rest = path.partition(".*.")
        if not wildcard:
            if legacy_source:
                labels = ", ".join(f"'{label}'" for label in _TOOL_SOURCES)
                return f"json_extract({value}, '{root}.{path}') IN ({labels})"
            return f"json_type({value}, '{root}.{path}') IS NOT NULL"
        alias = f"retired_{depth}"
        nested = exists(rest, f"{alias}.value", "$", depth + 1, legacy_source=legacy_source)
        return (
            f"EXISTS (SELECT 1 FROM json_each({value}, '{root}.{parent}') AS {alias} "
            f"WHERE {nested})"
        )

    predicates = [exists(path, column, prefix) for path in PATHS.get(kind, ())]
    if path := _TOOL_SOURCE_PATHS.get(kind):
        predicates.append(exists(path, column, prefix, legacy_source=True))
    return " OR ".join(predicates)


def retire(kind: str, value: dict[str, Any]) -> None:
    if kind in ("tool_start", "tool_state"):
        binding = value.get("binding" if kind == "tool_start" else "prepared_binding")
        if binding is not None:
            upgrade_tool_binding(binding)
    else:
        for tool in _source_members(kind, value):
            _upgrade_tool_source(tool)
    if kind == "agent_definition":
        upgrade_definition(value)
        return
    if kind == "agent_catalog":
        upgrade_spawn_policy(value["spawn_policy"])
        value.pop("contract_hash", None)
        for entry in value["entries"]:
            for tool in entry["effective_tools"]:
                tool.pop("execution_contract_hash", None)
        return
    if kind == "delegation":
        expected = {
            "agent_id": value["definition"]["agent_id"],
            "lifecycle_binding": "bound",
            "depth": 1,
            "delivery_policy": "notify_only"
            if value.get("parent_tool_call_id") is None
            else ("resume_waiter" if value["execution_mode"] == "sync" else "next_boundary"),
        }
        for key, actual in expected.items():
            require(key not in value or value[key] == actual, kind, f"inconsistent {key}")
    if kind == "tool_state" and value.get("agent_wait"):
        wait = value["agent_wait"]
        resolution = wait.get("resolution")
        require(
            "state" not in wait or wait["state"] == ("resolved" if resolution else "pending"),
            kind,
            "inconsistent agent wait state",
        )
        if resolution:
            for key, target in (
                ("resolved_delegation_id", "delegation_id"),
                ("resolved_child_run_id", "child_run_id"),
            ):
                require(
                    resolution.get(key) in (None, wait[target]), kind, "foreign wait resolution"
                )
    for owner, field in list(members(kind, value)):
        if field == "phase":
            require(owner[field] == "active", kind, "unsupported control activation phase")
        owner.pop(field)
