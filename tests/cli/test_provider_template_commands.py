from __future__ import annotations

import json

import pytest

from ouro.cli.main import main
from ouro.cli.parser import build_parser
from ouro.config import ProviderConfigManager
from ouro.config.provider_templates import get_provider_template


@pytest.mark.parametrize(
    "provider_type,protocol",
    [
        ("opencode-go", "openai-chat-completions"),
        ("opencode-go-responses", "openai-responses"),
        ("opencode-go-messages", "anthropic-messages"),
    ],
)
def test_add_go_preset_creates_matching_route_and_automatic_headers(
    tmp_path, capsys, provider_type, protocol
):
    assert (
        main(
            [
                "provider",
                "add",
                "OpenCode Go",
                "--type",
                provider_type,
                "--api-key-env",
                "OPENCODE_API_KEY",
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    provider = ProviderConfigManager(tmp_path).snapshot(include_builtin=False).providers[0]
    assert provider.protocol == protocol
    template = get_provider_template(provider_type)
    assert {endpoint.model_id for endpoint in provider.endpoints} == {
        endpoint.model_id for endpoint in template.endpoints
    }
    assert provider.template.template_id == provider_type
    assert provider.headers["x-opencode-session"].key == "session.id"
    assert provider.credential_ref.name == "OPENCODE_API_KEY"
    assert (
        main(
            [
                "provider",
                "reset",
                provider.provider_id,
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    saved = ProviderConfigManager(tmp_path).get_provider(provider.provider_id)
    assert saved.protocol == protocol
    assert saved.headers == provider.headers


def test_provider_templates_command_lists_builtin_catalog(tmp_path, capsys) -> None:
    code = main(["provider", "templates", "--home", str(tmp_path), "--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert {item["template_id"] for item in payload["templates"]} >= {
        "openai",
        "anthropic",
        "gemini",
        "deepseek",
        "qwen",
        "kimi",
        "glm",
        "grok",
        "mistral",
        "minimax",
        "doubao",
        "cohere",
    }
    kimi = next(item for item in payload["templates"] if item["template_id"] == "kimi")
    assert kimi["default_endpoint"] == "kimi-k3.1-pro"
    assert kimi["endpoint_count"] == 3


def test_provider_templates_command_reports_template_file_notices(
    tmp_path,
    capsys,
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "provider-templates.json").write_text("{ broken", encoding="utf-8")

    code = main(["provider", "templates", " OpenAI ", "--home", str(tmp_path), "--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert [item["template_id"] for item in payload["templates"]] == ["openai"]
    assert any("failed to load" in notice for notice in payload["notices"])


def test_restore_template_command_drops_local_modifications(tmp_path, capsys) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    assert main(["provider", "templates", "--home", str(tmp_path), "--json"]) == 0
    capsys.readouterr()
    path = config_dir / "provider-templates.json"
    root = json.loads(path.read_text(encoding="utf-8"))
    root["templates"]["glm"]["display_name"] = "My GLM"
    path.write_text(json.dumps(root), encoding="utf-8")

    code = main(["provider", "restore-template", "glm", "--home", str(tmp_path), "--json"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["template"]["display_name"] == "Zhipu GLM"
    restored = json.loads(path.read_text(encoding="utf-8"))
    assert restored["templates"]["glm"]["display_name"] == "Zhipu GLM"


def test_provider_add_integrated_type_persists_complete_default_route(
    tmp_path,
    capsys,
) -> None:
    code = main(
        [
            "provider",
            "add",
            "claude",
            "--type",
            "anthropic",
            "--model",
            "claude-custom",
            "--api-key-env",
            "CLAUDE_KEY",
            "--default",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    provider = payload["provider"]
    provider_id = provider["provider_id"]
    assert provider_id.startswith("provider_")
    assert provider["display_name"] == "claude"
    assert provider["provider_type"] == "anthropic"
    assert provider["protocol"] == "anthropic-messages"
    assert provider["default_endpoint"].startswith("endpoint_")
    assert provider["endpoint_count"] == 5
    assert next(item for item in provider["endpoints"] if item["default"])["model_id"] == (
        "claude-custom"
    )
    snapshot = ProviderConfigManager(tmp_path).snapshot()
    assert snapshot.default_provider_id == provider_id
    configured = ProviderConfigManager(tmp_path).get_provider(provider_id)
    assert configured is not None
    assert configured.credential_ref.display() == "env:CLAUDE_KEY"


def test_provider_add_grok_installs_latest_reviewed_endpoint(tmp_path, capsys) -> None:
    code = main(
        [
            "provider",
            "add",
            "xai",
            "--type",
            "grok",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    provider = payload["provider"]
    provider_id = provider["provider_id"]
    assert provider_id.startswith("provider_")
    assert provider["display_name"] == "xai"
    assert provider["provider_type"] == "grok"
    assert provider["protocol"] == "openai-chat-completions"
    assert provider["default_endpoint"].startswith("endpoint_")
    assert provider["endpoint_count"] == 1
    configured = ProviderConfigManager(tmp_path).get_provider(provider_id)
    assert configured is not None
    assert configured.base_url == "https://api.x.ai/v1"
    assert configured.api_path == "/chat/completions"
    assert configured.credential_ref.type == "none"


def test_provider_reset_restores_builtin_provider(tmp_path, capsys) -> None:
    assert (
        main(
            [
                "provider",
                "add",
                "Primary",
                "--type",
                "openai",
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    provider_id = json.loads(capsys.readouterr().out)["provider"]["provider_id"]

    assert main(["provider", "update", provider_id, "--home", str(tmp_path), "--json"]) != 0
    assert "provider reset" in capsys.readouterr().out
    provider = ProviderConfigManager(tmp_path).get_provider(provider_id)
    assert provider is not None and provider.display_name == "Primary"

    code = main(
        [
            "provider",
            "reset",
            provider_id,
            "--home",
            str(tmp_path),
            "--json",
        ]
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    revision = get_provider_template("openai").revision
    assert payload["operation"] == "reset"
    assert payload["provider"]["template"] == {
        "template_id": "openai",
        "origin": "inline",
        "revision": revision,
    }
    assert payload["provider"]["display_name"] == get_provider_template("openai").display_name
    assert payload["provider"]["provider_id"] == provider_id


def test_unknown_provider_type_is_not_parseable() -> None:
    parser = build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["provider", "add", "local", "--type", "unknown"])


def test_duplicate_display_names_create_independent_integrated_providers(tmp_path, capsys) -> None:
    assert (
        main(
            [
                "provider",
                "add",
                "Primary",
                "--type",
                "anthropic",
                "--home",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    first = json.loads(capsys.readouterr().out)["provider"]

    code = main(
        [
            "provider",
            "add",
            "Primary",
            "--type",
            "openai",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    second = json.loads(capsys.readouterr().out)["provider"]
    assert code == 0
    assert first["provider_id"] != second["provider_id"]
    assert first["display_name"] == second["display_name"] == "Primary"
    provider = ProviderConfigManager(tmp_path).get_provider(first["provider_id"])
    assert provider is not None and provider.provider_type == ("anthropic")

    code = main(
        [
            "provider",
            "replace",
            first["provider_id"],
            "--type",
            "openai",
            "--name",
            "Primary API",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["operation"] == "replace"
    assert payload["provider"]["provider_id"] == first["provider_id"]
    assert payload["provider"]["display_name"] == "Primary API"
    assert payload["provider"]["provider_type"] == "openai"
    assert payload["provider"]["endpoint_count"] == len(get_provider_template("openai").endpoints)
    provider = ProviderConfigManager(tmp_path).get_provider(second["provider_id"])
    assert provider is not None and provider.provider_type == ("openai")


def test_custom_add_update_and_replace_preserve_explicit_protocol(tmp_path, capsys) -> None:
    code = main(
        [
            "provider",
            "add",
            "local",
            "--type",
            "custom",
            "--protocol",
            "anthropic-messages",
            "--base-url",
            "https://example.test",
            "--api-key-env",
            "LOCAL_KEY",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["provider"]["provider_type"] == "custom"
    assert payload["provider"]["protocol"] == "anthropic-messages"
    assert payload["provider"]["endpoint_count"] == 0
    provider_id = payload["provider"]["provider_id"]

    code = main(
        [
            "provider",
            "update",
            provider_id,
            "--timeout",
            "12",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["provider"]["provider_type"] == "custom"
    assert payload["provider"]["protocol"] == "anthropic-messages"
    assert payload["provider"]["timeout"] == 12

    code = main(
        [
            "provider",
            "replace",
            provider_id,
            "--type",
            "custom",
            "--protocol",
            "openai-chat-completions",
            "--base-url",
            "https://replacement.test/v1",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["provider"]["provider_type"] == "custom"
    assert payload["provider"]["protocol"] == "openai-chat-completions"
    assert payload["provider"]["endpoint_count"] == 0


def test_custom_add_rejects_template_only_route_options(tmp_path, capsys) -> None:
    code = main(
        [
            "provider",
            "add",
            "local",
            "--type",
            "custom",
            "--protocol",
            "openai-chat-completions",
            "--model",
            "model-name",
            "--home",
            str(tmp_path),
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert "explicit endpoint commands" in payload["error"]
    assert not (tmp_path / "config" / "providers.json").exists()
