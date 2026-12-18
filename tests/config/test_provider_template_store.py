from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ouro.config.provider_templates import ProviderTemplate, provider_templates
from ouro.config.providers.template_store import ProviderTemplateStore
from ouro.kernel.errors import ConfigError

_INLINE_BY_ID = {template.template_id: template for template in provider_templates()}


def _file_path(home: Path) -> Path:
    return home / "config" / "provider-templates.json"


def _write_json(home: Path, data: Any) -> None:
    path = _file_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _custom_entry(template_id: str = "mygw", *, enabled: bool | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "template_id": template_id,
        "display_name": "My Gateway",
        "description": "Custom OpenAI-compatible gateway.",
        "provider_type": "custom",
        "protocol": "openai-chat-completions",
        "credential_env": "MYGW_API_KEY",
        "base_url": "https://gw.example.test/v1",
        "api_path": "/chat/completions",
        "default_endpoint": "gw-chat",
        "endpoints": [
            {"endpoint_id": "gw-chat", "display_name": "GW Chat", "model_id": "gw-chat-1"}
        ],
        "documentation_url": "https://gw.example.test/docs",
        "verified_on": "2026-08-18",
    }
    if enabled is not None:
        entry["enabled"] = enabled
    return entry


def test_catalog_serves_inline_templates_without_creating_file(tmp_path) -> None:
    store = ProviderTemplateStore(tmp_path)

    snapshot = store.catalog()

    assert not _file_path(tmp_path).exists()
    assert snapshot.notices == ()
    assert {entry.template.template_id for entry in snapshot.entries} == set(_INLINE_BY_ID)
    assert all(entry.origin == "inline" and entry.enabled for entry in snapshot.entries)


def test_toggle_override_disables_shipped_template_while_inheriting_inline_definition(
    tmp_path,
) -> None:
    _write_json(tmp_path, {"templates": {"openai": {"enabled": False}}})
    store = ProviderTemplateStore(tmp_path)

    snapshot = store.catalog()

    assert snapshot.notices == ()
    openai = snapshot.get_entry("openai")
    assert openai.origin == "inline"
    assert openai.enabled is False
    assert openai.template == _INLINE_BY_ID["openai"]


def test_custom_template_and_inline_override_merge_over_shipped_catalog(tmp_path) -> None:
    override_glm = {**_INLINE_BY_ID["glm"].model_dump(mode="json"), "display_name": "My GLM"}
    _write_json(
        tmp_path,
        {
            "templates": {
                "glm": override_glm,
                "mygw": _custom_entry(),
            }
        },
    )
    store = ProviderTemplateStore(tmp_path)

    snapshot = store.catalog()

    ids = {entry.template.template_id for entry in snapshot.entries}
    assert ids == set(_INLINE_BY_ID) | {"mygw"}
    glm = snapshot.get_entry("glm")
    assert glm.origin == "custom"
    assert glm.template.display_name == "My GLM"
    assert any("overrides the inline catalog" in notice for notice in snapshot.notices)
    mygw = snapshot.get_entry("mygw")
    assert mygw.origin == "custom"
    assert mygw.enabled is True


def test_broken_override_is_skipped_and_file_preserved(tmp_path) -> None:
    broken = {**_INLINE_BY_ID["glm"].model_dump(mode="json"), "endpoints": []}
    _write_json(tmp_path, {"templates": {"glm": broken, "mygw": _custom_entry()}})
    before = _file_path(tmp_path).read_bytes()

    snapshot = ProviderTemplateStore(tmp_path).catalog()

    ids = {entry.template.template_id for entry in snapshot.entries}
    assert "glm" not in ids
    assert "mygw" in ids
    assert any(
        "'glm' skipped" in notice and "validation failed" in notice for notice in snapshot.notices
    )
    assert _file_path(tmp_path).read_bytes() == before


def test_syntax_error_falls_back_to_inline_without_touching_file(tmp_path) -> None:
    _file_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _file_path(tmp_path).write_text("{ not json", encoding="utf-8")

    snapshot = ProviderTemplateStore(tmp_path).catalog()

    assert {entry.template.template_id for entry in snapshot.entries} == set(_INLINE_BY_ID)
    assert any("failed to load" in notice for notice in snapshot.notices)
    assert _file_path(tmp_path).read_text(encoding="utf-8") == "{ not json"


def test_plaintext_credential_in_override_emits_notice(tmp_path) -> None:
    entry = _custom_entry()
    entry["api_key"] = "sk-plain-value"
    _write_json(tmp_path, {"templates": {"mygw": entry}})

    snapshot = ProviderTemplateStore(tmp_path).catalog()

    assert any("plaintext credential" in notice for notice in snapshot.notices)


def test_restore_removes_override_and_deletes_empty_file(tmp_path) -> None:
    override_glm = {**_INLINE_BY_ID["glm"].model_dump(mode="json"), "display_name": "My GLM"}
    _write_json(tmp_path, {"templates": {"glm": override_glm}})
    store = ProviderTemplateStore(tmp_path)

    restored = store.restore("GLM")

    assert isinstance(restored, ProviderTemplate)
    assert restored == _INLINE_BY_ID["glm"]
    assert not _file_path(tmp_path).exists()


def test_restore_preserves_other_overrides_and_rejects_unknown_id(tmp_path) -> None:
    _write_json(
        tmp_path,
        {
            "templates": {
                "glm": {"enabled": False},
                "mygw": _custom_entry(),
            }
        },
    )
    store = ProviderTemplateStore(tmp_path)

    store.restore("glm")

    saved = json.loads(_file_path(tmp_path).read_text(encoding="utf-8"))
    assert set(saved["templates"]) == {"mygw"}
    assert store.get_entry("glm").enabled is True
    with pytest.raises(ConfigError, match="not found in the inline catalog"):
        store.restore("mygw")


def test_restore_is_noop_without_file(tmp_path) -> None:
    store = ProviderTemplateStore(tmp_path)
    assert store.restore("openai") == _INLINE_BY_ID["openai"]
    assert not _file_path(tmp_path).exists()


def test_full_template_requires_a_boolean_enabled_flag(tmp_path):
    _write_json(tmp_path, {"templates": {"mygw": {**_custom_entry(), "enabled": "false"}}})
    snapshot = ProviderTemplateStore(tmp_path).catalog()
    assert all(entry.template.template_id != "mygw" for entry in snapshot.entries)
    assert any("enabled must be boolean" in notice for notice in snapshot.notices)
