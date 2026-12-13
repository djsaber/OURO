import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

CompatibilityOutcome = Literal["supported", "converted", "ignored", "incompatible"]


@dataclass(frozen=True)
class CompatibilityItem:
    kind: str
    identity: str
    outcome: CompatibilityOutcome
    reason: str = ""
    ouro_target: str | None = None


@dataclass(frozen=True)
class CompatibilityReport:
    source_format: str
    source_version: str | None = None
    detected_resources: list[str] = field(default_factory=list)
    items: list[CompatibilityItem] = field(default_factory=list)
    lost_semantics: list[str] = field(default_factory=list)
    security_differences: list[str] = field(default_factory=list)
    suggested_target: str = "native"


def inspect_community_package(source: str | Path) -> CompatibilityReport:
    root = Path(source).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"compatibility source must be a directory: {root}")
    if (root / "plugin.py").is_file():
        return CompatibilityReport(
            source_format="ouro",
            detected_resources=["python"],
            items=[
                CompatibilityItem(
                    kind="python",
                    identity="plugin.py",
                    outcome="supported",
                    reason="The package has a Python entry point.",
                    ouro_target="register",
                )
            ],
        )

    manifest_path, source_format = _community_manifest(root)
    raw = _read_object(manifest_path) if manifest_path is not None else {}
    items: list[CompatibilityItem] = []
    detected: list[str] = []

    skill_paths = _skill_paths(root)
    for skill in skill_paths:
        items.append(
            CompatibilityItem(
                kind="skill",
                identity=str(skill.relative_to(root).parent.as_posix()),
                outcome="supported",
                reason="Found a SKILL.md document.",
                ouro_target="Register this SKILL.md in Capabilities.skills from plugin.py.",
            )
        )
    if skill_paths:
        detected.append("skills")

    mcp = _community_mcp_servers(root, raw)
    if isinstance(mcp, dict):
        detected.append("mcp_servers")
        for identity, descriptor in mcp.items():
            outcome: CompatibilityOutcome = (
                "converted" if isinstance(descriptor, dict) else "incompatible"
            )
            items.append(
                CompatibilityItem(
                    kind="mcp_server",
                    identity=str(identity),
                    outcome=outcome,
                    reason=(
                        "Transport and approval policy must be converted to OURO configuration."
                        if outcome == "converted"
                        else "MCP descriptor is not an object."
                    ),
                    ouro_target=(
                        "Register the server transport in Capabilities.mcp from plugin.py."
                        if outcome == "converted"
                        else None
                    ),
                )
            )

    for key, kind in (
        ("hooks", "hook"),
        ("agents", "agent"),
        ("commands", "prompt_command"),
        ("lspServers", "lsp"),
        ("monitors", "monitor"),
        ("themes", "theme"),
        ("apps", "app"),
    ):
        value = raw.get(key)
        if value:
            detected.append(key)
            if isinstance(value, dict):
                identities = list(value)
            elif isinstance(value, list):
                identities = [str(index) for index in range(len(value))]
            else:
                identities = [key]
            for identity in identities:
                items.append(
                    CompatibilityItem(
                        kind=kind,
                        identity=str(identity),
                        outcome="ignored",
                        reason="This host-specific executable surface is not portable to OURO.",
                        ouro_target=None,
                    )
                )

    if source_format in {"pi", "opencode"}:
        items.append(
            CompatibilityItem(
                kind="runtime",
                identity=source_format,
                outcome="incompatible",
                reason="JavaScript host APIs require a Python implementation or MCP server.",
                ouro_target=(
                    "Implement register() in plugin.py or expose tools through Capabilities.mcp."
                ),
            )
        )

    return CompatibilityReport(
        source_format=source_format,
        source_version=str(raw.get("version")) if raw.get("version") is not None else None,
        detected_resources=sorted(set(detected)),
        items=items,
        lost_semantics=[
            item.identity for item in items if item.outcome in {"ignored", "incompatible"}
        ],
        security_differences=[
            "Imported executable resources never inherit the source host's auto-start or trust."
        ],
        suggested_target="plugin.py",
    )


def _community_manifest(root: Path) -> tuple[Path | None, str]:
    candidates = (
        (root / ".claude-plugin" / "plugin.json", "claude"),
        (root / ".codex-plugin" / "plugin.json", "codex"),
        (root / "package.json", "javascript"),
    )
    for path, source_format in candidates:
        if path.is_file():
            raw = _read_object(path)
            if source_format == "javascript":
                keywords = raw.get("keywords", [])
                text = json.dumps(keywords).lower()
                if "opencode" in text:
                    source_format = "opencode"
                elif "pi" in text:
                    source_format = "pi"
            return path, source_format
    return None, "agent-resources"


def _skill_paths(root: Path) -> list[Path]:
    return sorted(
        path
        for path in root.rglob("SKILL.md")
        if path.is_file()
        and not any(
            part in {".git", "node_modules", "__pycache__"} for part in path.relative_to(root).parts
        )
    )


def _community_mcp_servers(
    root: Path,
    manifest: dict[str, object],
) -> dict[str, object]:
    servers: dict[str, object] = {}
    declared = manifest.get("mcpServers") or manifest.get("mcp_servers")
    if isinstance(declared, dict):
        servers.update({str(key): value for key, value in declared.items()})
    descriptor = root / ".mcp.json"
    if descriptor.is_file():
        payload = _read_object(descriptor)
        nested = payload.get("mcpServers") or payload.get("mcp_servers")
        values = nested if isinstance(nested, dict) else payload
        servers.update({str(key): value for key, value in values.items()})
    return servers


def _read_object(path: Path) -> dict[str, object]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid community manifest {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"community manifest must be an object: {path}")
    return {str(key): value for key, value in raw.items()}
